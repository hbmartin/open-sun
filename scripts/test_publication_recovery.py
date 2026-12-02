"""Future-state recovery, cache admission, and atomic monitor stamp regressions."""

import contextlib
import io
import json
import stat
import tempfile
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration

NOW = integration.NOW


class PublicationRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_future_input_refuses_before_git_with_and_without_force(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        for issued in (
            NOW + timedelta(minutes=5, microseconds=1),
            datetime(2099, 1, 1, tzinfo=UTC),
        ):
            t.document["issued_at"] = issued.isoformat()
            t.save_source()
            for force in (False, True):
                with (
                    self.subTest(issued=issued, force=force),
                    patch.object(publisher, "build_commit") as build,
                ):
                    code, _, error = t.invoke(force=force)
                    self.assertEqual(code, 2)
                    self.assertIn("in the future", error)
                    self.assertIn("maximum clock skew is 300s", error)
                    self.assertNotIn("Traceback", error)
                    build.assert_not_called()
                    self.assertEqual(
                        (t.state.read_bytes(), t.stamp.read_bytes()), history
                    )
        self.assertEqual(t.push.call_count, 1)
        for options in ({"dry_run": True}, {"no_push": True}):
            with self.subTest(options=options):
                self.assertEqual(t.invoke(**options)[0], 0)
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)
        self.assertEqual(t.push.call_count, 1)

    def test_five_minute_boundary_and_equivalent_offsets_remain_eligible(self):
        t = self.t
        boundary = NOW + timedelta(minutes=5)
        for issued in (
            boundary.isoformat(),
            boundary.astimezone(
                datetime.fromisoformat("2026-10-22T00:00:00-07:00").tzinfo
            ).isoformat(),
        ):
            with self.subTest(issued=issued):
                t.document["issued_at"] = issued
                t.document["status_reason"] = issued
                t.save_source()
                self.assertEqual(t.invoke()[0], 0)
                state = publisher.read_publication_state(
                    publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
                )
                self.assertIsNotNone(state)
                self.assertEqual(datetime.fromisoformat(state.issued_at), boundary)
        self.assertEqual(t.push.call_count, 2)

    def test_poisoned_history_is_ignored_for_floor_and_dedup_until_success(self):
        t = self.t
        t.invoke()
        for issued in (
            (NOW + timedelta(minutes=5, microseconds=1)).isoformat(),
            "2099-01-01T00:00:00+00:00",
        ):
            with self.subTest(issued=issued):
                record = json.loads(t.state.read_bytes())
                # Keep the matching fingerprint: ignoring only its floor is insufficient.
                record["issued_at"] = issued
                t.state.write_text(json.dumps(record))
                t.stamp.write_text(issued + "\n")
                previous = t.state.read_bytes(), t.stamp.read_bytes()
                t.push.side_effect = publisher.GitError("injected push failure")
                code, log, error = t.invoke()
                self.assertEqual(code, 3)
                self.assertIn("ignoring future-dated publication state", error)
                self.assertIn(str(t.state), error)
                self.assertIn(issued, error)
                self.assertIn("rollback protection unavailable", error)
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), previous)
                t.push.side_effect = t.capture_tree
                pushes = t.push.call_count
                code, log, _ = t.invoke()
                self.assertEqual(code, 0)
                self.assertNotIn("unchanged; skipping", log)
                self.assertEqual(t.push.call_count, pushes + 1)
                self.assertEqual(
                    json.loads(t.state.read_bytes())["issued_at"],
                    t.document["issued_at"],
                )

    def test_history_at_boundary_remains_a_floor(self):
        t = self.t
        publisher.write_publication_state(
            "a" * 64,
            publisher.DEFAULT_REMOTE,
            publisher.DEFAULT_BRANCH,
            (NOW + timedelta(minutes=5)).isoformat(),
        )
        with patch.object(publisher, "build_commit") as build:
            self.assertEqual(t.invoke()[0], 2)
        build.assert_not_called()

    def test_wall_clock_is_read_after_acquiring_the_publication_lock(self):
        t = self.t
        issued = NOW + timedelta(minutes=6)
        t.document["issued_at"] = issued.isoformat()
        t.save_source()
        after_wait = NOW + timedelta(minutes=2)
        locked = False

        @contextmanager
        def lock(*args):
            nonlocal locked
            locked = True
            yield

        with (
            patch.object(
                publisher, "_utc_now", side_effect=lambda: after_wait if locked else NOW
            ),
            patch.object(publisher, "publication_lock", lock),
        ):
            self.assertEqual(t.invoke(now=None)[0], 0)
        self.assertEqual(t.push.call_count, 1)

    def test_old_ready_candidate_preserves_hold_and_updates_station_and_window(self):
        t = self.t
        old = t.source.read_bytes()
        held = t.root / "held.json"
        t.document["issued_at"] = NOW.isoformat()
        t.save_source()
        self.assertEqual(publisher.choose_source(t.source, held, now=NOW), t.source)
        self.assertEqual(t.invoke()[0], 0)
        newer = held.read_bytes()
        t.source.write_bytes(old)
        clock = NOW + timedelta(hours=1)
        t.safety_clock.return_value = clock
        (t.staged / "current.json").write_text(
            json.dumps(
                {
                    "metadata": {"observed_at": clock.isoformat()},
                    "data": {"outTemp": 55},
                }
            )
        )
        for candidate, rejection in (
            (old, "older than"),
            (json.dumps(dict(t.document, status="degraded")).encode(), None),
            (b'{"broken"', "not valid JSON"),
        ):
            with (
                self.subTest(candidate=candidate[:40]),
                patch.object(publisher, "_log_stream", io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()) as diagnostics,
            ):
                t.source.write_bytes(candidate)
                selected = publisher.choose_source(t.source, held, now=clock)
                if rejection is None:
                    self.assertEqual(diagnostics.getvalue(), "")
                else:
                    self.assertIn(str(t.source), diagnostics.getvalue())
                    self.assertIn(rejection, diagnostics.getvalue())
                self.assertEqual(selected, held)
                self.assertEqual(held.read_bytes(), newer)
                self.assertEqual(t.invoke(source=selected, now=clock, force=True)[0], 0)
                t.assert_core_files(card=True)
                self.assertEqual(
                    t.trees[-1]["current.json"],
                    (t.staged / "current.json").read_bytes(),
                )
                card = json.loads(t.trees[-1]["town-card.json"])
                self.assertEqual(card["published_at"], clock.isoformat())
        t.source.write_bytes(old)
        self.assertEqual(t.invoke(now=clock, force=True)[0], 2)
        held.unlink()
        with (
            patch.object(publisher, "_log_stream", io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            self.assertEqual(
                publisher.choose_source(t.source, held, now=clock), t.source
            )
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("older than", diagnostics.getvalue())
        self.assertFalse(held.exists())

    def test_future_ready_and_degraded_input_cannot_poison_the_cache(self):
        t = self.t
        held = t.root / "held.json"
        held.write_bytes(t.source.read_bytes())
        previous = held.read_bytes()
        for status in ("ready", "degraded"):
            with (
                self.subTest(status=status),
                contextlib.redirect_stdout(io.StringIO()) as routine,
                contextlib.redirect_stderr(io.StringIO()) as diagnostics,
            ):
                t.document.update(status=status, issued_at="2099-01-01T00:00:00+00:00")
                t.save_source()
                self.assertEqual(publisher.choose_source(t.source, held, now=NOW), held)
                self.assertIn("in the future", diagnostics.getvalue())
                self.assertIn("holding last ready document", routine.getvalue())
                self.assertEqual(held.read_bytes(), previous)
        t.document["status"] = "ready"
        t.save_source()
        with self.assertRaisesRegex(publisher.RefusedError, "in the future"):
            publisher.remember_good(t.source, held, now=NOW)
        self.assertEqual(held.read_bytes(), previous)

    def test_remember_good_admission_is_destination_specific_and_allows_equal_issue(
        self,
    ):
        t = self.t
        held = t.root / "held.json"
        t.invoke()
        original = t.source.read_bytes()
        t.document["issued_at"] = NOW.isoformat()
        t.save_source()
        t.invoke()
        publisher.remember_good(t.source, held, now=NOW)
        newer = held.read_bytes()
        t.source.write_bytes(original)
        with self.assertRaisesRegex(publisher.RefusedError, "older than"):
            publisher.remember_good(t.source, held, now=NOW)
        self.assertEqual(held.read_bytes(), newer)
        for options in ({"branch": "scratch"}, {"remote": "another-remote"}):
            with self.subTest(options=options):
                publisher.remember_good(t.source, held, now=NOW, **options)
                self.assertEqual(held.read_bytes(), original)

    def test_legacy_stamp_never_supplies_or_raises_a_floor(self):
        t = self.t
        for contents in (
            b"",
            b"2026-10-22T",
            b"\xff",
            b"2099-01-01T00:00:00+00:00\n",
            NOW.isoformat().encode(),
        ):
            with self.subTest(contents=contents):
                t.state.unlink(missing_ok=True)
                t.stamp.parent.mkdir(parents=True, exist_ok=True)
                t.stamp.write_bytes(contents)
                code, _, error = t.invoke()
                self.assertEqual(code, 0)
                self.assertIn("rollback protection unavailable", error)
        # A genuine record still protects against rollback, independently of a stamp.
        t.document["issued_at"] = NOW.isoformat()
        t.save_source()
        self.assertEqual(t.invoke()[0], 0)
        t.document["issued_at"] = (NOW - timedelta(hours=1)).isoformat()
        t.save_source()
        t.stamp.write_bytes(b"2099-01-01T00:00:00+00:00\n")
        self.assertEqual(t.invoke(force=True)[0], 2)

    def test_stamp_is_closed_and_complete_before_replacement_with_preserved_mode(self):
        t = self.t
        original_replace = Path.replace
        temporary = tempfile.NamedTemporaryFile
        for mode in (None, 0o600, 0o644):
            with self.subTest(mode=mode):
                if mode is None:
                    t.stamp.unlink(missing_ok=True)
                else:
                    t.stamp.write_bytes(b"previous\n")
                    t.stamp.chmod(mode)
                previous = t.stamp.read_bytes() if t.stamp.exists() else None
                replaced = []
                outputs = []

                def file(*args, **kwargs):
                    output = temporary(*args, **kwargs)
                    outputs.append(output)
                    return output

                def replace(partial, target):
                    self.assertTrue(outputs[-1].closed)
                    self.assertEqual(target, t.stamp)
                    self.assertEqual(partial.read_bytes(), b"new issue\n")
                    self.assertEqual(
                        stat.S_IMODE(partial.stat().st_mode), mode or 0o644
                    )
                    self.assertEqual(
                        t.stamp.read_bytes() if t.stamp.exists() else None, previous
                    )
                    replaced.append(partial)
                    return original_replace(partial, target)

                with (
                    patch.object(Path, "replace", replace),
                    patch.object(publisher.tempfile, "NamedTemporaryFile", file),
                ):
                    publisher.write_stamp("new issue")
                self.assertEqual(len(replaced), 1)
                self.assertEqual(t.stamp.read_bytes(), b"new issue\n")
                self.assertEqual(stat.S_IMODE(t.stamp.stat().st_mode), mode or 0o644)
                self.assertEqual(list(t.stamp.parent.iterdir()), [t.stamp])

    def test_stamp_write_and_replace_failures_preserve_old_stamp_and_clean_temp(self):
        t = self.t
        t.stamp.parent.mkdir(parents=True)
        t.stamp.write_bytes(b"previous\n")
        foreign = t.stamp.with_name(".last-published.other-writer")
        foreign.write_bytes(b"another writer's partial")
        temporary = tempfile.NamedTemporaryFile
        for operation in ("write", "replace"):
            with self.subTest(operation=operation):

                @contextmanager
                def file(*args, **kwargs):
                    with temporary(*args, **kwargs) as output:
                        with patch.object(
                            output,
                            "write",
                            side_effect=OSError("injected partial write"),
                        ):
                            yield output

                target = (
                    patch.object(publisher.tempfile, "NamedTemporaryFile", file)
                    if operation == "write"
                    else patch.object(
                        Path, "replace", side_effect=OSError("injected replace failure")
                    )
                )
                with (
                    target,
                    contextlib.redirect_stderr(io.StringIO()) as logs,
                ):
                    publisher.write_stamp("new issue")
                self.assertIn("could not write stamp", logs.getvalue())
                self.assertIn("injected", logs.getvalue())
                self.assertEqual(t.stamp.read_bytes(), b"previous\n")
                self.assertEqual(set(t.stamp.parent.iterdir()), {t.stamp, foreign})

    def test_lock_can_wait_beyond_the_old_thirty_second_budget(self):
        with (
            patch.object(
                publisher.fcntl, "flock", side_effect=[BlockingIOError, None]
            ) as flock,
            patch.object(
                publisher.time, "monotonic", new=lambda: 31 if flock.call_count else 0
            ),
            patch.object(publisher.time, "sleep") as sleep,
            publisher.publication_lock(
                publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
            ),
        ):
            sleep.assert_called_once_with(0.05)

    def test_stamp_failure_does_not_invalidate_successful_push_or_history(self):
        t = self.t
        replace = Path.replace

        def fail_stamp(partial, target):
            if target == t.stamp:
                raise OSError("stamp replacement failed")
            return replace(partial, target)

        with patch.object(Path, "replace", fail_stamp):
            code, _, error = t.invoke()
        self.assertEqual(code, 0)
        self.assertIn("could not write stamp", error)
        self.assertFalse(t.stamp.exists())
        self.assertEqual(
            json.loads(t.state.read_bytes())["issued_at"], t.document["issued_at"]
        )


if __name__ == "__main__":
    unittest.main()

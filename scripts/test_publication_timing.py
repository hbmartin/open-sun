"""Safety clocks, final preparation, and diagnostics with isolated real Git trees."""

import contextlib
import hashlib
import io
import json
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration
import town_card

NOW = integration.NOW


class PublicationTimingTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_backdated_output_cannot_discard_a_newer_floor_or_admit_old_cache(self):
        t = self.t
        old = t.source.read_bytes()
        newer = NOW + timedelta(hours=1)
        t.document["issued_at"] = newer.isoformat()
        t.save_source()
        self.assertEqual(t.invoke(now=newer)[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        held = t.root / "held.json"
        held.write_bytes(t.source.read_bytes())
        good_hold = held.read_bytes()
        t.source.write_bytes(old)
        for force in (False, True):
            with (
                self.subTest(force=force),
                patch.object(publisher, "build_commit") as build,
            ):
                code, output, error = t.invoke(now=NOW, safety_now=newer, force=force)
                self.assertEqual(code, 2)
                self.assertIn("older than", error)
                self.assertNotIn("ignoring future-dated", error)
                self.assertNotIn("ignoring future-dated", output)
                build.assert_not_called()
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)
        t.safety_clock.return_value = newer
        with (
            patch.object(publisher, "_log_stream", io.StringIO()) as logs,
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            self.assertEqual(publisher.choose_source(t.source, held, now=NOW), held)
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("older than", diagnostics.getvalue())
        self.assertIn("status=ready", logs.getvalue())
        self.assertNotIn("status=invalid", logs.getvalue())
        self.assertEqual(held.read_bytes(), good_hold)
        with self.assertRaisesRegex(publisher.RefusedError, "older than"):
            publisher.remember_good(t.source, held, now=NOW)
        # With only an old hold, return the input for strict run() refusal.
        held.write_bytes(old)
        with (
            patch.object(publisher, "_log_stream", io.StringIO()) as logs,
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            selected = publisher.choose_source(t.source, held, now=NOW)
        self.assertIn("older than", diagnostics.getvalue())
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("no usable held ready document", logs.getvalue())
        self.assertIn("older than", logs.getvalue())
        self.assertIn(json.loads(old)["issued_at"], logs.getvalue())
        self.assertEqual(selected, t.source)
        with patch.object(publisher, "build_commit") as build:
            code, _, error = t.invoke(source=selected, safety_now=newer)
        self.assertEqual(code, 2)
        self.assertIn("older than", error)
        build.assert_not_called()
        self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)
        self.assertEqual(t.push.call_count, 1)

    def test_backward_clock_step_cannot_drop_floor_during_publication(self):
        t = self.t
        clock = NOW.replace(hour=13, minute=0, second=0)
        newer = clock + timedelta(minutes=5)
        t.document["issued_at"] = newer.isoformat()
        t.save_source()
        self.assertEqual(t.invoke(now=newer)[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        t.document["issued_at"] = (newer - timedelta(seconds=1)).isoformat()
        t.save_source()
        for force in (False, True):
            with (
                self.subTest(force=force),
                patch.object(
                    publisher,
                    "_utc_now",
                    side_effect=[clock, clock - timedelta(seconds=1)],
                ) as safety,
                patch.object(
                    publisher, "build_commit", wraps=publisher.build_commit
                ) as build,
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                result = publisher.run_with_receipt(
                    source=t.source, include_dir=t.staged, now=NOW, force=force
                )
                self.assertEqual((result.exit_code, result.outcome), (2, "refused"))
                self.assertIn("older than", errors.getvalue())
                self.assertNotIn("ignoring future-dated", errors.getvalue())
                self.assertNotIn("ignoring future-dated", output.getvalue())
                safety.assert_called_once_with()
                build.assert_not_called()
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)
                self.assertEqual(t.push.call_count, 1)

    def test_selection_and_cache_admission_share_one_eligibility_clock(self):
        t = self.t
        clock = NOW.replace(hour=13, minute=0, second=0)
        newer = clock + timedelta(minutes=5)
        t.document["issued_at"] = newer.isoformat()
        t.save_source()
        self.assertEqual(t.invoke(now=newer)[0], 0)
        good = t.source.read_bytes()
        history = t.state.read_bytes(), t.stamp.read_bytes()
        t.document["issued_at"] = (newer - timedelta(seconds=1)).isoformat()
        t.save_source()
        old = t.source.read_bytes()
        held = t.root / "held.json"
        for operation in ("ready", "held", "remember"):
            with (
                self.subTest(operation=operation),
                patch.object(
                    publisher,
                    "_utc_now",
                    side_effect=[clock, clock - timedelta(seconds=1)],
                ) as safety,
                patch.object(publisher, "_log_stream", io.StringIO()) as logs,
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as diagnostics,
            ):
                held.write_bytes(old if operation == "held" else good)
                t.source.write_bytes(b'{"broken"' if operation == "held" else old)
                previous = held.read_bytes()
                if operation == "remember":
                    with self.assertRaisesRegex(publisher.RefusedError, "older than"):
                        publisher.remember_good(t.source, held, now=NOW)
                else:
                    selected = publisher.choose_source(t.source, held, now=NOW)
                    self.assertEqual(
                        selected, t.source if operation == "held" else held
                    )
                    if operation == "ready":
                        self.assertIn("older than", diagnostics.getvalue())
                        self.assertNotIn("older than", logs.getvalue())
                    else:
                        self.assertIn("older than", logs.getvalue())
                        self.assertNotIn("older than", diagnostics.getvalue())
                    self.assertEqual(output.getvalue(), "")
                    self.assertNotIn("ignoring future-dated", diagnostics.getvalue())
                    self.assertNotIn("ignoring future-dated", logs.getvalue())
                    self.assertNotIn("ignoring future-dated", output.getvalue())
                safety.assert_called_once_with()
                self.assertEqual(held.read_bytes(), previous)
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)

    def test_history_reader_samples_utc_only_without_pinned_clock(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        with patch.object(publisher, "_utc_now", return_value=NOW) as safety:
            self.assertIsNotNone(
                publisher.read_publication_state(
                    publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
                )
            )
            safety.assert_called_once_with()
        with patch.object(
            publisher, "_utc_now", side_effect=AssertionError("extra clock read")
        ):
            self.assertIsNotNone(
                publisher.read_publication_state(
                    publisher.DEFAULT_REMOTE,
                    publisher.DEFAULT_BRANCH,
                    eligibility_clock=NOW,
                )
            )

    def test_future_output_override_cannot_admit_future_input_and_old_override_cannot_revive_hold(
        self,
    ):
        t = self.t
        held = t.root / "held.json"
        held.write_bytes(t.source.read_bytes())
        previous = held.read_bytes()
        t.document["issued_at"] = (NOW + timedelta(seconds=301)).isoformat()
        t.save_source()
        override = NOW + timedelta(days=10)
        with patch.object(publisher, "build_commit") as build:
            code, _, error = t.invoke(now=override, safety_now=NOW, force=True)
        self.assertEqual(code, 2)
        self.assertIn("in the future", error)
        build.assert_not_called()
        with (
            patch.object(publisher, "_log_stream", io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            self.assertEqual(
                publisher.choose_source(t.source, held, now=override), held
            )
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("in the future", diagnostics.getvalue())
        with self.assertRaisesRegex(publisher.RefusedError, "in the future"):
            publisher.remember_good(t.source, held, now=override)
        self.assertEqual(held.read_bytes(), previous)
        t.source.write_text('{"broken"')
        t.safety_clock.return_value = NOW + timedelta(hours=7)
        with (
            patch.object(publisher, "_log_stream", io.StringIO()) as logs,
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            self.assertEqual(publisher.choose_source(t.source, held, now=NOW), t.source)
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("not valid JSON", diagnostics.getvalue())
        self.assertIn("too old", logs.getvalue())

    def test_final_bytes_window_fingerprint_print_and_receipt_follow_lock_wait(self):
        t = self.t
        before = NOW.replace(minute=59, second=0)
        after = before + timedelta(minutes=10)
        self.assertEqual(t.invoke(now=before)[0], 0)
        old_state = t.state.read_bytes()
        source_bytes = t.source.read_bytes()
        station = {path: path.read_bytes() for path in t.staged.iterdir()}
        reads = []
        original_read = Path.read_bytes
        locked = False

        def read(path):
            if path.resolve() in {
                t.source.resolve(),
                *(item.resolve() for item in station),
            }:
                reads.append(path.resolve())
            return original_read(path)

        @contextlib.contextmanager
        def lock(*args):
            nonlocal locked
            locked = True
            # Forecast bytes stay pinned; station documents must refresh.
            t.source.write_text('{"changed":"after read"}')
            station[t.staged / "current.json"] = publisher.serialise(
                {
                    "metadata": {"observed_at": after.isoformat()},
                    "data": {"outTemp": 61},
                }
            )
            for path, content in station.items():
                path.write_bytes(content)
            yield

        with (
            patch.object(Path, "read_bytes", read),
            patch.object(publisher, "publication_lock", lock),
            patch.object(
                publisher, "_utc_now", side_effect=lambda: after if locked else before
            ),
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, print_payload=True
            )
        self.assertEqual(result.outcome, "pushed")
        tree = t.trees[-1]
        forecast = json.loads(tree["forecast.json"])
        card = json.loads(tree["town-card.json"])
        self.assertEqual(forecast["published_at"], after.isoformat())
        self.assertEqual(card["published_at"], after.isoformat())
        self.assertEqual(
            card["forecast"]["hours"][0]["valid_time"], "2026-10-22T14:00:00+00:00"
        )
        self.assertEqual(output.getvalue().encode(), tree["forecast.json"])
        self.assertEqual(result.receipt.forecast_bytes, tree["forecast.json"])
        self.assertEqual(result.receipt.published_at, after.isoformat())
        self.assertEqual(
            result.receipt.source_sha256, hashlib.sha256(source_bytes).hexdigest()
        )
        self.assertEqual(t.push.call_count, 2)
        self.assertNotEqual(t.state.read_bytes(), old_state)
        for path, content in station.items():
            self.assertEqual(tree[path.name], content)
        self.assertEqual(reads.count(t.source.resolve()), 1)
        for path in station:
            self.assertEqual(reads.count(path.resolve()), 2)
        self.assertEqual(card["observation"]["temp_f"], 61)
        prepared = {
            name: publisher.PreparedFile.document(json.loads(content))
            if name in {"forecast.json", "town-card.json"}
            else publisher.PreparedFile.raw(content)
            for name, content in tree.items()
        }
        self.assertEqual(
            json.loads(t.state.read_bytes())["fingerprint"],
            publisher.publication_fingerprint(
                prepared, publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
            ),
        )

    def test_expiry_and_explicit_output_time_are_evaluated_at_final_preparation(self):
        t = self.t
        t.document["issued_at"] = NOW.isoformat()
        t.save_source()
        before = NOW + timedelta(hours=12)
        # published_at intentionally has whole-second wire precision.
        after = before + timedelta(seconds=1)
        self.assertEqual(t.invoke(now=before)[0], 0)
        self.assertIsNotNone(json.loads(t.trees[-1]["town-card.json"])["forecast"])

        @contextlib.contextmanager
        def lock(*args):
            t.safety_clock.return_value = after
            yield

        with patch.object(publisher, "publication_lock", lock):
            self.assertEqual(t.invoke(now=None)[0], 0)
        card = json.loads(t.trees[-1]["town-card.json"])
        self.assertIsNone(card["forecast"])
        self.assertIsNotNone(card["observation"])
        self.assertEqual(card["published_at"], after.isoformat())
        # An explicit override freezes output time, but not safety eligibility.
        self.assertEqual(t.invoke(now=before, safety_now=after)[0], 0)
        self.assertIsNotNone(json.loads(t.trees[-1]["town-card.json"])["forecast"])
        self.assertEqual(
            json.loads(t.trees[-1]["forecast.json"])["published_at"], before.isoformat()
        )

    def test_future_history_diagnostic_is_once_per_record_and_resets_after_recovery(
        self,
    ):
        t = self.t
        held = t.root / "held.json"
        held.write_bytes(t.source.read_bytes())
        t.document["status"] = "degraded"
        t.save_source()
        publisher.write_publication_state(
            "a" * 64,
            publisher.DEFAULT_REMOTE,
            publisher.DEFAULT_BRANCH,
            "2099-01-01T00:00:00+00:00",
        )
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as logs,
        ):
            selected = publisher.choose_source(t.source, held, now=NOW)
            self.assertEqual(
                publisher.run(source=selected, include_dir=t.staged, now=NOW), 0
            )
        self.assertEqual(
            logs.getvalue().count("ignoring future-dated publication state"), 1
        )
        self.assertIsNotNone(
            publisher.read_publication_state(
                publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
            )
        )
        with contextlib.redirect_stderr(io.StringIO()) as logs:
            for issue in ("2099-01-01T00:00:00+00:00", "2098-01-01T00:00:00+00:00"):
                publisher.write_publication_state(
                    "a" * 64, publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH, issue
                )
                for _ in range(2):
                    self.assertIsNone(
                        publisher.read_publication_state(
                            publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
                        )
                    )
            self.assertEqual(
                logs.getvalue().count("ignoring future-dated publication state"), 2
            )

    def test_helper_implementation_identity_is_diagnostic_not_a_compatibility_gate(
        self,
    ):
        t = self.t
        for version in ("2.4.4", "future-compatible-release", None, "", 4):
            with self.subTest(version=version), patch.dict(town_card.__dict__):
                if version is None:
                    del town_card.TOWN_CARD_IMPLEMENTATION_VERSION
                else:
                    town_card.TOWN_CARD_IMPLEMENTATION_VERSION = version
                code, log, error = t.invoke(force=True)
                self.assertEqual(code, 0, error)
                self.assertIn(
                    f"implementation {version if isinstance(version, str) and version else 'unversioned'}",
                    log,
                )
                self.assertIn("API 4", log)
                self.assertIn(town_card.__file__, log)
                t.assert_core_files(card=True)
                self.assertNotIn(
                    "TOWN_CARD_IMPLEMENTATION_VERSION",
                    json.loads(t.trees[-1]["town-card.json"]),
                )


if __name__ == "__main__":
    unittest.main()

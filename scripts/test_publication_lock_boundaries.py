"""Preflight refusal, authoritative station refresh, and output after unlocking."""

import base64
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration

NOW = integration.NOW

PIPE_PROCESS = """\
import json,subprocess,sys
from datetime import datetime
from pathlib import Path
import publish_forecast as p
role,source,staged=sys.argv[1:]
root=Path.home()
p._utc_now=lambda: datetime.fromisoformat('2026-10-22T12:48:11+00:00')
p.PUBLICATION_LOCK_TIMEOUT_S=1
def push(git_dir,remote,branch,commit):
    body=subprocess.check_output([p.GIT,'show',commit+':forecast.json'],env=p._git_env(git_dir))
    (root/(role+'.tree')).write_bytes(body)
    (root/(role+'.pushed')).touch()
p.push=push
if role=='printed':
    original=sys.stdout
    class Output:
        def write(self,value):
            (root/'printed.writing').touch()
            return original.write(value)
        def flush(self): return original.flush()
    sys.stdout=Output()
result=p.run_with_receipt(source=source,include_dir=staged,
    now=datetime.fromisoformat('2026-10-22T12:48:11+00:00'),
    print_payload=role=='printed',force=True)
if result.receipt:
    (root/(role+'.receipt')).write_text(json.dumps(result.receipt.to_dict()))
raise SystemExit(result.exit_code)
"""


class PublicationLockBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_known_invalid_input_refuses_without_trying_a_busy_lock(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        document = copy.deepcopy(t.document)
        station = (t.staged / "current.json").read_bytes()
        for case in ("schema", "status", "coordinates", "station"):
            with self.subTest(case=case):
                try:
                    t.document = copy.deepcopy(document)
                    if case == "schema":
                        t.document["schema_version"] = 999
                    elif case == "status":
                        t.document["status"] = "broken"
                    elif case == "coordinates":
                        t.document["latitude"] = 35
                    else:
                        (t.staged / "current.json").write_bytes(b'{"bad":NaN}')
                    t.save_source()
                    lock = publisher.publication_lock
                    with (
                        lock(publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH),
                        patch.object(publisher, "PUBLICATION_LOCK_TIMEOUT_S", 0),
                        patch.object(
                            publisher, "publication_lock", wraps=lock
                        ) as acquire,
                        patch.object(publisher, "build_commit") as build,
                    ):
                        code, output, error = t.invoke(print_payload=True)
                    self.assertEqual(code, 2)
                    self.assertEqual(output, "")
                    self.assertIn("refusing to publish", error)
                    self.assertNotIn("Traceback", error)
                    acquire.assert_not_called()
                    build.assert_not_called()
                    self.assertEqual(
                        (t.state.read_bytes(), t.stamp.read_bytes()), history
                    )
                    self.assertEqual(t.push.call_count, 1)
                finally:
                    t.document = copy.deepcopy(document)
                    t.save_source()
                    (t.staged / "current.json").write_bytes(station)

        # A valid input still reports lock failure, without provisional stdout.
        with (
            publisher.publication_lock(
                publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
            ),
            patch.object(publisher, "PUBLICATION_LOCK_TIMEOUT_S", 0),
        ):
            code, output, error = t.invoke(print_payload=True)
        self.assertEqual(code, 3)
        self.assertEqual(output, "")
        self.assertIn("timed out", error)

    def test_waiting_reader_refreshes_station_after_a_newer_same_issue_push(self):
        t = self.t
        lock = publisher.publication_lock
        newer = {
            "metadata": {"observed_at": NOW.isoformat()},
            "data": {"outTemp": 61},
        }

        @contextlib.contextmanager
        def competing_publisher(remote, branch):
            (t.staged / "current.json").write_bytes(publisher.serialise(newer))
            with patch.object(publisher, "publication_lock", lock):
                result = publisher.run_with_receipt(
                    source=t.source, include_dir=t.staged, now=NOW
                )
            self.assertEqual(result.outcome, "pushed")
            with lock(remote, branch):
                yield

        with patch.object(publisher, "publication_lock", competing_publisher):
            code, _, error = t.invoke(now=NOW + timedelta(hours=1))
        self.assertEqual(code, 0, error)
        self.assertEqual(t.push.call_count, 2)
        for tree in t.trees:
            self.assertEqual(json.loads(tree["current.json"]), newer)
            self.assertEqual(
                json.loads(tree["forecast.json"])["issued_at"], t.document["issued_at"]
            )
            observation = json.loads(tree["town-card.json"])["observation"]
            self.assertEqual(observation["observed_at"], NOW.isoformat())
            self.assertEqual(observation["temp_f"], 61)

    def test_invalid_or_missing_refreshed_station_refuses_without_fallback(self):
        t = self.t
        (t.staged / "additional.json").write_bytes(b'{"extra":0}\n')
        self.assertEqual(t.invoke()[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        lock = publisher.publication_lock
        for case, name in (
            ("invalid", "current.json"),
            ("missing", "current.json"),
            ("missing", "daily.json"),
            ("missing", "hourly.json"),
            ("missing", "additional.json"),
        ):
            path = t.staged / name
            original = path.read_bytes()
            with self.subTest(case=case, name=name):
                try:

                    @contextlib.contextmanager
                    def changed_station(remote, branch):
                        if case == "invalid":
                            path.write_bytes(b'{"truncated":')
                        else:
                            path.unlink()
                        with lock(remote, branch):
                            yield

                    with (
                        patch.object(publisher, "publication_lock", changed_station),
                        patch.object(publisher, "build_commit") as build,
                    ):
                        code, output, error = t.invoke(print_payload=True, force=True)
                    self.assertEqual(code, 2)
                    self.assertIn(name, error)
                    self.assertNotIn("Traceback", error)
                    self.assertEqual(output, "")
                    build.assert_not_called()
                    self.assertEqual(
                        (t.state.read_bytes(), t.stamp.read_bytes()), history
                    )
                    self.assertEqual(t.push.call_count, 1)
                finally:
                    path.write_bytes(original)

    def test_incomplete_station_staging_refuses_before_locking_in_all_modes(self):
        t = self.t
        extra = b'{ "extra": 0 }\n'
        (t.staged / "additional.json").write_bytes(extra)
        self.assertEqual(t.invoke()[0], 0)
        self.assertEqual(t.trees[-1]["additional.json"], extra)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        originals = {
            name: (t.staged / name).read_bytes()
            for name in ("current.json", "daily.json", "hourly.json")
        }
        for absent in [(name,) for name in sorted(originals)] + [
            tuple(sorted(originals))
        ]:
            for flags in ({}, {"dry_run": True}, {"no_push": True}):
                with self.subTest(absent=absent, flags=flags):
                    try:
                        for name in absent:
                            (t.staged / name).unlink()
                        with (
                            patch.object(publisher, "publication_lock") as lock,
                            patch.object(publisher, "build_commit") as build,
                        ):
                            code, output, error = t.invoke(
                                print_payload=True, force=True, **flags
                            )
                        self.assertEqual(code, 2)
                        self.assertEqual(output, "")
                        self.assertIn("missing required station files", error)
                        for name in absent:
                            self.assertIn(name, error)
                        self.assertNotIn("Traceback", error)
                        lock.assert_not_called()
                        build.assert_not_called()
                        self.assertEqual(t.push.call_count, 1)
                        self.assertEqual(
                            (t.state.read_bytes(), t.stamp.read_bytes()), history
                        )
                    finally:
                        for name, content in originals.items():
                            (t.staged / name).write_bytes(content)

        # An empty directory is refused too; forecast-only publication remains explicit.
        for path in t.staged.glob("*.json"):
            path.unlink()
        code, _, error = t.invoke()
        self.assertEqual(code, 2)
        self.assertIn("missing required station files", error)
        code, _, error = t.invoke(station=False, force=True)
        self.assertEqual(code, 0, error)
        self.assertTrue(set(originals).isdisjoint(t.trees[-1]))

    def test_inspection_modes_prepare_and_read_station_once_without_locking(self):
        t = self.t
        read = Path.read_bytes
        for flags in (
            {"dry_run": True},
            {"no_push": True},
            {"dry_run": True, "no_push": True},
        ):
            with self.subTest(flags=flags):
                reads = []

                def tracked(path):
                    reads.append(path.resolve())
                    return read(path)

                with (
                    patch.object(Path, "read_bytes", tracked),
                    patch.object(publisher, "publication_lock") as lock,
                    patch.object(
                        publisher,
                        "prepare_publishable_forecast",
                        wraps=publisher.prepare_publishable_forecast,
                    ) as prepare,
                ):
                    code, _, error = t.invoke(**flags)
                self.assertEqual(code, 0, error)
                lock.assert_not_called()
                self.assertEqual(prepare.call_count, 1)
                for path in [t.source, *t.staged.iterdir()]:
                    self.assertEqual(reads.count(path.resolve()), 1)
                self.assertFalse(t.state.exists())
                self.assertFalse(t.stamp.exists())
                t.push.assert_not_called()

    def test_print_writes_and_flushes_after_unlocking_for_every_prepared_outcome(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        original = t.source.read_bytes()
        lock = publisher.publication_lock
        held = False

        @contextlib.contextmanager
        def tracked_lock(remote, branch):
            nonlocal held
            with lock(remote, branch):
                held = True
                try:
                    yield
                finally:
                    held = False

        for outcome in (
            "pushed",
            "unchanged",
            "refused",
            "failed",
            "dry-run",
            "built-only",
        ):
            with self.subTest(outcome=outcome):
                calls = []
                owner = self

                class Output(io.StringIO):
                    def write(self, value):
                        owner.assertFalse(held)
                        calls.append("write")
                        return super().write(value)

                    def flush(self):
                        owner.assertFalse(held)
                        calls.append("flush")
                        return super().flush()

                try:
                    flags = {"force": outcome in {"pushed", "failed"}}
                    if outcome == "refused":
                        t.document["issued_at"] = (
                            NOW + timedelta(seconds=301)
                        ).isoformat()
                        t.save_source()
                    if outcome == "dry-run":
                        flags["dry_run"] = True
                    if outcome == "built-only":
                        flags["no_push"] = True
                    with (
                        patch.object(publisher, "publication_lock", tracked_lock),
                        patch.object(
                            publisher,
                            "push",
                            side_effect=publisher.GitError("injected push failure"),
                        )
                        if outcome == "failed"
                        else contextlib.nullcontext(),
                        contextlib.redirect_stdout(Output()) as output,
                        contextlib.redirect_stderr(io.StringIO()),
                    ):
                        result = publisher.run_with_receipt(
                            source=t.source,
                            include_dir=t.staged,
                            now=NOW,
                            print_payload=True,
                            **flags,
                        )
                    self.assertEqual(result.outcome, outcome)
                    self.assertEqual(calls, ["write", "flush"])
                    self.assertEqual(
                        json.loads(output.getvalue())["issued_at"],
                        t.document["issued_at"],
                    )
                    if result.receipt:
                        self.assertEqual(
                            output.getvalue().encode(), result.receipt.forecast_bytes
                        )
                        self.assertEqual(
                            output.getvalue().encode(), t.trees[-1]["forecast.json"]
                        )
                finally:
                    t.source.write_bytes(original)
                    t.document = json.loads(original)

    def test_blocked_stdout_pipe_does_not_block_a_second_publisher(self):
        t = self.t
        t.document["sources"] = ["fixture" * 400_000]
        t.save_source()
        script_dir = str(Path(publisher.__file__).parent)

        def start(role):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    PIPE_PROCESS,
                    role,
                    str(t.source),
                    str(t.staged),
                ],
                env={
                    "HOME": str(t.root),
                    "PATH": os.defpath,
                    "PYTHONPATH": script_dir,
                    "LOCATION_LATITUDE": "34.25",
                    "LOCATION_LONGITUDE": "-117.19",
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            def cleanup():
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=10)

            self.addCleanup(cleanup)
            return process

        first = start("printed")
        deadline = time.monotonic() + 20
        while not (t.root / "printed.writing").exists():
            if first.poll() is not None:
                self.fail(f"printed publisher exited early: {first.communicate()[1]!r}")
            if time.monotonic() > deadline:
                self.fail("timed out waiting for the stdout write")
            time.sleep(0.01)
        self.assertTrue((t.root / "printed.pushed").exists())
        self.assertIsNone(first.poll())
        second = start("second")
        _, error = second.communicate(timeout=20)
        self.assertEqual(second.returncode, 0, error)
        self.assertTrue((t.root / "second.pushed").exists())
        self.assertIsNone(first.poll())
        output, error = first.communicate(timeout=20)
        self.assertEqual(first.returncode, 0, error)
        self.assertGreater(len(output), 2_000_000)
        self.assertEqual(output, (t.root / "printed.tree").read_bytes())
        receipt = json.loads((t.root / "printed.receipt").read_text())
        self.assertEqual(output, base64.b64decode(receipt["forecast_base64"]))


if __name__ == "__main__":
    unittest.main()

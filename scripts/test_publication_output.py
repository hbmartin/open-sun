"""Publication outcomes survive failed output; unexpected failures emit no artifact."""

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration

NOW = integration.NOW

CLOSED_PIPE_PROCESS = """\
import contextlib,io,json,subprocess,sys
from datetime import datetime,timedelta
from pathlib import Path
import publish_forecast as p
mode,source,staged=sys.argv[1:]
root=Path.home()
now=datetime.fromisoformat('2026-10-22T12:48:11+00:00')
p._utc_now=lambda: now
p.PUBLICATION_LOCK_TIMEOUT_S=1
pushes=0
def push(git_dir,remote,branch,commit):
    global pushes
    if mode=='failed': raise p.GitError('injected push failure')
    pushes+=1
    body=subprocess.check_output([p.GIT,'show',commit+':forecast.json'],env=p._git_env(git_dir))
    (root/'tree').write_bytes(body)
p.push=push
if mode=='unchanged':
    with contextlib.redirect_stdout(io.StringIO()):
        seeded=p.run_with_receipt(source=source,include_dir=staged,now=now,print_payload=True)
    assert seeded.outcome=='pushed'
    pushes=0
if mode=='refused':
    document=json.loads(Path(source).read_bytes())
    document['issued_at']=(now+timedelta(seconds=301)).isoformat()
    Path(source).write_text(json.dumps(document))
state=p.publication_state_path(p.DEFAULT_REMOTE,p.DEFAULT_BRANCH)
def history():
    return {name:path.read_text() if path.exists() else None for name,path in [('stamp',p.STAMP),('state',state)]}
before=history()
original=sys.stdout
class Output:
    def write(self,value):
        try: return original.write(value)
        except OSError:
            (root/'failed-at').write_text('write')
            raise
    def flush(self):
        try: return original.flush()
        except OSError:
            (root/'failed-at').write_text('flush')
            raise
    def fileno(self): return original.fileno()
sys.stdout=Output()
run=p._run_with_output
def recorded(**options):
    result,failed=run(**options)
    (root/'result.json').write_text(json.dumps({'exit_code':result.exit_code,'outcome':result.outcome,
        'output_failed':failed,'receipt':result.receipt.to_dict() if result.receipt else None}))
    return result,failed
p._run_with_output=recorded
args=['--source',source,'--include-dir',staged,'--print']
if mode in {'pushed','failed','refused'}: args+=['--force']
if mode=='dry-run': args+=['--dry-run']
if mode=='built-only': args+=['--no-push']
code=p._standalone_main(args)
(root/'history.json').write_text(json.dumps({'before':before,'after':history(),'pushes':pushes}))
raise SystemExit(code)
"""


class PublicationOutputTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_output_errors_preserve_all_prepared_results_and_receipts(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        original = t.source.read_bytes()
        for outcome, code in (
            ("pushed", 0),
            ("unchanged", 0),
            ("refused", 2),
            ("failed", 3),
            ("dry-run", 0),
            ("built-only", 0),
        ):
            for failing in ("write", "flush"):
                with self.subTest(outcome=outcome, failing=failing):
                    history = t.state.read_bytes(), t.stamp.read_bytes()
                    pushes = t.push.call_count

                    class Output(io.StringIO):
                        def write(self, value):
                            if failing == "write":
                                raise BrokenPipeError("closed consumer")
                            return super().write(value)

                        def flush(self):
                            if failing == "flush":
                                raise OSError("injected flush failure")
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
                            contextlib.redirect_stdout(Output()) as output,
                            contextlib.redirect_stderr(io.StringIO()) as error,
                            patch.object(publisher.os, "dup2") as dup2,
                            patch.object(
                                publisher,
                                "push",
                                side_effect=publisher.GitError("injected push failure"),
                            )
                            if outcome == "failed"
                            else contextlib.nullcontext(),
                        ):
                            result = publisher.run_with_receipt(
                                source=t.source,
                                include_dir=t.staged,
                                now=NOW,
                                print_payload=True,
                                **flags,
                            )
                            self.assertIs(sys.stdout, output)
                        self.assertEqual(
                            (result.exit_code, result.outcome), (code, outcome)
                        )
                        self.assertTrue(result.output_failed)
                        self.assertIn(
                            "could not write --print output", error.getvalue()
                        )
                        self.assertIn(f"{outcome} (exit {code})", error.getvalue())
                        self.assertNotIn("Traceback", error.getvalue())
                        dup2.assert_not_called()
                        if outcome == "pushed":
                            self.assertEqual(t.push.call_count, pushes + 1)
                            self.assertEqual(
                                result.receipt.forecast_bytes,
                                t.trees[-1]["forecast.json"],
                            )
                            self.assertEqual(
                                result.receipt.commit, t.push.call_args.args[3]
                            )
                            self.assertLess(
                                error.getvalue().index("published "),
                                error.getvalue().index("warning: could not write"),
                            )
                        else:
                            self.assertIsNone(result.receipt)
                            self.assertEqual(t.push.call_count, pushes)
                            self.assertEqual(
                                (t.state.read_bytes(), t.stamp.read_bytes()), history
                            )
                        with patch.object(publisher, "PUBLICATION_LOCK_TIMEOUT_S", 0):
                            with publisher.publication_lock(
                                publisher.DEFAULT_REMOTE, publisher.DEFAULT_BRANCH
                            ):
                                pass
                    finally:
                        t.source.write_bytes(original)
                        t.document = json.loads(original)

    def test_unexpected_errors_and_interrupts_never_print_or_get_replaced(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        for failure in (
            OSError("cache unavailable"),
            RuntimeError("unexpected bug"),
            KeyboardInterrupt(),
        ):
            for broken in (False, True):
                with self.subTest(failure=type(failure).__name__, broken=broken):

                    class Output(io.StringIO):
                        def write(self, value):
                            if broken:
                                raise BrokenPipeError("must not mask original error")
                            return super().write(value)

                    with (
                        contextlib.redirect_stdout(Output()) as output,
                        contextlib.redirect_stderr(io.StringIO()),
                        patch.object(
                            publisher.tempfile, "mkdtemp", side_effect=failure
                        ),
                        patch.object(publisher, "build_commit") as build,
                        self.assertRaises(type(failure)) as caught,
                    ):
                        publisher.run_with_receipt(
                            source=t.source,
                            include_dir=t.staged,
                            now=NOW,
                            print_payload=True,
                            force=True,
                        )
                    self.assertIs(caught.exception, failure)
                    self.assertEqual(output.getvalue(), "")
                    build.assert_not_called()
                    self.assertEqual(t.push.call_count, 1)
                    self.assertEqual(
                        (t.state.read_bytes(), t.stamp.read_bytes()), history
                    )

    def test_real_publication_samples_safety_clock_only_under_lock(self):
        t = self.t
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

        def safety_time():
            self.assertTrue(held)
            return NOW

        before = datetime.now(UTC)
        with (
            patch.object(publisher, "publication_lock", tracked_lock),
            patch.object(publisher, "_utc_now", side_effect=safety_time) as safety,
            patch.object(
                publisher,
                "prepare_publishable_forecast",
                wraps=publisher.prepare_publishable_forecast,
            ) as prepare,
        ):
            code, _, error = t.invoke(now=None)
        after = datetime.now(UTC)
        self.assertEqual(code, 0, error)
        safety.assert_called_once_with()
        self.assertEqual(prepare.call_count, 2)
        self.assertLessEqual(before, prepare.call_args_list[0].args[1])
        self.assertLessEqual(prepare.call_args_list[0].args[1], after)
        self.assertEqual(prepare.call_args_list[1].args[1], NOW)
        self.assertEqual(
            json.loads(t.trees[-1]["forecast.json"])["published_at"], NOW.isoformat()
        )

    def test_inspection_retains_injected_preparation_clock(self):
        t = self.t
        for flag in ("dry_run", "no_push"):
            with (
                self.subTest(flag=flag),
                patch.object(publisher, "_utc_now", side_effect=[NOW]) as clock,
            ):
                code, output, error = t.invoke(
                    now=None, print_payload=True, **{flag: True}
                )
                self.assertEqual(code, 0, error)
                self.assertEqual(json.loads(output)["published_at"], NOW.isoformat())
                clock.assert_called_once_with()
                self.assertFalse(t.state.exists())
                self.assertFalse(t.stamp.exists())

    def test_cli_closed_pipe_preserves_every_exit_code_through_shutdown(self):
        t = self.t
        for phase in ("write", "flush"):
            for outcome, code in (
                ("pushed", 0),
                ("unchanged", 0),
                ("refused", 2),
                ("failed", 3),
                ("dry-run", 0),
                ("built-only", 0),
            ):
                with self.subTest(phase=phase, outcome=outcome):
                    home = t.root / f"closed-{phase}-{outcome}"
                    (home / "Library/Caches").mkdir(parents=True)
                    document = dict(t.document)
                    if phase == "write":
                        document["sources"] = [
                            "pipe" * (io.DEFAULT_BUFFER_SIZE // 2 + 1)
                        ]
                    source = home / "forecast.json"
                    source.write_bytes(publisher.serialise(document))
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-c",
                            CLOSED_PIPE_PROCESS,
                            outcome,
                            str(source),
                            str(t.staged),
                        ],
                        env={
                            "HOME": str(home),
                            "PATH": os.defpath,
                            "PYTHONPATH": str(Path(publisher.__file__).parent),
                            "LOCATION_LATITUDE": "34.25",
                            "LOCATION_LONGITUDE": "-117.19",
                        },
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    try:
                        process.stdout.close()
                        process.stdout = None
                        _, error = process.communicate(timeout=30)
                    finally:
                        if process.poll() is None:
                            process.kill()
                            process.communicate(timeout=10)
                    self.assertEqual(process.returncode, code, error)
                    self.assertNotIn(b"Traceback", error)
                    self.assertNotIn(b"Exception ignored", error)
                    self.assertIn(b"could not write --print output", error)
                    self.assertEqual((home / "failed-at").read_text(), phase)
                    result = json.loads((home / "result.json").read_text())
                    self.assertEqual(
                        (result["exit_code"], result["outcome"]), (code, outcome)
                    )
                    self.assertTrue(result["output_failed"])
                    history = json.loads((home / "history.json").read_text())
                    if outcome == "pushed":
                        self.assertEqual(history["pushes"], 1)
                        self.assertIsNone(history["before"]["state"])
                        self.assertIsNotNone(history["after"]["state"])
                        self.assertEqual(
                            history["after"]["stamp"].strip(), t.document["issued_at"]
                        )
                        self.assertEqual(
                            base64.b64decode(result["receipt"]["forecast_base64"]),
                            (home / "tree").read_bytes(),
                        )
                        self.assertIn(b"published ", error)
                    else:
                        self.assertEqual(history["pushes"], 0)
                        self.assertEqual(history["before"], history["after"])
                        self.assertIsNone(result["receipt"])


if __name__ == "__main__":
    unittest.main()

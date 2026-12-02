"""Real process shutdown with closed diagnostics, merged pipes and repair failures."""

import base64
import json
import os
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path

import publish_forecast as publisher
import test_publish_town_card as integration

PROCESS = """\
import contextlib,io,json,os,subprocess,sys,time
from datetime import datetime,timedelta
from pathlib import Path
import publish_forecast as p
channel,mode,source,staged=sys.argv[1:]
root=Path.home();now=datetime.fromisoformat('2026-10-22T12:48:11+00:00')
p._utc_now=lambda:now
p.PUBLICATION_LOCK_TIMEOUT_S=1
pushes=0
def push(git_dir,remote,branch,commit):
    global pushes
    if mode=='failed':raise p.GitError('injected push failure')
    pushes+=1
    body=subprocess.check_output([p.GIT,'show',commit+':forecast.json'],env=p._git_env(git_dir),stderr=subprocess.PIPE)
    (root/'tree').write_bytes(body)
p.push=push
if mode=='unchanged' or channel=='log':
    with contextlib.redirect_stdout(io.StringIO()):
        seed=p.run_with_receipt(source=source,include_dir=staged,now=now,print_payload=True)
    assert seed.outcome=='pushed'
    pushes=0
if mode=='refused':
    document=json.loads(Path(source).read_bytes())
    document['issued_at']=(now+timedelta(seconds=301)).isoformat()
    Path(source).write_text(json.dumps(document))
state=p.publication_state_path(p.DEFAULT_REMOTE,p.DEFAULT_BRANCH)
def history():
    return {name:path.read_text() if path.exists() else None for name,path in [('stamp',p.STAMP),('state',state)]}
before=history()
if channel in {'merged','nofileno'}:
    original=sys.stdout
    class Output:
        def write(self,value):
            if channel=='merged':
                deadline=time.monotonic()+20
                while not (root/'release').exists():
                    if time.monotonic()>deadline:raise RuntimeError('reader did not release output')
                    time.sleep(.01)
            return original.write(value)
        def flush(self):return original.flush()
        def fileno(self):
            if channel=='nofileno':raise io.UnsupportedOperation('fileno')
            return original.fileno()
        def close(self):return original.close()
    sys.stdout=Output()
if channel=='dup2':
    def broken_dup2(*args):raise OSError('injected descriptor repair failure')
    p.os.dup2=broken_dup2
if channel=='closed-fd':os.close(1)
if mode=='unexpected':
    def broken_cache(*args,**kwargs):raise RuntimeError('original core failure')
    p.tempfile.mkdtemp=broken_cache
run=p._run_with_output
def recorded(**options):
    result,failed=run(**options)
    (root/'result.json').write_text(json.dumps({'exit_code':result.exit_code,'outcome':result.outcome,
        'output_failed':result.output_failed,'receipt':result.receipt.to_dict() if result.receipt else None}))
    return result,failed
p._run_with_output=recorded
args=['--source',source,'--include-dir',staged,'--force']
if channel!='log':args+=['--print']
if mode=='unchanged':args.remove('--force')
if mode=='dry-run':args+=['--dry-run']
if mode=='built-only':args+=['--no-push']
try:
    code=p._standalone_main(args)
except BaseException as exc:
    (root/'exception.json').write_text(json.dumps({'type':type(exc).__name__,'message':str(exc)}))
    raise
finally:
    (root/'history.json').write_text(json.dumps({'before':before,'after':history(),'pushes':pushes}))
raise SystemExit(code)
"""


class StreamShutdownTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def run_process(self, channel, outcome):
        t = self.t
        home = t.root / f"{channel}-{outcome}"
        (home / "Library/Caches").mkdir(parents=True)
        source = home / "forecast.json"
        source.write_bytes(t.source.read_bytes())
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                PROCESS,
                channel,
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
            stderr=subprocess.STDOUT if channel == "merged" else subprocess.PIPE,
        )
        try:
            if channel == "merged":
                diagnostic = b""
                deadline = time.monotonic() + 20
                while not any(
                    line.startswith(b"published ") for line in diagnostic.splitlines()
                ):
                    ready, _, _ = select.select(
                        [process.stdout], [], [], max(0, deadline - time.monotonic())
                    )
                    if not ready:
                        self.fail("timed out waiting for published diagnostic")
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        self.fail(
                            f"publisher ended before published diagnostic: {diagnostic!r}"
                        )
                    diagnostic += chunk
                process.stdout.close()
                process.stdout = None
                (home / "release").touch()
            elif channel == "stderr":
                process.stderr.close()
                process.stderr = None
            elif channel in {"log", "dup2", "nofileno"}:
                process.stdout.close()
                process.stdout = None
            output, error = process.communicate(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
        return home, process.returncode, output or b"", error or b""

    def assert_outcome(self, channel, outcome, code):
        home, actual, output, error = self.run_process(channel, outcome)
        self.assertEqual(
            actual,
            code,
            (
                error,
                (home / "exception.json").read_text()
                if (home / "exception.json").exists()
                else None,
            ),
        )
        self.assertNotIn(b"Traceback", error)
        self.assertNotIn(b"Exception ignored", error)
        result = json.loads((home / "result.json").read_text())
        self.assertEqual((result["exit_code"], result["outcome"]), (code, outcome))
        self.assertTrue(result["output_failed"])
        history = json.loads((home / "history.json").read_text())
        if outcome == "pushed":
            self.assertEqual(history["pushes"], 1)
            self.assertIsNotNone(history["after"]["state"])
            self.assertEqual(
                history["after"]["stamp"].strip(), self.t.document["issued_at"]
            )
            self.assertEqual(
                base64.b64decode(result["receipt"]["forecast_base64"]),
                (home / "tree").read_bytes(),
            )
        else:
            self.assertIsNone(result["receipt"])
            self.assertEqual(history["pushes"], 0)
            self.assertEqual(history["before"], history["after"])
        if channel == "stderr":
            self.assertEqual(
                json.loads(output)["issued_at"],
                json.loads((home / "forecast.json").read_text())["issued_at"],
            )

    def test_closed_stderr_preserves_all_outcomes_through_shutdown(self):
        for outcome, code in [
            ("pushed", 0),
            ("unchanged", 0),
            ("refused", 2),
            ("failed", 3),
            ("dry-run", 0),
            ("built-only", 0),
        ]:
            with self.subTest(outcome=outcome):
                self.assert_outcome("stderr", outcome, code)

    def test_merged_pipe_and_recovery_failures_preserve_success(self):
        for channel in ("merged", "log", "closed-fd", "dup2", "nofileno"):
            with self.subTest(channel=channel):
                self.assert_outcome(channel, "pushed", 0)

    def test_cleanup_preserves_original_unexpected_exception(self):
        home, code, output, error = self.run_process("log", "unexpected")
        self.assertEqual(code, 1, error)
        self.assertIn(b"RuntimeError: original core failure", error)
        self.assertNotIn(b"BrokenPipeError", error)
        self.assertNotIn(b"Exception ignored", error)
        self.assertEqual(output, b"")
        self.assertFalse((home / "result.json").exists())
        history = json.loads((home / "history.json").read_text())
        self.assertEqual(history["before"], history["after"])
        self.assertEqual(history["pushes"], 0)


if __name__ == "__main__":
    unittest.main()

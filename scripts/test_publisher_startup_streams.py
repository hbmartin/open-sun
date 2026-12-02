"""Absent descriptors at interpreter startup differ from later broken pipes."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import publish_forecast as forecast
import publish_station as station
import test_publish_town_card as integration

PROCESS = """\
import json,os,sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
kind,route,mode,source,staged=sys.argv[1:]
root=Path.home()
(root/'startup.json').write_text(json.dumps({'stdout_none':sys.stdout is None,'stderr_none':sys.stderr is None}))
if kind=='forecast':
    import publish_forecast as p
    p._utc_now=lambda:datetime.fromisoformat('2026-10-22T12:48:11+00:00')
    p.push=lambda *args:(root/'pushed').touch()
    run=p._run_with_output
    def recorded(**options):
        result,failed=run(**options)
        (root/'result.json').write_text(json.dumps({'outcome':result.outcome,'output_failed':result.output_failed,'receipt':result.receipt is not None}))
        return result,failed
    p._run_with_output=recorded
    args=['--source',source,'--include-dir',staged]
    if mode=='dry':args+=['--dry-run']
    if mode=='build':args+=['--no-push']
    if mode=='print':args+=['--dry-run','--print']
    if mode=='publish':args+=['--force']
else:
    import publish_station as p
    p.resolve_database=lambda *_:root/'unused.db'
    documents={path.name:json.loads(path.read_bytes()) for path in Path(staged).glob('*.json')}
    def build(**options):
        if mode=='refused':raise p.RefusedError('injected empty database')
        return documents
    p.build_documents=build
    args=['--out-dir',str(root/'station-output')]
    if mode.startswith('print'):
        args+=['--print']
        if mode=='print-large':documents['current.json']['padding']='x'*200000
entry=p.main if route=='imported' else p._standalone_main
if route=='imported' and mode=='print':
    out,error=sys.stdout,sys.stderr
    with patch.object(out,'close',wraps=out.close) as close,patch.object(error,'close',wraps=error.close) as close_error,patch.object(os,'dup2') as dup2:
        code=entry(args)
        ownership={'same_stdout':sys.stdout is out,'same_stderr':sys.stderr is error,'closed':out.closed,'close_calls':close.call_count,'stderr_close_calls':close_error.call_count,'dup2_calls':dup2.call_count}
    (root/'ownership.json').write_text(json.dumps(ownership))
    # The embedding caller owns shutdown cleanup; its publisher may not do it.
    with open(os.devnull,'w') as sink:os.dup2(sink.fileno(),out.fileno())
else:
    code=entry(args)
(root/'returned').write_text(str(code))
raise SystemExit(code)
"""


class StartupStreamTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def run_process(self, kind, channel, mode, route="standalone"):
        t = self.t
        home = t.root / f"{kind}-{channel}-{mode}-{route}"
        (home / "Library/Caches").mkdir(parents=True)
        source = home / "forecast.json"
        document = dict(t.document)
        if mode == "refused":
            document["schema_version"] = 999
        source.write_text(json.dumps(document))
        staged = t.staged
        if kind == "station":
            staged = home / "station-input"
            staged.mkdir()
            for name in ("current.json", "daily.json", "hourly.json"):
                value = json.loads((t.staged / name).read_bytes())
                if name == "hourly.json":
                    value = {"data": {"2026-10-22": [None]}}
                (staged / name).write_text(json.dumps(value))
        argv = [
            sys.executable,
            "-c",
            PROCESS,
            kind,
            route,
            mode,
            str(source),
            str(staged),
        ]
        if channel in {"stdout", "stderr", "both"}:
            closure = {
                "stdout": 'exec "$@" 1>&-',
                "stderr": 'exec "$@" 2>&-',
                "both": 'exec "$@" 1>&- 2>&-',
            }[channel]
            argv = ["/bin/sh", "-c", closure, "startup-stream", *argv]
        child = subprocess.Popen(
            argv,
            env={
                "HOME": str(home),
                "PATH": os.defpath,
                "PYTHONPATH": str(Path(forecast.__file__).parent),
                "LOCATION_LATITUDE": "34.25",
                "LOCATION_LONGITUDE": "-117.19",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if channel == "merged-pipe" else subprocess.PIPE,
        )
        try:
            if channel in {"pipe", "merged-pipe"}:
                child.stdout.close()
                child.stdout = None
            output, error = child.communicate(timeout=30)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=10)
        return home, child.returncode, output or b"", error or b""

    def test_forecast_absent_startup_streams_preserve_codes_and_flags(self):
        for channel, mode, expected in [
            ("stdout", "dry", 0),
            ("stdout", "build", 0),
            ("stdout", "publish", 0),
            ("stdout", "print", 0),
            ("stderr", "refused", 2),
            ("both", "publish", 0),
        ]:
            with self.subTest(channel=channel, mode=mode):
                home, code, output, error = self.run_process("forecast", channel, mode)
                self.assertEqual(code, expected, error)
                startup = json.loads((home / "startup.json").read_text())
                self.assertEqual(
                    startup,
                    {
                        "stdout_none": channel in {"stdout", "both"},
                        "stderr_none": channel in {"stderr", "both"},
                    },
                )
                self.assertEqual((home / "returned").read_text(), str(expected))
                result = json.loads((home / "result.json").read_text())
                self.assertFalse(result["output_failed"])
                self.assertEqual((home / "pushed").exists(), mode == "publish")
                history = home / "Library/Application Support/grounded-weather-forecast"
                self.assertEqual(
                    (history / "last-published").exists(), mode == "publish"
                )
                self.assertEqual(
                    bool(list((history / "last-published-states").glob("*.json"))),
                    mode == "publish",
                )

    def test_station_absent_streams_preserve_writes_print_and_refusal(self):
        for channel, mode, expected in [
            ("stdout", "publish", 0),
            ("stdout", "print", 0),
            ("stderr", "refused", 2),
            ("both", "publish", 0),
            ("pipe", "publish", 0),
        ]:
            with self.subTest(channel=channel, mode=mode):
                home, code, output, error = self.run_process("station", channel, mode)
                self.assertEqual(code, expected, error)
                self.assertNotIn(b"Exception ignored", error)
                self.assertNotIn(b"Traceback", error)
                destination = home / "station-output"
                self.assertEqual(destination.exists(), mode == "publish")
                if mode == "publish":
                    for name in ("current.json", "daily.json", "hourly.json"):
                        self.assertEqual(
                            (destination / name).read_bytes(),
                            station.serialise(
                                json.loads((home / "station-input" / name).read_bytes())
                            ),
                        )
                    self.assertEqual(list(destination.glob("*.partial")), [])

    def test_imported_main_leaves_process_shutdown_to_its_caller(self):
        for route in ("imported", "standalone"):
            with self.subTest(route=route):
                home, code, output, error = self.run_process(
                    "forecast", "pipe", "print", route
                )
                self.assertEqual((home / "returned").read_text(), "0")
                self.assertEqual(code, 0, error)
                self.assertTrue(
                    json.loads((home / "result.json").read_text())["output_failed"]
                )
                self.assertNotIn(b"Exception ignored", error)
                if route == "imported":
                    self.assertEqual(
                        json.loads((home / "ownership.json").read_text()),
                        {
                            "same_stdout": True,
                            "same_stderr": True,
                            "closed": False,
                            "close_calls": 0,
                            "stderr_close_calls": 0,
                            "dup2_calls": 0,
                        },
                    )

    def test_station_closed_payload_pipe_exits_one_without_station_writes(self):
        for mode in ("print", "print-large"):
            for channel in ("pipe", "merged-pipe"):
                with self.subTest(mode=mode, channel=channel):
                    home, code, output, error = self.run_process(
                        "station", channel, mode
                    )
                    self.assertEqual(code, 1, error)
                    self.assertEqual((home / "returned").read_text(), "1")
                    if channel == "pipe":
                        self.assertIn(b"could not write --print output", error)
                        self.assertNotIn(b"Exception ignored", error)
                        self.assertNotIn(b"Traceback", error)
                    self.assertFalse((home / "station-output").exists())


if __name__ == "__main__":
    unittest.main()

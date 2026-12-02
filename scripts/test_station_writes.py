"""Single-file atomicity, permissions and diagnostics for independent station writers."""

import contextlib
import copy
import errno
import io
import json
import os
import stat
import subprocess
import sys
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import publish_station as station
import test_publish_station as integration


class StationWriteTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.StationPreparationTests()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def render(self, documents=None, *, output=None, error=None, print_payload=False):
        t = self.t
        with (
            patch.object(
                station, "resolve_database", return_value=t.root / "unused.db"
            ),
            patch.object(
                station, "build_documents", return_value=documents or t.documents
            ),
            contextlib.redirect_stdout(output if output is not None else io.StringIO()),
            contextlib.redirect_stderr(error if error is not None else io.StringIO()),
        ):
            return station.run(
                db_path=t.root / "unused.db",
                out_dir=t.destination,
                print_payload=print_payload,
            )

    def test_diagnostic_failures_do_not_interrupt_replacements_or_close_host_streams(
        self,
    ):
        t = self.t
        for failure in ("write", "flush", "closed"):
            with self.subTest(failure=failure):

                class Output(io.StringIO):
                    def write(self, text):
                        if failure == "write":
                            raise OSError("full log disk")
                        return super().write(text)

                    def flush(self):
                        if failure == "flush":
                            raise BrokenPipeError("closed log pipe")
                        return super().flush()

                    def fileno(self):
                        raise AssertionError(
                            "library call cannot repair host descriptors"
                        )

                output = Output()
                if failure == "closed":
                    output.close()
                with patch.object(station.os, "dup2") as dup2:
                    self.assertEqual(self.render(output=output), 0)
                dup2.assert_not_called()
                self.assertEqual(output.closed, failure == "closed")
                self.assertEqual(
                    {path.name: path.read_bytes() for path in t.destination.iterdir()},
                    {name: station.serialise(doc) for name, doc in t.documents.items()},
                )

    def test_print_uses_strict_json_before_emitting_any_bytes(self):
        t = self.t
        for number in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(number=str(number)):
                document = copy.deepcopy(t.documents)
                document["current.json"]["data"]["outTemp"] = number
                output = io.StringIO()
                with self.assertRaises(ValueError):
                    self.render(document, output=output, print_payload=True)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(
                    {p.name: p.read_bytes() for p in t.destination.iterdir()},
                    t.original,
                )
        output = io.StringIO()
        self.assertEqual(self.render(output=output, print_payload=True), 0)
        self.assertEqual(
            output.getvalue(), json.dumps(t.documents, indent=2, allow_nan=False)
        )

        class Broken(io.StringIO):
            def write(self, value):
                raise OSError("payload output failed")

        with self.assertRaisesRegex(OSError, "payload output failed"):
            self.render(output=Broken(), print_payload=True)

    def test_imported_payload_failures_propagate_without_taking_stream_ownership(self):
        t = self.t
        for size in (0, 200000):
            for operation in ("write", "flush", "closed"):
                for error_number in (errno.EPIPE, errno.ENOSPC, errno.EIO):
                    for entry in ("run", "main"):
                        with self.subTest(
                            size=size,
                            operation=operation,
                            errno=error_number,
                            entry=entry,
                        ):
                            original = OSError(error_number, "injected payload failure")

                            class Output(io.StringIO):
                                def write(self, text):
                                    if operation == "write":
                                        raise original
                                    return super().write(text)

                                def flush(self):
                                    if operation == "flush":
                                        raise original
                                    return super().flush()

                                def fileno(self):
                                    raise AssertionError(
                                        "imported API cannot inspect descriptors"
                                    )

                            documents = copy.deepcopy(t.documents)
                            documents["current.json"]["padding"] = "x" * size
                            output = Output()
                            if operation == "closed":
                                output.close()
                            with (
                                patch.object(
                                    station,
                                    "resolve_database",
                                    return_value=t.root / "unused.db",
                                ),
                                patch.object(
                                    station, "build_documents", return_value=documents
                                ),
                                patch.object(station.os, "dup2") as dup2,
                                patch.object(
                                    output, "close", wraps=output.close
                                ) as close,
                                contextlib.redirect_stdout(output),
                                contextlib.redirect_stderr(io.StringIO()),
                                self.assertRaises(
                                    ValueError if operation == "closed" else OSError
                                ) as caught,
                            ):
                                if entry == "main":
                                    station.main(["--print"])
                                else:
                                    station.run(print_payload=True)
                            if operation != "closed":
                                self.assertIs(caught.exception, original)
                            close.assert_not_called()
                            dup2.assert_not_called()
                            self.assertEqual(output.closed, operation == "closed")
                            self.assertEqual(
                                {
                                    p.name: p.read_bytes()
                                    for p in t.destination.iterdir()
                                },
                                t.original,
                            )

    def test_standalone_payload_failures_exit_one_and_repair_only_failed_streams(self):
        t = self.t
        for operation in ("write", "flush", "closed"):
            for error_number in (errno.EPIPE, errno.ENOSPC, errno.EIO):
                for broken_diagnostic in (False, True):
                    with self.subTest(
                        operation=operation,
                        errno=error_number,
                        broken_diagnostic=broken_diagnostic,
                    ):

                        class Output(io.StringIO):
                            def write(self, text):
                                if operation == "write":
                                    raise OSError(
                                        error_number, "injected write failure"
                                    )
                                return super().write(text)

                            def flush(self):
                                if operation == "flush":
                                    raise OSError(
                                        error_number, "injected flush failure"
                                    )
                                return super().flush()

                        output = Output()
                        if operation == "closed":
                            output.close()
                        error = Output() if broken_diagnostic else io.StringIO()
                        if broken_diagnostic and operation == "closed":
                            error.close()
                        with (
                            patch.object(
                                station,
                                "resolve_database",
                                return_value=t.root / "unused.db",
                            ),
                            patch.object(
                                station, "build_documents", return_value=t.documents
                            ),
                            patch.object(station.sys, "stdout", output),
                            patch.object(station.sys, "stderr", error),
                        ):
                            self.assertEqual(station._standalone_main(["--print"]), 1)
                            self.assertIsNot(station.sys.stdout, output)
                            if not broken_diagnostic:
                                self.assertIs(station.sys.stderr, error)
                                self.assertIn(
                                    "could not write --print output", error.getvalue()
                                )
                        self.assertEqual(
                            {p.name: p.read_bytes() for p in t.destination.iterdir()},
                            t.original,
                        )

    def test_standalone_does_not_classify_serialization_or_file_failures_as_payload_errors(
        self,
    ):
        for print_payload in (False, True):
            original = (
                ValueError("original serialization failure")
                if print_payload
                else OSError("original file failure")
            )
            with (
                self.subTest(print_payload=print_payload),
                patch.object(
                    station, "resolve_database", return_value=self.t.root / "unused.db"
                ),
                patch.object(station, "build_documents", return_value=self.t.documents),
                patch.object(station.json, "dumps", side_effect=original)
                if print_payload
                else patch.object(station, "_write_document", side_effect=original),
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as error,
                self.assertRaises(type(original)) as caught,
            ):
                station._standalone_main(
                    ["--print"]
                    if print_payload
                    else ["--out-dir", str(self.t.destination)]
                )
            self.assertIs(caught.exception, original)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(error.getvalue(), "")

    def test_log_routing_restores_current_streams_after_success_and_failure(self):
        for print_payload in (False, True):
            for failed in (False, True):
                with self.subTest(print_payload=print_payload, failed=failed):
                    out, error = io.StringIO(), io.StringIO()
                    if failed:
                        with (
                            patch.object(
                                station,
                                "serialise",
                                side_effect=ValueError("original error"),
                            )
                            if not print_payload
                            else patch.object(
                                station.json,
                                "dumps",
                                side_effect=ValueError("original error"),
                            )
                        ):
                            with self.assertRaisesRegex(ValueError, "original error"):
                                self.render(
                                    output=out, error=error, print_payload=print_payload
                                )
                    else:
                        self.assertEqual(
                            self.render(
                                output=out, error=error, print_payload=print_payload
                            ),
                            0,
                        )
                    out.close()
                    error.close()
                    with (
                        contextlib.redirect_stdout(io.StringIO()) as current,
                        contextlib.redirect_stderr(io.StringIO()) as current_error,
                    ):
                        station._log("after station operation")
                        station._diagnostic("after station diagnostic")
                    self.assertEqual(current.getvalue(), "after station operation\n")
                    self.assertEqual(
                        current_error.getvalue(), "after station diagnostic\n"
                    )

    def test_write_close_and_replace_failures_preserve_old_file_and_owned_cleanup(self):
        t = self.t
        target = t.destination / "current.json"
        foreign = t.destination / ".current.json.foreign.partial"
        foreign.write_bytes(b"another writer")
        opening = Path.open
        replacing = Path.replace
        for failure in ("write", "close", "write-and-close", "replace"):
            with self.subTest(failure=failure):
                original = OSError("original " + failure)
                handles = []

                class Writer:
                    def __init__(self, handle):
                        self.handle = handle
                        handles.append(handle)

                    def fileno(self):
                        return self.handle.fileno()

                    def write(self, value):
                        if failure in {"write", "write-and-close"}:
                            self.handle.write(value[:3])
                            self.handle.flush()
                            raise original
                        return self.handle.write(value)

                    def close(self):
                        self.handle.close()
                        if failure == "close":
                            raise original
                        if failure == "write-and-close":
                            raise OSError("secondary close failure")

                def opened(path, mode="r", *args, **kwargs):
                    handle = opening(path, mode, *args, **kwargs)
                    return Writer(handle) if mode == "xb" else handle

                def replaced(path, destination):
                    self.assertTrue(all(handle.closed for handle in handles))
                    if failure == "replace":
                        raise original
                    return replacing(path, destination)

                with (
                    patch.object(Path, "open", opened),
                    patch.object(Path, "replace", replaced),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    with self.assertRaises(OSError) as caught:
                        station._write_document(target, b'{"new":true}')
                self.assertIs(caught.exception, original)
                self.assertTrue(all(handle.closed for handle in handles))
                self.assertEqual(target.read_bytes(), t.original["current.json"])
                self.assertEqual(list(t.destination.glob("*.partial")), [foreign])

    def test_cleanup_failure_does_not_mask_original_replace_error(self):
        t = self.t
        original = OSError("original replace failure")
        with (
            patch.object(Path, "replace", side_effect=original),
            patch.object(
                Path, "unlink", side_effect=PermissionError("cleanup blocked")
            ),
            contextlib.redirect_stderr(io.StringIO()) as error,
        ):
            with self.assertRaises(OSError) as caught:
                station._write_document(t.destination / "current.json", b"{}")
        self.assertIs(caught.exception, original)
        self.assertIn("could not remove station temporary", error.getvalue())
        self.assertEqual(
            (t.destination / "current.json").read_bytes(), t.original["current.json"]
        )

    def test_collision_and_legacy_partials_are_never_removed(self):
        t = self.t
        foreign = t.destination / ".current.json.collision.partial"
        legacy = t.destination / ".current.json.partial"
        for path in (foreign, legacy):
            path.write_bytes(b"foreign")
        with patch.object(
            station,
            "uuid4",
            side_effect=[
                types.SimpleNamespace(hex="collision"),
                types.SimpleNamespace(hex="owned"),
            ],
        ):
            station._write_document(t.destination / "current.json", b'{"new":true}')
        for path in (foreign, legacy):
            self.assertEqual(path.read_bytes(), b"foreign")
        with patch.object(
            station, "uuid4", return_value=types.SimpleNamespace(hex="collision")
        ) as uuid:
            with self.assertRaises(FileExistsError):
                station._write_document(t.destination / "current.json", b"{}")
        self.assertEqual(uuid.call_count, 10)
        self.assertEqual((t.destination / "current.json").read_bytes(), b'{"new":true}')
        self.assertEqual(set(t.destination.glob("*.partial")), {foreign, legacy})

    def test_existing_modes_and_umask_respecting_first_creation(self):
        t = self.t
        target = t.destination / "current.json"
        for mode in (0o600, 0o644):
            with self.subTest(existing=mode):
                target.chmod(mode)
                station._write_document(target, b"{}")
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), mode)
        script = "import os,sys;from pathlib import Path;import publish_station as s;os.umask(int(sys.argv[1],8));s._write_document(Path(sys.argv[2]),b'{}')"
        for mask, expected in (("022", 0o644), ("077", 0o600)):
            path = t.destination / f"new-{mask}.json"
            process = subprocess.run(
                [sys.executable, "-c", script, mask, str(path)],
                env={
                    "HOME": str(t.root),
                    "PATH": os.defpath,
                    "PYTHONPATH": str(Path(station.__file__).parent),
                },
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected)

    def test_deterministic_overlap_keeps_published_inode_complete(self):
        t = self.t
        opening = Path.open
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                a = copy.deepcopy(t.documents)
                a["current.json"]["padding"] = "A" * 1000
                b = copy.deepcopy(t.documents)
                b["current.json"]["data"]["outTemp"] = 50
                state = {"entered": False}
                created = []

                class Writer:
                    def __init__(self, path, handle):
                        self.path = path
                        self.handle = handle

                    def fileno(self):
                        return self.handle.fileno()

                    def close(self):
                        return self.handle.close()

                    def write(self, value):
                        self.handle.write(value[: len(value) // 2])
                        self.handle.flush()
                        state["entered"] = True
                        state["inner_exit"] = self_test.render(b)
                        state["outer_still_owned"] = self.path.exists()
                        self.handle.write(value[len(value) // 2 :])
                        self.handle.flush()
                        state["published_during_outer_write"] = (
                            t.destination / "current.json"
                        ).read_bytes()
                        return len(value)

                self_test = self

                def opened(path, mode="r", *args, **kwargs):
                    handle = opening(path, mode, *args, **kwargs)
                    if mode == "xb":
                        created.append(path)
                        if ".current.json." in path.name and not state["entered"]:
                            return Writer(path, handle)
                    return handle

                with patch.object(Path, "open", opened):
                    self.assertEqual(self.render(a), 0)
                self.assertEqual(state["inner_exit"], 0)
                self.assertTrue(state["outer_still_owned"])
                self.assertEqual(
                    state["published_during_outer_write"],
                    station.serialise(b["current.json"]),
                )
                self.assertEqual(len(set(created)), 6)
                self.assertEqual(
                    (t.destination / "current.json").read_bytes(),
                    station.serialise(a["current.json"]),
                )
                self.assertEqual(list(t.destination.glob("*.partial")), [])

    def test_bounded_concurrent_process_stress_keeps_individual_files_complete(self):
        t = self.t
        a = copy.deepcopy(t.documents)
        a["current.json"]["padding"] = "A" * 10000
        b = copy.deepcopy(t.documents)
        b["current.json"]["padding"] = "B" * 20000
        script = "import json,sys;from pathlib import Path;import publish_station as s;docs=json.loads(Path(sys.argv[1]).read_text());s.resolve_database=lambda *_:Path('unused.db');s.build_documents=lambda **_:docs\nfor _ in range(5):s.run(out_dir=sys.argv[2])"
        accepted = {
            name: {
                t.original[name],
                station.serialise(a[name]),
                station.serialise(b[name]),
            }
            for name in t.documents
        }
        sources = []
        for index, documents in enumerate((a, b)):
            source = t.root / f"writer-{index}.json"
            source.write_text(json.dumps(documents))
            sources.append(source)
        for repeat in range(3):
            processes = [
                subprocess.Popen(
                    [sys.executable, "-c", script, str(source), str(t.destination)],
                    env={
                        "HOME": str(t.root),
                        "PATH": os.defpath,
                        "PYTHONPATH": str(Path(station.__file__).parent),
                    },
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                for source in sources
            ]
            try:
                deadline = time.monotonic() + 30
                while any(process.poll() is None for process in processes):
                    self.assertLess(time.monotonic(), deadline, "writers timed out")
                    for name in accepted:
                        self.assertIn(
                            (t.destination / name).read_bytes(), accepted[name]
                        )
                    time.sleep(0.001)
                for process in processes:
                    _, error = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, error)
                for name in accepted:
                    self.assertIn((t.destination / name).read_bytes(), accepted[name])
                self.assertEqual(list(t.destination.glob("*.partial")), [])
            finally:
                for process in processes:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()

"""Diagnostic failures never replace publication outcomes or mutate host streams."""

import contextlib
import io
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration
import town_card

NOW = integration.NOW


class PublicationDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_diagnostic_failures_preserve_every_handled_outcome(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        original = t.source.read_bytes()
        for mode in ("write", "flush", "closed"):
            for outcome, code in (
                ("pushed", 0),
                ("unchanged", 0),
                ("refused", 2),
                ("failed", 3),
                ("dry-run", 0),
                ("built-only", 0),
            ):
                with self.subTest(mode=mode, outcome=outcome):
                    history = t.state.read_bytes(), t.stamp.read_bytes()
                    pushes = t.push.call_count

                    class Diagnostic(io.StringIO):
                        def write(self, value):
                            if mode == "write":
                                raise BrokenPipeError("diagnostic consumer closed")
                            return super().write(value)

                        def flush(self):
                            if mode == "flush":
                                raise OSError("diagnostic flush failed")
                            return super().flush()

                    diagnostic = Diagnostic()
                    if mode == "closed":
                        diagnostic.close()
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
                            contextlib.redirect_stdout(io.StringIO()) as output,
                            contextlib.redirect_stderr(diagnostic),
                            patch.object(
                                publisher,
                                "push",
                                side_effect=publisher.GitError("injected failure"),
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
                        self.assertEqual(
                            (result.exit_code, result.outcome), (code, outcome)
                        )
                        self.assertTrue(result.output_failed)
                        self.assertEqual(
                            json.loads(output.getvalue())["issued_at"],
                            t.document["issued_at"],
                        )
                        if outcome == "pushed":
                            self.assertEqual(t.push.call_count, pushes + 1)
                            self.assertEqual(
                                result.receipt.forecast_bytes,
                                t.trees[-1]["forecast.json"],
                            )
                        else:
                            self.assertIsNone(result.receipt)
                            self.assertEqual(t.push.call_count, pushes)
                            self.assertEqual(
                                (t.state.read_bytes(), t.stamp.read_bytes()), history
                            )
                    finally:
                        t.source.write_bytes(original)
                        t.document = json.loads(original)

    def test_failed_fallback_warning_returns_receipt_and_records_both_streams(self):
        t = self.t
        payload_failed = False

        class Output(io.StringIO):
            def write(self, value):
                nonlocal payload_failed
                payload_failed = True
                raise BrokenPipeError("payload pipe closed")

        class Diagnostic(io.StringIO):
            def write(self, value):
                if payload_failed:
                    raise BrokenPipeError("warning pipe closed")
                return super().write(value)

        status = publisher._OutputStatus()
        with (
            contextlib.redirect_stdout(Output()) as output,
            contextlib.redirect_stderr(Diagnostic()) as diagnostic,
        ):
            result, failed = publisher._run_with_output(
                source=t.source,
                include_dir=t.staged,
                now=NOW,
                print_payload=True,
                _status=status,
            )
        self.assertEqual((result.exit_code, result.outcome), (0, "pushed"))
        self.assertTrue(result.output_failed)
        self.assertTrue(failed)
        self.assertIsNotNone(status.error_for(output))
        self.assertIsNotNone(status.error_for(diagnostic))
        self.assertIn("published ", diagnostic.getvalue())
        self.assertEqual(result.receipt.forecast_bytes, t.trees[-1]["forecast.json"])
        self.assertTrue(t.state.exists())
        self.assertTrue(t.stamp.exists())

    def test_shared_stream_is_not_retried_and_failure_does_not_leak(self):
        t = self.t

        class Shared(io.StringIO):
            attempts = 0

            def write(self, value):
                self.attempts += 1
                raise BrokenPipeError("shared output closed")

        stream = Shared()
        with contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
        self.assertEqual(result.outcome, "pushed")
        self.assertTrue(result.output_failed)
        self.assertEqual(stream.attempts, 1)
        self.assertFalse(stream.closed)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            healthy = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
        self.assertEqual(healthy.outcome, "unchanged")
        self.assertFalse(healthy.output_failed)
        self.assertIsNone(publisher._output_status.get())
        self.assertFalse(
            publisher.PublicationResult(0, "pushed", result.receipt).output_failed
        )

    def test_post_push_log_failure_without_print_keeps_success(self):
        t = self.t

        class Log(io.StringIO):
            def write(self, value):
                if value.startswith("published "):
                    raise BrokenPipeError("success-log pipe closed")
                return super().write(value)

        with (
            contextlib.redirect_stdout(Log()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW
            )
        self.assertEqual((result.exit_code, result.outcome), (0, "pushed"))
        self.assertTrue(result.output_failed)
        self.assertEqual(result.receipt.forecast_bytes, t.trees[-1]["forecast.json"])
        self.assertEqual(t.stamp.read_text().strip(), result.receipt.issued_at)

    def test_closed_payload_stream_is_reported_without_replacing_it(self):
        t = self.t
        output = io.StringIO()
        output.close()
        with (
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(io.StringIO()) as error,
        ):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
            self.assertIs(publisher.sys.stdout, output)
        self.assertEqual(result.outcome, "pushed")
        self.assertTrue(result.output_failed)
        self.assertIn("could not write --print output", error.getvalue())
        self.assertTrue(output.closed)

    def test_unsupported_write_oserror_on_an_open_stream_is_reported(self):
        t = self.t
        path = t.root / "caller-read-only-output"
        path.write_text("HOST")
        with (
            path.open("r") as stream,
            contextlib.redirect_stdout(stream),
            contextlib.redirect_stderr(io.StringIO()) as error,
        ):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
            self.assertFalse(stream.closed)
            self.assertEqual(stream.read(), "HOST")
        self.assertEqual(result.outcome, "pushed")
        self.assertTrue(result.output_failed)
        self.assertIn("could not write --print output", error.getvalue())

    def test_closed_stderr_cannot_replace_preflight_refusal(self):
        t = self.t
        t.document["schema_version"] = 999
        t.save_source()
        error = io.StringIO()
        error.close()
        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(error),
            patch.object(publisher, "publication_lock") as lock,
            patch.object(publisher, "build_commit") as build,
        ):
            result = publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
        self.assertEqual((result.exit_code, result.outcome), (2, "refused"))
        self.assertTrue(result.output_failed)
        self.assertIsNone(result.receipt)
        self.assertEqual(output.getvalue(), "")
        lock.assert_not_called()
        build.assert_not_called()
        t.push.assert_not_called()
        self.assertFalse(t.state.exists())
        self.assertFalse(t.stamp.exists())

    def test_broken_card_diagnostics_do_not_abort_core_publication(self):
        t = self.t
        for failure in (
            town_card.CardInputError("invalid optional card"),
            RuntimeError("optional helper bug"),
        ):
            with self.subTest(failure=type(failure).__name__):
                error = io.StringIO()
                error.close()
                with (
                    contextlib.redirect_stdout(io.StringIO()) as output,
                    contextlib.redirect_stderr(error),
                    patch.object(town_card, "build_town_card", side_effect=failure),
                ):
                    result = publisher.run_with_receipt(
                        source=t.source,
                        include_dir=t.staged,
                        now=NOW,
                        print_payload=True,
                        force=True,
                    )
                self.assertEqual(result.outcome, "pushed")
                self.assertTrue(result.output_failed)
                self.assertEqual(
                    output.getvalue().encode(), result.receipt.forecast_bytes
                )
                self.assertNotIn("town-card.json", t.trees[-1])
                self.assertTrue(
                    {"current.json", "daily.json", "hourly.json"}.issubset(t.trees[-1])
                )

    def test_open_stream_valueerror_and_unexpected_core_errors_still_propagate(self):
        t = self.t

        class Buggy(io.StringIO):
            def write(self, value):
                raise ValueError("unexpected open-stream bug")

        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(Buggy()),
            self.assertRaisesRegex(ValueError, "open-stream bug"),
        ):
            publisher.run_with_receipt(
                source=t.source, include_dir=t.staged, now=NOW, print_payload=True
            )
        self.assertEqual(output.getvalue(), "")
        for error in (ValueError("unexpected core bug"), KeyboardInterrupt()):
            closed = io.StringIO()
            closed.close()
            with (
                self.subTest(error=type(error).__name__),
                contextlib.redirect_stderr(closed),
                contextlib.redirect_stdout(io.StringIO()) as output,
                patch.object(
                    publisher, "prepare_publishable_forecast", side_effect=error
                ),
                self.assertRaises(type(error)) as caught,
            ):
                publisher.run_with_receipt(
                    source=t.source, include_dir=t.staged, now=NOW, print_payload=True
                )
            self.assertIs(caught.exception, error)
            self.assertEqual(output.getvalue(), "")
        t.push.assert_not_called()
        self.assertIsNone(publisher._output_status.get())

    def test_imported_main_never_repairs_or_closes_host_streams(self):
        t = self.t
        for kind in ("memory", "file"):
            with self.subTest(kind=kind), contextlib.ExitStack() as stack:
                host = (
                    io.StringIO()
                    if kind == "memory"
                    else stack.enter_context((t.root / "host-output").open("w+"))
                )

                class Output:
                    broken = True

                    def write(self, value):
                        if self.broken:
                            raise BrokenPipeError("caller-owned output failed")
                        return host.write(value)

                    def flush(self):
                        return host.flush()

                    def fileno(self):
                        raise AssertionError("main must not request a host descriptor")

                sink = Output()
                with (
                    contextlib.redirect_stdout(sink),
                    contextlib.redirect_stderr(io.StringIO()),
                    patch.object(publisher.os, "dup2") as dup2,
                ):
                    code = publisher.main(
                        [
                            "--source",
                            str(t.source),
                            "--include-dir",
                            str(t.staged),
                            "--dry-run",
                            "--print",
                        ]
                    )
                    self.assertIs(publisher.sys.stdout, sink)
                self.assertEqual(code, 0)
                dup2.assert_not_called()
                self.assertFalse(host.closed)
                sink.broken = False
                sink.write("HOST")
                sink.flush()
                host.seek(0)
                self.assertEqual(host.read(), "HOST")

    def test_empty_include_dir_is_refused_before_lock_in_every_mode(self):
        t = self.t
        self.assertEqual(t.invoke()[0], 0)
        history = t.state.read_bytes(), t.stamp.read_bytes()
        for flags in ({}, {"dry_run": True}, {"no_push": True}):
            with (
                self.subTest(flags=flags),
                patch.object(publisher, "publication_lock") as lock,
                patch.object(publisher, "build_commit") as build,
                contextlib.redirect_stderr(io.StringIO()) as error,
            ):
                result, failed = publisher._run_with_output(
                    source=t.source, include_dir="", now=NOW, **flags
                )
                self.assertEqual((result.exit_code, result.outcome), (2, "refused"))
                self.assertFalse(failed)
                self.assertIn("--include-dir must not be empty", error.getvalue())
                lock.assert_not_called()
                build.assert_not_called()
                self.assertEqual((t.state.read_bytes(), t.stamp.read_bytes()), history)
                self.assertEqual(t.push.call_count, 1)
        with patch.object(publisher, "publication_lock") as lock:
            with contextlib.redirect_stderr(io.StringIO()) as error:
                code = publisher.main(
                    ["--source", str(t.source), "--include-dir", "", "--force"]
                )
            self.assertEqual(code, 2)
            self.assertIn("must not be empty", error.getvalue())
            lock.assert_not_called()
        self.assertEqual(t.invoke(station=False, force=True)[0], 0)
        self.assertTrue(
            {"current.json", "daily.json", "hourly.json"}.isdisjoint(t.trees[-1])
        )


if __name__ == "__main__":
    unittest.main()

"""Log destinations are operation-local and absent channels are intentionally disabled."""

import contextlib
import io
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration

NOW = integration.NOW


class PublisherLogRoutingTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_selection_override_captures_only_routine_logs(self):
        t = self.t
        held = t.root / "held.json"
        original = t.source.read_bytes()
        held.write_bytes(original)
        t.source.write_text('{"broken"')
        with (
            patch.object(publisher, "_log_stream", io.StringIO()) as routine,
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            selected = publisher.choose_source(t.source, held, now=NOW)
        self.assertEqual(selected, held)
        self.assertEqual(held.read_bytes(), original)
        self.assertIn("holding last ready document", routine.getvalue())
        self.assertNotIn("rejected incoming document", routine.getvalue())
        self.assertIn("rejected incoming document", diagnostics.getvalue())
        self.assertIn(str(t.source), diagnostics.getvalue())
        self.assertIn("not valid JSON", diagnostics.getvalue())
        self.assertNotIn("holding last ready document", diagnostics.getvalue())
        self.assertEqual(output.getvalue(), "")
        t.push.assert_not_called()
        self.assertFalse(t.state.exists())
        self.assertFalse(t.stamp.exists())

    def test_absent_channels_do_not_set_output_failed(self):
        t = self.t
        for absent_out, absent_err in ((True, False), (False, True), (True, True)):
            for print_payload in (False, True):
                with self.subTest(
                    stdout=absent_out, stderr=absent_err, print_payload=print_payload
                ):
                    out, error = io.StringIO(), io.StringIO()
                    with (
                        patch.object(
                            publisher.sys, "stdout", None if absent_out else out
                        ),
                        patch.object(
                            publisher.sys, "stderr", None if absent_err else error
                        ),
                    ):
                        result = publisher.run_with_receipt(
                            source=t.source,
                            include_dir=t.staged,
                            now=NOW,
                            dry_run=True,
                            print_payload=print_payload,
                        )
                    self.assertEqual((result.exit_code, result.outcome), (0, "dry-run"))
                    self.assertFalse(result.output_failed)
                    if print_payload and not absent_out:
                        self.assertEqual(
                            json.loads(out.getvalue())["issued_at"],
                            t.document["issued_at"],
                        )
        t.push.assert_not_called()

    def test_selection_and_cache_logs_follow_current_stdout_after_run_or_exception(
        self,
    ):
        t = self.t
        original = t.source.read_bytes()
        held = t.root / "held.json"
        for print_payload in (False, True):
            for failure in (False, True):
                with self.subTest(print_payload=print_payload, failure=failure):
                    t.source.write_bytes(original)
                    held.unlink(missing_ok=True)
                    t.state.unlink(missing_ok=True)
                    out, error = io.StringIO(), io.StringIO()
                    with (
                        contextlib.redirect_stdout(out),
                        contextlib.redirect_stderr(error),
                    ):
                        if failure:
                            with (
                                patch.object(
                                    publisher,
                                    "prepare_publishable_forecast",
                                    side_effect=ValueError("core bug"),
                                ),
                                self.assertRaisesRegex(ValueError, "core bug"),
                            ):
                                publisher.run_with_receipt(
                                    source=t.source,
                                    now=NOW,
                                    dry_run=True,
                                    print_payload=print_payload,
                                )
                        else:
                            publisher.run_with_receipt(
                                source=t.source,
                                now=NOW,
                                dry_run=True,
                                print_payload=print_payload,
                            )
                    out.close()
                    error.close()
                    t.document = json.loads(original)
                    t.document["status"] = "degraded"
                    t.save_source()
                    with (
                        contextlib.redirect_stdout(io.StringIO()) as current,
                        contextlib.redirect_stderr(io.StringIO()) as current_error,
                    ):
                        self.assertEqual(
                            publisher.choose_source(t.source, held, now=NOW), t.source
                        )
                        t.source.write_bytes(original)
                        publisher.write_publication_state(
                            "a" * 64,
                            publisher.DEFAULT_REMOTE,
                            publisher.DEFAULT_BRANCH,
                            (NOW + timedelta(hours=1)).isoformat(),
                        )
                        publisher.remember_good(t.source, held, now=NOW)
                    self.assertIn("publishing the candidate", current.getvalue())
                    self.assertIn(
                        "ignoring future-dated publication state",
                        current_error.getvalue(),
                    )
                    self.assertNotIn("ignoring future-dated", current.getvalue())
                    self.assertEqual(held.read_bytes(), original)

    def test_nested_publication_restores_outer_log_channel(self):
        t = self.t
        original = publisher.prepare_town_card
        entered = False

        def nested(payload, current):
            nonlocal entered
            if not entered:
                entered = True
                with (
                    io.StringIO() as inner,
                    contextlib.redirect_stdout(inner),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    result = publisher.run_with_receipt(
                        source=t.source, now=NOW, dry_run=True
                    )
                    self.assertEqual(result.outcome, "dry-run")
                    self.assertIn("dry run:", inner.getvalue())
                publisher._log("after nested publication")
            return original(payload, current)

        with (
            contextlib.redirect_stdout(io.StringIO()) as output,
            contextlib.redirect_stderr(io.StringIO()) as error,
            patch.object(publisher, "prepare_town_card", nested),
        ):
            result = publisher.run_with_receipt(
                source=t.source,
                include_dir=t.staged,
                now=NOW,
                dry_run=True,
                print_payload=True,
            )
        self.assertFalse(result.output_failed)
        self.assertIn("after nested publication", error.getvalue())
        self.assertEqual(
            json.loads(output.getvalue())["issued_at"], t.document["issued_at"]
        )


if __name__ == "__main__":
    unittest.main()

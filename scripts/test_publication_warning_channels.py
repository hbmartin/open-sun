"""Warnings use stderr without replacing successful publication results."""

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import publish_forecast as publisher
import test_publish_town_card as integration

REAL_PUSH = publisher.push


class PublicationWarningChannelTests(unittest.TestCase):
    def setUp(self):
        self.t = integration.PublisherTownCardTest()
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)

    def test_retry_and_history_failures_preserve_receipt_and_use_stderr(self):
        t = self.t
        git = publisher._git
        replace = Path.replace
        for print_payload in (False, True):
            for failure in ("retry", "state", "stamp"):
                for broken_diagnostic in (False, True):
                    with self.subTest(
                        print_payload=print_payload,
                        failure=failure,
                        broken_diagnostic=broken_diagnostic,
                    ):
                        t.state.unlink(missing_ok=True)
                        t.stamp.unlink(missing_ok=True)
                        attempts = []

                        def git_with_mocked_push(args, env, **kwargs):
                            if args[0] != "push":
                                return git(args, env, **kwargs)
                            attempts.append(args)
                            if failure == "retry" and len(attempts) == 1:
                                raise publisher.GitError(
                                    "injected transient push failure"
                                )
                            t.capture_tree(
                                Path(env["GIT_DIR"]),
                                publisher.DEFAULT_REMOTE,
                                publisher.DEFAULT_BRANCH,
                            )
                            return ""

                        def replaced(path, target):
                            if (
                                target == (t.state if failure == "state" else t.stamp)
                                and failure != "retry"
                            ):
                                raise OSError("injected history replacement failure")
                            return replace(path, target)

                        class BrokenDiagnostic(io.StringIO):
                            def write(self, text):
                                raise BrokenPipeError("diagnostic pipe closed")

                        out = io.StringIO()
                        error = (
                            BrokenDiagnostic() if broken_diagnostic else io.StringIO()
                        )
                        with (
                            patch.object(publisher, "push", REAL_PUSH),
                            patch.object(publisher, "_git", git_with_mocked_push),
                            patch.object(publisher.time, "sleep"),
                            patch.object(Path, "replace", replaced),
                            contextlib.redirect_stdout(out),
                            contextlib.redirect_stderr(error),
                        ):
                            result = publisher.run_with_receipt(
                                source=t.source,
                                include_dir=t.staged,
                                now=integration.NOW,
                                print_payload=print_payload,
                            )
                        self.assertEqual(
                            (result.exit_code, result.outcome), (0, "pushed")
                        )
                        self.assertEqual(result.output_failed, broken_diagnostic)
                        self.assertIsNotNone(result.receipt)
                        self.assertEqual(
                            result.receipt.forecast_bytes, t.trees[-1]["forecast.json"]
                        )
                        self.assertEqual(len(attempts), 2 if failure == "retry" else 1)
                        self.assertEqual(t.state.exists(), failure != "state")
                        self.assertEqual(t.stamp.exists(), failure != "stamp")
                        warning = {
                            "retry": "push attempt 1 failed",
                            "state": "could not write publication state",
                            "stamp": "could not write stamp",
                        }[failure]
                        self.assertNotIn(warning, out.getvalue())
                        if not broken_diagnostic:
                            self.assertIn(warning, error.getvalue())
                            self.assertIn(
                                "published",
                                error.getvalue() if print_payload else out.getvalue(),
                            )
                        if print_payload:
                            self.assertEqual(
                                out.getvalue().encode(), result.receipt.forecast_bytes
                            )
                        else:
                            self.assertIn("published", out.getvalue())
                        if t.state.exists():
                            self.assertEqual(
                                json.loads(t.state.read_bytes())["issued_at"],
                                t.document["issued_at"],
                            )


if __name__ == "__main__":
    unittest.main()

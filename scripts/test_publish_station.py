"""Rainfall is accumulated counter movement, not an average rain rate."""

import contextlib
import copy
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import publish_station as station
from publish_station import add_rain_totals, build_current, rain_totals


class RainTotalsTests(unittest.TestCase):
    def totals(self, rows):
        return rain_totals(rows, "America/Los_Angeles")

    def test_sustained_rain_counts_each_increment_once(self):
        daily, hourly = self.totals(
            [
                ("2026-10-10 21:36:00", 0),
                ("2026-10-10 21:37:00", 0.01),
                ("2026-10-10 21:38:00", 0.01),
                ("2026-10-10 22:01:00", 0.03),
            ]
        )
        self.assertAlmostEqual(daily["2026-10-10"], 0.03)
        # The tip across a multi-hour logging gap has no known hour.
        self.assertIsNone(hourly[("2026-10-10", "14")])
        self.assertIsNone(hourly[("2026-10-10", "15")])

    def test_midnight_credits_only_new_rain_to_new_day(self):
        daily, hourly = self.totals(
            [
                ("2026-10-10 06:58:00", 0),
                ("2026-10-10 06:59:00", 0.10),
                ("2026-10-10 07:00:00", 0.12),
                ("2026-10-10 07:01:00", 0.12),
            ]
        )
        self.assertAlmostEqual(daily["2026-10-09"], 0.10)
        self.assertAlmostEqual(daily["2026-10-10"], 0.02)
        self.assertAlmostEqual(hourly[("2026-10-10", "00")], 0.02)

    def test_multiple_events_and_jitter_do_not_double_count(self):
        daily, _ = self.totals(
            [
                ("2026-10-10 21:00:00", 0),
                ("2026-10-10 21:01:00", 0.10),
                ("2026-10-10 21:02:00", 0.09),
                ("2026-10-10 21:03:00", 0.10),
                ("2026-10-10 21:04:00", 0.11),
                ("2026-10-10 21:05:00", 0),
                ("2026-10-10 21:06:00", 0.02),
            ]
        )
        self.assertAlmostEqual(daily["2026-10-10"], 0.13)

    def test_gap_spanning_midnight_remains_unknown(self):
        daily, hourly = self.totals(
            [
                ("2026-10-10 06:40:00", 0),
                ("2026-10-10 07:20:00", 0.10),
            ]
        )
        self.assertIsNone(daily["2026-10-09"])
        self.assertIsNone(daily["2026-10-10"])
        self.assertIsNone(hourly[("2026-10-10", "00")])

    def test_initial_counter_and_missing_sensor_do_not_become_zero(self):
        daily, hourly = self.totals(
            [
                ("2026-10-10 21:00:00", 0.10),
                ("2026-10-10 21:01:00", None),
                ("2026-10-10 21:02:00", 0.12),
            ]
        )
        self.assertIsNone(daily["2026-10-10"])
        self.assertIsNone(hourly[("2026-10-10", "14")])

    def test_published_documents_share_totals_and_observation_cutoff(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "station.db"
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE observations (ts TEXT, eventrain REAL)")
                conn.executemany(
                    "INSERT INTO observations VALUES (?, ?)",
                    [
                        ("2026-10-10 21:36:00", 0),
                        ("2026-10-10 21:37:00", 0.01),
                        ("2026-10-10 21:38:00", 0.02),
                    ],
                )
            documents = {
                "current.json": {
                    "data": {},
                    "metadata": {"observed_at": "2026-10-10 21:37:00"},
                },
                "daily.json": {"data": [{"date": "2026-10-10"}]},
                "hourly.json": {"data": {"2026-10-10": [None, {"hour": "14"}]}},
            }
            add_rain_totals(documents, str(path), "America/Los_Angeles")
            self.assertEqual(documents["current.json"]["data"]["rain_total_in"], 0.01)
            self.assertEqual(documents["daily.json"]["data"][0]["rain_total_in"], 0.01)
            self.assertEqual(
                documents["hourly.json"]["data"]["2026-10-10"][1]["rain_total_in"], 0.01
            )
            self.assertEqual(
                documents["current.json"]["metadata"]["observed_at"],
                "2026-10-10T21:37:00+00:00",
            )


class CurrentObservationTests(unittest.TestCase):
    def setUp(self):
        self.observation = {
            "ts": "2026-12-21 14:05:35.450876",
            **dict.fromkeys(station.REQUIRED_CURRENT_FIELDS, 1.0),
            **dict.fromkeys(station.NULLABLE_CURRENT_FIELDS, 2.0),
        }

    def test_reported_uv_is_published(self):
        self.observation["uv"] = 249.0
        self.assertEqual(build_current(self.observation)["data"]["uv"], 249.0)

    def test_receiver_without_raw_uv_publishes_null_and_keeps_the_index(self):
        # Firmware 4.6.2 dropped the uv input, so the logger stores NULL.
        self.observation.update(uv=None, uvi=3.0)
        data = build_current(self.observation)["data"]
        self.assertIsNone(data["uv"])
        self.assertEqual(data["uvi"], 3.0)

    def test_each_missing_required_field_still_refuses(self):
        self.assertIn("uvi", station.REQUIRED_CURRENT_FIELDS)
        for name in station.REQUIRED_CURRENT_FIELDS:
            with (
                self.subTest(field=name),
                self.assertRaisesRegex(station.RefusedError, f"has no {name},"),
            ):
                build_current({**self.observation, name: None})


class StationPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="station-preparation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / "staged"
        self.destination.mkdir()
        self.documents = {
            "current.json": {
                "data": {"outTemp": 61},
                "metadata": {"publisher_version": "1.1.5"},
            },
            "daily.json": {"data": [{"date": "2026-10-22"}]},
            "hourly.json": {"data": {"2026-10-22": [None]}},
        }
        self.original = {name: b'{"old":true}\n' for name in self.documents}
        for name, content in self.original.items():
            (self.destination / name).write_bytes(content)
        self.addCleanup(setattr, station, "_log_stream", station._log_stream)

    def run_station(self, documents):
        with (
            patch.object(
                station, "resolve_database", return_value=self.root / "unused.db"
            ),
            patch.object(station, "build_documents", return_value=documents),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return station.run(
                db_path=self.root / "unused.db", out_dir=self.destination
            )

    def test_each_serialization_failure_leaves_previous_files_untouched(self):
        for name in self.documents:
            with self.subTest(name=name):
                documents = copy.deepcopy(self.documents)
                documents[name]["bad"] = float("nan")
                with self.assertRaises(ValueError):
                    self.run_station(documents)
                self.assertEqual(
                    {
                        path.name: path.read_bytes()
                        for path in self.destination.iterdir()
                    },
                    self.original,
                )

    def test_success_serializes_all_documents_before_the_first_write(self):
        serialise = station.serialise
        open_file = Path.open
        prepared = []
        created = []

        def serialize(document):
            prepared.append(document)
            return serialise(document)

        def opening(path, mode="r", *args, **kwargs):
            if mode == "xb":
                self.assertEqual(prepared, list(self.documents.values()))
                created.append(path)
            return open_file(path, mode, *args, **kwargs)

        with (
            patch.object(station, "serialise", serialize),
            patch.object(Path, "open", opening),
        ):
            self.assertEqual(self.run_station(self.documents), 0)
        self.assertEqual(len(created), 3)
        self.assertEqual(
            {path.name: path.read_bytes() for path in self.destination.iterdir()},
            {name: serialise(document) for name, document in self.documents.items()},
        )

    def test_serialization_failure_does_not_create_destination(self):
        self.destination = self.root / "not-created"
        documents = copy.deepcopy(self.documents)
        documents["hourly.json"]["bad"] = float("inf")
        with self.assertRaises(ValueError):
            self.run_station(documents)
        self.assertFalse(self.destination.exists())


if __name__ == "__main__":
    unittest.main()

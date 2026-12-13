#!/usr/bin/env python3
"""Publish a grounded-weather-forecast document to the open-sun ``data`` branch.

Reads the schema-v5/v6 document written by ``grounded-weather-forecast predict``,
transforms it into the open-sun publish contract (imperial units, no minutely
block), and force-pushes it as a single unparented commit on an orphan branch.
``lib/forecast-schemas.ts`` is the consumer of that contract; the two must be
changed together.

Why the transform exists at all: the pipeline is metric/SI end to end, open-sun
is imperial end to end, and the raw document carries ~180 KB of per-row
provenance the dashboard has no use for. Renaming ``temp_c`` to ``temp_f`` (and
declaring every unit in a ``units`` block the consumer asserts against) makes a
silent unit regression impossible.

Why an orphan branch rather than ``main``: the publisher runs hourly. Committing
to ``main`` would mean ~24 Vercel builds and 24 CI runs a day for a data file.
The ``data`` branch is fetched over raw.githubusercontent at ISR time instead,
and open-sun's existing hourly revalidate cron picks it up.

Git is driven through an ephemeral bare repository built in a temp directory and
destroyed afterwards: no index, no working tree, no state that can wedge between
unattended runs, and the developer's own open-sun checkout is never touched.

Exit codes:
    0  published (possibly without a failed town card), or unchanged output
    1  unexpected core programming/runtime error (traceback retained)
    2  refused: the source document is missing, malformed, or violates the
       contract, or private station configuration is invalid (nothing is pushed)
    3  a Git operation or publication lock failed (pushes are retried)
"""

from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

PUBLISHER_VERSION = "2.4.10"
OBSERVATION_MAX_AGE_SECONDS = 1800
SUPPORTED_TOWN_CARD_API_VERSION = 4
CONTRACT_VERSION = 2
SOURCE_SCHEMA_VERSION = 6
SUPPORTED_SOURCE_SCHEMA_VERSIONS = frozenset({5, SOURCE_SCHEMA_VERSION})

DEFAULT_REMOTE = "git@github.com:hbmartin/open-sun.git"
DEFAULT_BRANCH = "data"
STATION_TIME_ZONE = "America/Los_Angeles"
PUBLIC_LOCATION = (34.251, -117.189)
LOCATION_DECIMAL = re.compile(
    r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z"
)
MAX_SAFE_INTEGER = 2**53 - 1
PUBLICATION_LOCK_TIMEOUT_S = 600


def _state_dir() -> Path:
    root = os.environ.get("GWF_RUNTIME_ROOT")
    if root is None:
        return Path.home() / "Library/Application Support/grounded-weather-forecast"
    path = Path(root)
    if not path.is_absolute():
        raise ValueError("GWF_RUNTIME_ROOT must be an absolute path")
    return path / "publish"


def _publication_scratch_dir() -> Path:
    if "GWF_RUNTIME_ROOT" in os.environ:
        return _state_dir().parent / "scratch"
    return Path.home() / "Library/Caches"


STAMP = _state_dir() / "last-published"

GIT = "/usr/bin/git"
SSH_KEY = Path.home() / ".ssh/id_ed25519"
KNOWN_HOSTS = Path.home() / ".ssh/known_hosts"

# The predict cron fires at :45 and raw.githubusercontent caches for ~5 minutes,
# so a document is at most ~10 minutes old when open-sun's :00 cron reads it.
ISSUE_INTERVAL_SECONDS = 3600

PUSH_RETRY_DELAYS_S = (0, 10, 30)
LOCAL_TIMEOUT_S = 30
PUSH_TIMEOUT_S = 90

# Bucket labels the consumer's zod enum knows about. An unrecognised bucket means
# the pipeline's horizon changed; refuse rather than publish a document the
# consumer would reject wholesale (a stale forecast beats a blank one).
KNOWN_LEAD_BUCKETS = frozenset(
    {"0-1h", "1-3h", "3-6h", "6-12h", "12-24h", "24-48h", "48-96h", "96-168h"}
)


# Routine logs normally go to stdout so launchd files them under
# grounded-predict.log rather than the error log. Under --print, stdout is the
# payload channel, so they move aside to keep the JSON pipeable.
_CURRENT_STDOUT = object()
# Private routine-log override outside active publication operations.
# Diagnostics always use current sys.stderr; capture that stream separately.
_log_stream = _CURRENT_STDOUT
_active_log_stream: ContextVar[Any] = ContextVar(
    "publication_log_stream", default=_CURRENT_STDOUT
)


@dataclass
class _OutputStatus:
    failures: list[tuple[Any, OSError | ValueError]] = field(default_factory=list)

    def error_for(self, stream: Any) -> OSError | ValueError | None:
        return next(
            (error for failed, error in self.failures if failed is stream), None
        )


_output_status: ContextVar[_OutputStatus | None] = ContextVar(
    "publication_output", default=None
)


def _write_output(stream: Any, text: str) -> OSError | ValueError | None:
    """Attempt stream I/O once; failed caller-owned streams remain untouched."""
    if stream is None:
        return None
    status = _output_status.get()
    if status is not None:
        previous = status.error_for(stream)
        if previous is not None:
            return previous
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError) as exc:
        if not isinstance(exc, OSError) and not getattr(stream, "closed", False):
            raise
        if status is not None:
            status.failures.append((stream, exc))
        return exc
    return None


def _diagnostic(message: str) -> None:
    _write_output(sys.stderr, message + "\n")


def _log(message: str) -> None:
    stream = _active_log_stream.get()
    if stream is _CURRENT_STDOUT:
        stream = sys.stdout if _log_stream is _CURRENT_STDOUT else _log_stream
    _write_output(stream, message + "\n")


def _utc_now() -> datetime:
    """Trusted eligibility clock, independent of preparation-time overrides."""
    return datetime.now(UTC)


HELD_GOOD = _state_dir() / "last-good-forecast.json"
HOLD_MAX_AGE_SECONDS = 6 * 3600

# predict stamps issued_at and the publisher reads it back minutes later on the
# same machine, so a small negative age means the clock stepped backwards (an
# NTP correction) rather than a genuinely future document. Tolerating that keeps
# a two-second step from silently disabling the hold; tolerating more would let
# a corrupted timestamp pin a stale forecast for HOLD_MAX_AGE_SECONDS past the
# point it went stale.
CLOCK_SKEW_TOLERANCE_SECONDS = 300


def _write_held_snapshot(content: bytes, held: Path) -> None:
    """Atomically retain the exact source bytes already validated by the caller."""
    held.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = stat.S_IMODE(held.stat().st_mode)
    except FileNotFoundError:
        mode = 0o600
    partial = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=held.parent, prefix=f".{held.name}.", suffix=".partial", delete=False
        ) as output:
            partial = Path(output.name)
            os.fchmod(output.fileno(), mode)
            output.write(content)
        partial.replace(held)
    finally:
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                _diagnostic(
                    f"could not remove temporary held snapshot {partial}: {exc}"
                )


def _validated_snapshot(
    source: Path, clock: datetime, expected_location: tuple[float, float]
) -> tuple[bytes, dict[str, Any]]:
    content, document = _read_document(source)
    prepare_publishable_forecast(document, clock, expected_location=expected_location)
    return content, document


def remember_good(
    source: Path,
    held: Path = HELD_GOOD,
    *,
    now: datetime | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
) -> None:
    """Keep a station-valid ready document, independently of push success."""
    expected_location = configured_station_location()
    content, document = _read_document(source)
    if document.get("status") != "ready":
        raise RefusedError("only a ready forecast may enter the hold cache")
    eligibility_clock = _utc_now()
    clock = now if now is not None else eligibility_clock
    prepare_publishable_forecast(document, clock, expected_location=expected_location)
    _check_selection_issue(
        document, remote, branch, eligibility_clock=eligibility_clock
    )
    _write_held_snapshot(content, held)


def _check_selection_issue(
    document: dict[str, Any], remote: str, branch: str, *, eligibility_clock: datetime
) -> None:
    """Keep known rollbacks and future input out of the shared hold cache."""
    issued = datetime.fromisoformat(
        _normalise_timestamp(document.get("issued_at"), "issued_at")
    )
    refuse_future_issue(issued, eligibility_clock)
    state = read_publication_state(remote, branch, eligibility_clock=eligibility_clock)
    refuse_rollback(issued, publication_floor(remote, branch, state))


def choose_source(
    candidate: Path,
    held: Path = HELD_GOOD,
    *,
    max_age_seconds: float = HOLD_MAX_AGE_SECONDS,
    now: datetime | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
) -> Path:
    """The document to publish: hold the last ready one through degraded windows.

    A ``degraded`` document is an honest fallback (raw provider means, no
    promoted methods, no calibration), and every code-identity change makes
    predict emit one until its restore cycle finishes — a planned, hour-scale
    window. Publishing it swaps the public forecast's character for that hour
    (the 2026-08-07 phantom-rain report was exactly this). Holding the last
    ready document is better until it is genuinely stale, at which point
    degraded-but-current beats ready-but-old. A held document dated further than
    CLOCK_SKEW_TOLERANCE_SECONDS into the future is refused too: its age is not
    trustworthy, so it cannot be judged stale. Expected incoming read or
    validation failures also consult the hold. Without an eligible, station-valid
    hold, return the candidate for normal publication/refusal. Unexpected core
    programming errors retain their traceback.
    """
    eligibility_clock = _utc_now()
    clock = now if now is not None else eligibility_clock
    try:
        expected_location = configured_station_location()
    except RefusedError as exc:
        _diagnostic(
            f"private configuration unavailable: {exc}; leaving the held snapshot unchanged"
        )
        # Preserve the selector's path-returning API. run() owns the exit-2
        # refusal, including when called through the installed hourly wrapper.
        return candidate
    status = "invalid"
    try:
        content, candidate_doc = _validated_snapshot(
            candidate, clock, expected_location
        )
        status = candidate_doc["status"]
        _check_selection_issue(
            candidate_doc, remote, branch, eligibility_clock=eligibility_clock
        )
    except RefusedError as exc:
        _diagnostic(
            f"rejected incoming document {candidate}: {exc}; checking the held snapshot"
        )
    else:
        if status == "ready":
            try:
                _write_held_snapshot(content, held)
            except OSError as exc:
                _diagnostic(f"could not remember the ready document: {exc}")
            return candidate
    try:
        held_doc = load_document(held)
        if held_doc.get("status") != "ready":
            raise RefusedError(
                f"held document is {held_doc.get('status')!r}, not ready"
            )
        issued = datetime.fromisoformat(
            _normalise_timestamp(held_doc.get("issued_at"), "held.issued_at")
        )
        age = (eligibility_clock - issued).total_seconds()
        if age < -CLOCK_SKEW_TOLERANCE_SECONDS:
            raise RefusedError(f"held document is dated {-age / 60:.0f}m in the future")
        if age > max_age_seconds:
            raise RefusedError(f"held document too old ({age / 3600:.1f}h)")
        floor = publication_floor(
            remote,
            branch,
            read_publication_state(remote, branch, eligibility_clock=eligibility_clock),
        )
        refuse_rollback(issued, floor)
        prepare_publishable_forecast(
            held_doc, clock, expected_location=expected_location
        )
    except RefusedError as exc:
        _log(
            f"status={status}; no usable held ready document: {exc} — publishing the candidate"
        )
        return candidate
    _log(
        f"status={status}; holding last ready document issued "
        f"{held_doc['issued_at']} ({age / 60:.0f}m old)"
    )
    return held


class RefusedError(Exception):
    """The source document violates the contract; do not publish."""


class GitError(Exception):
    """A git subprocess failed."""


def resolve_source(source: str | Path | None = None) -> Path:
    """Use the caller's input, active project, or a validated checkout sibling."""
    if source is not None:
        try:
            return Path(source).expanduser().resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            raise RefusedError(f"invalid --source path: {exc}") from exc
    active = Path.cwd().resolve()
    candidate = active / "forecast.json"
    if candidate.is_file():
        return candidate
    try:
        metadata = active / "pyproject.toml"
        if metadata.is_file():
            project = tomllib.loads(metadata.read_text(encoding="utf-8")).get("project", {})
            if project.get("name") == "grounded-weather-forecast":
                return candidate  # Missing output here must not select another project.
        sources: set[Path] = set()
        for checkout in {active, Path(__file__).resolve().parent.parent}:
            package = checkout / "package.json"
            if not package.is_file():
                continue
            if json.loads(package.read_text(encoding="utf-8")).get("name") != "open-sun":
                continue
            sibling = checkout.parent / "grounded-weather-forecast"
            metadata = sibling / "pyproject.toml"
            if not metadata.is_file():
                continue
            project = tomllib.loads(metadata.read_text(encoding="utf-8")).get("project", {})
            if project.get("name") == "grounded-weather-forecast":
                sources.add(sibling.resolve() / "forecast.json")
    except (OSError, ValueError, AttributeError) as exc:
        raise RefusedError(f"cannot discover forecast source: {exc}; use --source") from exc
    if len(sources) == 1:
        return sources.pop()
    reason = "multiple forecast projects found" if sources else "no forecast project found"
    raise RefusedError(f"{reason}; run from the forecast project or pass --source <forecast.json>")


# --------------------------------------------------------------------------
# Conversions
#
# The divisors are the constants from the pipeline's own units.py, so a
# published value is the exact inverse of what the pipeline ingested. 33.8639 is
# that module's rounding of 33.863886...; matching it beats textbook precision.
# --------------------------------------------------------------------------

_MPH_TO_MS = 0.44704
_INHG_TO_HPA = 33.8639
_INCH_TO_MM = 25.4


def _c_to_f(value: float) -> float:
    return value * 9.0 / 5.0 + 32.0


def _ms_to_mph(value: float) -> float:
    return value / _MPH_TO_MS


def _hpa_to_inhg(value: float) -> float:
    return value / _INHG_TO_HPA


def _mm_to_inch(value: float) -> float:
    return value / _INCH_TO_MM


def _identity(value: float) -> float:
    return value


type Conversion = tuple[str, Callable[[float], float], int]

HOURLY_VARIABLES: dict[str, Conversion] = {
    "temp_c": ("temp_f", _c_to_f, 2),
    "humidity_pct": ("humidity_pct", _identity, 2),
    "dew_point_c": ("dew_point_f", _c_to_f, 2),
    "wind_speed_ms": ("wind_speed_mph", _ms_to_mph, 2),
    "wind_gust_ms": ("wind_gust_mph", _ms_to_mph, 2),
    "pressure_sea_hpa": ("pressure_sea_inhg", _hpa_to_inhg, 3),
    "precip_mm": ("precip_in", _mm_to_inch, 4),
    "pop": ("pop", _identity, 4),
}

DAILY_VARIABLES: dict[str, Conversion] = {
    "temp_max_c": ("temp_max_f", _c_to_f, 2),
    "temp_min_c": ("temp_min_f", _c_to_f, 2),
    "pop": ("pop", _identity, 4),
    "precip_sum_mm": ("precip_sum_in", _mm_to_inch, 4),
}

# Declared in the payload so the consumer can assert each one with z.literal().
# pop stays a fraction: the pipeline models it in [0, 1], scaling by 100 would
# add float noise and a second place to get the scale wrong. open-sun multiplies
# at render time.
UNITS: dict[str, str] = {
    "temp_f": "F",
    "temp_max_f": "F",
    "temp_min_f": "F",
    "dew_point_f": "F",
    "humidity_pct": "percent",
    "wind_speed_mph": "mph",
    "wind_gust_mph": "mph",
    "pressure_sea_inhg": "inHg",
    "precip_in": "in",
    "precip_sum_in": "in",
    "pop": "fraction",
}


def _convert(
    value: Any, conversion: Conversion, *, field: str = "value"
) -> float | None:
    """Map null/non-finite inputs to None; refuse a finite input's overflow.

    File inputs reject non-finite numbers before transformation. Keep this
    defensive cleanup for in-memory callers too: bare NaN in the output would
    be invalid JSON that kills the whole forecast client-side.
    """
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        msg = f"{field}: expected a number, got {value!r}"
        raise RefusedError(msg)
    target, convert, digits = conversion
    try:
        number = float(value)
        if not math.isfinite(number):
            return None
        converted = convert(number)
        if not math.isfinite(converted):
            raise RefusedError(
                f"{field}: conversion to {target} produced a non-finite value"
            )
        # `+ 0.0` normalises the -0.0 that round() produces for small negatives.
        rounded = round(converted, digits) + 0.0
    except OverflowError as exc:
        raise RefusedError(f"{field}: conversion to {target} overflowed") from exc
    return rounded


def _lookup(variable: str, table: dict[str, Conversion], product: str) -> Conversion:
    if (conversion := table.get(variable)) is None:
        msg = (
            f"unknown {product} variable {variable!r}; the pipeline's variable set "
            f"changed and the publisher's conversion table has not caught up"
        )
        raise RefusedError(msg)
    return conversion


def _rename_map(source: Any, table: dict[str, Conversion], product: str) -> dict[str, str]:
    """Rename the keys of a per-variable metadata map (methods, release_ids,
    selection_reasons).

    The consumer schema types every value as a string, so anything else is
    refused here rather than poisoning the published document. Only None means
    an absent map; any other non-object is a broken row.
    """
    if source is None:
        return {}
    if not isinstance(source, dict):
        msg = f"expected an object, got {type(source).__name__}"
        raise RefusedError(msg)
    renamed: dict[str, str] = {}
    for variable, value in source.items():
        if not isinstance(value, str):
            msg = f"{product} metadata for {variable!r} is not a string: {value!r}"
            raise RefusedError(msg)
        renamed[_lookup(variable, table, product)[0]] = value
    return renamed


def _release_id_list(value: Any) -> list[str]:
    """The top-level promoted-release cohort; absent means an empty cohort."""
    return _string_list(value, "release_ids")


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        msg = f"{field} is not a list of strings"
        raise RefusedError(msg)
    return list(value)


def _number(
    value: Any,
    field: str,
    minimum: float,
    maximum: float = math.inf,
    *,
    integer: bool = False,
) -> int | float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise RefusedError(f"{field}: expected a number")
    try:
        finite = math.isfinite(float(value))
    except OverflowError:
        finite = False
    if not finite:
        raise RefusedError(f"{field}: expected a finite number")
    if value < minimum or value > maximum:
        raise RefusedError(f"{field}: must be between {minimum} and {maximum}")
    if integer and value != int(value):
        raise RefusedError(f"{field}: expected an integer")
    return value


def _coordinates(lat: Any, lon: Any, field: str = "") -> tuple[float, float]:
    prefix = f"{field}." if field else ""
    return (
        float(_number(lat, f"{prefix}latitude", -90, 90)),
        float(_number(lon, f"{prefix}longitude", -180, 180)),
    )


def _require_station_region(location: tuple[float, float], field: str) -> None:
    latitude, longitude = location
    if (
        abs(latitude - PUBLIC_LOCATION[0]) > 0.1
        or abs(longitude - PUBLIC_LOCATION[1]) > 0.1
    ):
        raise RefusedError(f"{field}: requires the Lake Arrowhead region")


def _source_location(document: dict[str, Any]) -> tuple[float, float]:
    if document.get("timezone") != STATION_TIME_ZONE:
        raise RefusedError(f"timezone: expected {STATION_TIME_ZONE!r}")
    return _coordinates(document.get("latitude"), document.get("longitude"))


def configured_station_location() -> tuple[float, float]:
    """Load private identity before the optional helper or any publication work."""
    keys = ("LOCATION_LATITUDE", "LOCATION_LONGITUDE")
    if any(key in os.environ for key in keys):
        values = []
        for key in keys:
            text = os.environ.get(key, "").strip()
            if not LOCATION_DECIMAL.fullmatch(text):
                raise RefusedError(
                    f"private station location.{key}: expected a decimal number"
                )
            values.append(float(text))
        lat, lon = values
    else:
        try:
            config = tomllib.loads(
                Path(__file__)
                .with_name("station-location.toml")
                .read_text(encoding="utf-8")
            )
        except FileNotFoundError:
            raise RefusedError(
                "private station location: configure both LOCATION variables or station-location.toml"
            ) from None
        except (OSError, UnicodeError, ValueError):
            raise RefusedError(
                "private station location: cannot read valid station-location.toml"
            ) from None
        station = config.get("station")
        if not isinstance(station, dict):
            raise RefusedError("private station location: expected a [station] table")
        for key in ("latitude", "longitude"):
            if key not in station:
                raise RefusedError(
                    f"private station location.{key}: missing required field"
                )
        lat, lon = station["latitude"], station["longitude"]
    location = _coordinates(lat, lon, "private station location")
    _require_station_region(location, "private station location")
    return location


def validate_station_location(
    document: dict[str, Any], expected_location: tuple[float, float]
) -> None:
    actual = _source_location(document)
    _require_station_region(actual, "forecast")
    if any(
        abs(value - target) > 0.001
        for value, target in zip(actual, expected_location, strict=True)
    ):
        raise RefusedError(
            "private station location: forecast.latitude/longitude/timezone must match the configured Lake Arrowhead station"
        )


# Point-value constraints in ForecastHourlyValuesSchema/ForecastDailyValuesSchema.
# Quantile grids intentionally have no corresponding physical range checks.
VALUE_RANGES = {
    "humidity_pct": (0, 100),
    "pop": (0, 1),
    "wind_speed_mph": (0, math.inf),
    "wind_gust_mph": (0, math.inf),
    "precip_in": (0, math.inf),
    "precip_sum_in": (0, math.inf),
}


def _convert_values(source: Any, table: dict[str, Conversion], product: str) -> dict[str, Any]:
    if not isinstance(source, dict):
        msg = f"{product} row has no values object"
        raise RefusedError(msg)
    converted: dict[str, Any] = {}
    for variable, value in source.items():
        conversion = _lookup(variable, table, product)
        converted[conversion[0]] = _convert(
            value, conversion, field=f"{product} values.{variable}"
        )
        target = conversion[0]
        if converted[target] is not None and target in VALUE_RANGES:
            _number(
                converted[target], f"{product} values.{target}", *VALUE_RANGES[target]
            )
    return converted


def _convert_quantiles(source: Any, table: dict[str, Conversion], product: str) -> dict[str, Any]:
    """Convert every level of every variable's quantile grid.

    Grids are inconsistent by design: six levels when a point-only method was
    dressed with residual quantiles, up to nineteen when the method emits a
    native distribution. Keys stay verbatim decimal probability strings; the
    consumer interpolates rather than indexing fixed levels.
    """
    if source is None:
        return {}
    if not isinstance(source, dict):
        msg = f"{product} row has a non-object quantiles map"
        raise RefusedError(msg)
    converted: dict[str, dict[str, float]] = {}
    for variable, grid in source.items():
        conversion = _lookup(variable, table, product)
        if not isinstance(grid, dict):
            msg = f"{product} quantiles for {variable!r} is not an object"
            raise RefusedError(msg)
        levels: dict[str, float] = {}
        for level, value in grid.items():
            if (
                converted_value := _convert(
                    value,
                    conversion,
                    field=f"{product} quantiles.{variable}[{level!r}]",
                )
            ) is not None:
                levels[level] = converted_value
        if levels:
            converted[conversion[0]] = levels
    return converted


def _normalise_timestamp(value: Any, field: str) -> str:
    """Re-emit an ISO timestamp with its supported precision and an explicit offset.

    The consumer requires an offset (an offset-less timestamp is the genuinely
    dangerous case: it would be read as local time). Preserve microseconds so
    observation health compares the same instants as the source document.
    """
    if not isinstance(value, str):
        msg = f"{field} is not a string"
        raise RefusedError(msg)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        msg = f"{field} is not an ISO timestamp: {value!r}"
        raise RefusedError(msg) from exc
    if parsed.tzinfo is None:
        msg = f"{field} has no UTC offset: {value!r}"
        raise RefusedError(msg)
    if parsed.utcoffset().total_seconds() % 60:
        raise RefusedError(f"{field}: UTC offset must use whole minutes")
    return parsed.isoformat()


def _normalise_optional_timestamp(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _normalise_timestamp(value, field)


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RefusedError(f"{field}: expected an object, got {type(value).__name__}")
    return value


def _product_rows(document: dict[str, Any], product: str) -> list[dict[str, Any]]:
    rows = document.get(product)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise RefusedError(f"{product}: expected an array, got {type(rows).__name__}")
    for index, row in enumerate(rows):
        _object(row, f"{product}[{index}]")
    return rows


def _truth_semantics(document: dict[str, Any]) -> dict[str, str]:
    """Hoist the per-row truth_semantics maps to a single per-variable block.

    Every row repeats the same answer for a given variable, so carrying it once
    at the top level costs nothing and tells the consumer whether a value is an
    hour-mean or an instantaneous reading. Conflicting answers would mean the
    invariant broke, which is worth refusing over.

    The window this implies: dataset/truth.py builds hourly truth by grouping
    minute observations with ``dt.truncate("1h")``, which floors to the start of
    the hour. So a "mean" value at valid_time T is the average over
    [T, T+1h), and an "inst" value is the reading at T itself.
    """
    semantics: dict[str, str] = {}
    for product, table in (("hourly", HOURLY_VARIABLES), ("daily", DAILY_VARIABLES)):
        for index, row in enumerate(_product_rows(document, product)):
            field = f"{product}[{index}].truth_semantics"
            source = row.get("truth_semantics")
            for variable, value in (
                {} if source is None else _object(source, field)
            ).items():
                if not isinstance(value, str):
                    raise RefusedError(f"{field}[{variable!r}]: expected a string")
                try:
                    name = _lookup(variable, table, product)[0]
                except RefusedError as exc:
                    raise RefusedError(f"{field}: {exc}") from exc
                if semantics.setdefault(name, value) != value:
                    msg = (
                        f"{field}: truth_semantics for {name!r} is not constant across rows "
                        f"({semantics[name]!r} vs {value!r})"
                    )
                    raise RefusedError(msg)
    return semantics


def _hourly_row(row: dict[str, Any]) -> dict[str, Any]:
    _object(row, "hourly row")
    bucket = row.get("lead_bucket")
    if not isinstance(bucket, str) or bucket not in KNOWN_LEAD_BUCKETS:
        msg = (
            f"unknown lead_bucket {bucket!r}; the pipeline's horizon changed and "
            f"the consumer's enum would reject the whole document"
        )
        raise RefusedError(msg)
    return {
        "valid_time": _normalise_timestamp(row.get("valid_time"), "hourly.valid_time"),
        "lead_hours": _number(row.get("lead_hours"), "hourly.lead_hours", 0),
        "lead_bucket": bucket,
        "values": _convert_values(row.get("values"), HOURLY_VARIABLES, "hourly"),
        "methods": _rename_map(row.get("methods"), HOURLY_VARIABLES, "hourly"),
        "release_ids": _rename_map(row.get("release_ids"), HOURLY_VARIABLES, "hourly"),
        "quantiles": _convert_quantiles(
            row.get("quantiles"), HOURLY_VARIABLES, "hourly"
        ),
        "selection_reasons": _rename_map(
            row.get("selection_reasons"), HOURLY_VARIABLES, "hourly"
        ),
    }


def _daily_row(row: dict[str, Any]) -> dict[str, Any]:
    _object(row, "daily row")
    date_local = row.get("date_local")
    if not isinstance(date_local, str):
        msg = "daily row has no date_local"
        raise RefusedError(msg)
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date_local):
            raise ValueError("expected YYYY-MM-DD")
        date.fromisoformat(date_local)
    except ValueError as exc:
        raise RefusedError(
            f"daily.date_local: invalid calendar date {date_local!r}"
        ) from exc
    return {
        "date_local": date_local,
        "lead_days": _number(
            row.get("lead_days"), "daily.lead_days", 0, MAX_SAFE_INTEGER, integer=True
        ),
        "values": _convert_values(row.get("values"), DAILY_VARIABLES, "daily"),
        "methods": _rename_map(row.get("methods"), DAILY_VARIABLES, "daily"),
        "release_ids": _rename_map(row.get("release_ids"), DAILY_VARIABLES, "daily"),
        "quantiles": _convert_quantiles(row.get("quantiles"), DAILY_VARIABLES, "daily"),
        "selection_reasons": _rename_map(
            row.get("selection_reasons"), DAILY_VARIABLES, "daily"
        ),
    }


def _transform_rows(
    document: dict[str, Any],
    product: str,
    builder: Callable[[dict[str, Any]], dict[str, Any]],
) -> list[dict[str, Any]]:
    result = []
    for index, row in enumerate(_product_rows(document, product)):
        try:
            result.append(builder(row))
        except RefusedError as exc:
            raise RefusedError(f"{product}[{index}]: {exc}") from exc
    return result


def _output_health(
    rows: list[dict[str, Any]], variables: dict[str, Conversion]
) -> dict[str, Any]:
    """Count absent/null values as unavailable, including omitted variable keys."""
    names = [value[0] for value in variables.values()]
    missing = {
        name: sum(row["values"].get(name) is None for row in rows) for name in names
    }
    expected = len(rows) * len(names)
    return {
        "rows": len(rows),
        "expected_values": expected,
        "available_values": expected - sum(missing.values()),
        "missing_by_variable": {
            name: count for name, count in missing.items() if count
        },
    }


def forecast_health(document: dict[str, Any]) -> dict[str, Any]:
    """Publication health is independent of model approval and holding policy."""
    observation_at = document["observation_at"]
    age = (
        (
            datetime.fromisoformat(document["issued_at"])
            - datetime.fromisoformat(observation_at)
        ).total_seconds()
        if observation_at is not None
        else None
    )
    observation_status = "fresh"
    if age is None:
        observation_status = "missing"
    elif age < 0:
        observation_status = "invalid"
    elif age >= OBSERVATION_MAX_AGE_SECONDS:
        observation_status = "stale"
    hourly = _output_health(document["hourly"], HOURLY_VARIABLES)
    daily = _output_health(document["daily"], DAILY_VARIABLES)
    output_status = "complete"
    if not hourly["available_values"] or not daily["available_values"]:
        output_status = "missing"
    elif hourly["missing_by_variable"] or daily["missing_by_variable"]:
        output_status = "partial"
    return {
        "status": "ok"
        if observation_status == "fresh" and output_status == "complete"
        else "attention",
        "observation": {
            "status": observation_status,
            "age_seconds": age,
            "max_age_seconds": OBSERVATION_MAX_AGE_SECONDS,
        },
        "outputs": {"status": output_status, "hourly": hourly, "daily": daily},
    }


def transform(document: dict[str, Any], published_at: datetime) -> dict[str, Any]:
    """Map the reviewed schema-v5/v6 shapes onto the open-sun contract.

    Schema 6 changes minutely release attribution. The published hourly/daily
    shape is compatible with schema 5; minutely rows are deliberately omitted.
    """
    _object(document, "forecast")
    version = document.get("schema_version")
    if type(version) is not int or version not in SUPPORTED_SOURCE_SCHEMA_VERSIONS:
        msg = (
            f"source schema_version is {version!r}, expected 5 or {SOURCE_SCHEMA_VERSION}; "
            f"review the contract before republishing"
        )
        raise RefusedError(msg)

    status = document.get("status")
    if not isinstance(status, str) or status not in {"ready", "degraded"}:
        msg = f"unknown status {status!r}"
        raise RefusedError(msg)

    # A degraded document is still published. It carries real values from
    # fallback methods and says so in status/status_reason; blanking the site
    # over an evidence-gate trip would be the worse failure.
    status_reason = document.get("status_reason")
    if status_reason is not None and not isinstance(status_reason, str):
        raise RefusedError("status_reason: expected a string or null")
    if status == "degraded" and not status_reason:
        status_reason = "serving gate reported no usable backtest evidence"

    _source_location(document)
    fingerprint = document.get("dataset_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint:
        raise RefusedError("dataset_fingerprint: expected a nonempty string")

    result = {
        "schema_version": CONTRACT_VERSION,
        "publisher_version": PUBLISHER_VERSION,
        "source_schema_version": version,
        "published_at": published_at.replace(microsecond=0).isoformat(),
        "issued_at": _normalise_timestamp(document.get("issued_at"), "issued_at"),
        "observation_at": _normalise_optional_timestamp(
            document.get("observation_at"), "observation_at"
        ),
        "issue_interval_seconds": ISSUE_INTERVAL_SECONDS,
        "timezone": document.get("timezone"),
        "dataset_fingerprint": fingerprint,
        "sources": _string_list(document.get("sources"), "sources"),
        "release_ids": _release_id_list(document.get("release_ids")),
        "status": status,
        "status_reason": status_reason,
        "units": dict(UNITS),
        "truth_semantics": _truth_semantics(document),
        "hourly": _transform_rows(document, "hourly", _hourly_row),
        "daily": _transform_rows(document, "daily", _daily_row),
    }
    result["health"] = forecast_health(result)
    return result


def _finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"number exceeds the finite range: {token[:80]}")
    return value


def _finite_json_int(token: str) -> int:
    # Preserve integer precision, but refuse integers that overflow a browser's
    # floating-point representation just as we refuse overflowing exponents.
    _finite_json_float(token)
    return int(token)


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"nonstandard numeric constant: {token}")


def strict_json_loads(content: str | bytes, source: Path) -> Any:
    """Validate untrusted publication input at its parsing boundary."""
    try:
        return json.loads(
            content,
            parse_constant=_reject_json_constant,
            parse_float=_finite_json_float,
            parse_int=_finite_json_int,
        )
    except (ValueError, RecursionError) as exc:
        raise RefusedError(f"{source} is not valid JSON: {exc}") from exc


def _read_document(source: Path) -> tuple[bytes, dict[str, Any]]:
    """Keep the original bytes alongside the strictly parsed source object."""
    try:
        content = source.read_bytes()
        raw = content.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read {source}: {exc}"
        raise RefusedError(msg) from exc
    document = strict_json_loads(raw, source)
    if not isinstance(document, dict):
        msg = f"{source} does not contain a JSON object"
        raise RefusedError(msg)
    return content, document


def load_document(source: Path) -> dict[str, Any]:
    return _read_document(source)[1]


def serialise(payload: dict[str, Any]) -> bytes:
    """Serialise compactly, and never emit bare NaN/Infinity.

    Python's json defaults to writing NaN, which is invalid JSON: the consumer's
    response.json() would throw and the entire forecast would vanish behind an
    opaque parse error.
    """
    text = json.dumps(payload, allow_nan=False, separators=(",", ":"))
    return text.encode("utf-8") + b"\n"


@dataclass(frozen=True)
class PreparedFile:
    """Exact Git bytes and an explicitly prepared comparison digest."""

    content: bytes
    comparison_digest: str

    @classmethod
    def raw(cls, content: bytes) -> PreparedFile:
        return cls(content, hashlib.sha256(content).hexdigest())

    @classmethod
    def document(cls, payload: dict[str, Any]) -> PreparedFile:
        comparison = {
            key: payload[key] for key in sorted(payload) if key != "published_at"
        }
        # Nested order can affect interpolation between duplicate probabilities.
        # Normalize root field order only; preserve all nested maps as supplied.
        canonical = json.dumps(
            comparison, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        return cls(serialise(payload), hashlib.sha256(canonical).hexdigest())


def prepare_forecast(
    document: dict[str, Any], published_at: datetime
) -> tuple[dict[str, Any], PreparedFile]:
    """Pure core conversion/serialization, independent of private configuration."""
    payload = transform(document, published_at)
    return payload, PreparedFile.document(payload)


def prepare_publishable_forecast(
    document: dict[str, Any],
    published_at: datetime,
    *,
    expected_location: tuple[float, float],
) -> tuple[dict[str, Any], PreparedFile]:
    """The common admission boundary for publication and both hold-cache paths."""
    validate_station_location(document, expected_location)
    return prepare_forecast(document, published_at)


# --------------------------------------------------------------------------
# Git
# --------------------------------------------------------------------------

DATA_BRANCH_README = """\
# open-sun data branch

Machine-generated. Do not merge, do not commit here by hand.

`forecast.json` is a published grounded-weather-forecast document (imperial
units, no minutely block) written hourly by `publish_forecast.py`, which lives
at `scripts/publish_forecast.py` on `main` and is deployed to
`~/Library/Application Support/grounded-weather-forecast/`.

`town-card.json` is the versioned, compact Lake Arrowhead homepage document,
rendered by the stdlib `scripts/town_card.py` helper when available. It is omitted
on card-generation failure or when no usable observation or forecast remains;
the forecast and station documents continue publishing. Treat a missing card
as unavailable rather than retaining previously fetched content indefinitely.

`current.json`, `daily.json` and `hourly.json` are station observations,
rendered from the ambientweather2sqlite database by `publish_station.py`
(`scripts/publish_station.py` on `main`) and folded into the same commit. The
station is a LAN device with no route from Vercel, so publishing here is what
lets `app/page.tsx` prerender at build time.

This branch is force-pushed as a single unparented commit each hour, so it has
no history and no diffs -- every file must be rewritten together or the ones
left out are deleted. `vercel.json` here disables deployments for the branch.

The contracts are consumed by `lib/forecast-schemas.ts` and `lib/schemas.ts` on
`main`; publisher and consumer must change together. `forecast.json` includes
`publisher_version`, identifying the forecast publisher release. The card and
station documents do not carry that release marker.
"""

# Names this script writes itself; an --include-dir may not shadow them.
RESERVED_BRANCH_FILES = frozenset(
    {"README.md", "forecast.json", "vercel.json", "town-card.json"}
)
REQUIRED_STATION_FILES = frozenset({"current.json", "daily.json", "hourly.json"})

DATA_BRANCH_VERCEL = """\
{
  "$schema": "https://openapi.vercel.sh/vercel.json",
  "git": {
    "deploymentEnabled": false
  }
}
"""


def _git_env(git_dir: Path) -> dict[str, str]:
    """Build a hermetic environment for every git subprocess.

    Nulling both config scopes drops any dependence on ~/.gitconfig (which sets
    an interactive editor) and on the Xcode-supplied system gitconfig (the only
    thing configuring credential.helper, and it would vanish with an xcode-select
    change). That makes the identity variables mandatory rather than optional.

    Auth is SSH with an explicit key file: there is no stored HTTPS credential
    for github.com, so an HTTPS push would fail non-interactively, and the key is
    passphrase-free so it needs no agent -- which launchd does not provide.
    """
    ssh_command = (
        "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes "
        f"-i {SSH_KEY} -o UserKnownHostsFile={KNOWN_HOSTS}"
    )
    return {
        "GIT_DIR": str(git_dir),
        "GIT_SSH_COMMAND": ssh_command,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "/usr/bin/true",
        "SSH_ASKPASS": "/usr/bin/true",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "grounded-weather-forecast",
        "GIT_AUTHOR_EMAIL": "grounded@localhost",
        "GIT_COMMITTER_NAME": "grounded-weather-forecast",
        "GIT_COMMITTER_EMAIL": "grounded@localhost",
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
    }


def _git(
    args: list[str],
    env: dict[str, str],
    *,
    stdin: bytes | None = None,
    timeout: int = LOCAL_TIMEOUT_S,
) -> str:
    try:
        result = subprocess.run(  # noqa: S603 - fixed binary, no shell
            [GIT, *args],
            env=env,
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        msg = f"git {args[0]} timed out after {timeout}s"
        raise GitError(msg) from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        msg = f"git {args[0]} exited {result.returncode}: {detail}"
        raise GitError(msg)
    return result.stdout.decode("utf-8").strip()


def collect_extra_blobs(include_dir: Path) -> tuple[dict[str, PreparedFile], Any]:
    """Read the station documents that share this commit.

    The branch is one unparented commit force-pushed wholesale, so anything not
    in this tree is deleted from the branch. Station and forecast documents
    therefore cannot be published by two independent jobs -- they would erase
    each other every hour -- which is why publish_station.py writes to a
    directory and this function folds the result in.
    """
    if not include_dir.is_dir():
        msg = f"--include-dir {include_dir} is not a directory"
        raise RefusedError(msg)

    paths = sorted(include_dir.glob("*.json"))
    missing = REQUIRED_STATION_FILES.difference(path.name for path in paths)
    if missing:
        raise RefusedError(
            f"--include-dir {include_dir} is missing required station files: "
            + ", ".join(sorted(missing))
        )

    blobs: dict[str, PreparedFile] = {}
    current = None
    for path in paths:
        if path.name in RESERVED_BRANCH_FILES:
            # Silently overwriting forecast.json with a station document would
            # be an unusually quiet way to lose the forecast.
            msg = f"{path.name} in {include_dir} collides with a file this script owns"
            raise RefusedError(msg)
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise RefusedError(f"cannot read {path}: {exc}") from exc
        # Refuse rather than publish a file the consumer cannot parse; a stale
        # document keeps the page working, a truncated one does not.
        document = strict_json_loads(content, path)
        blobs[path.name] = PreparedFile.raw(content)
        if path.name == "current.json":
            current = document

    return blobs, current


def build_commit(
    blobs: dict[str, bytes],
    git_dir: Path,
    branch: str,
    issued_at: str,
) -> str:
    """Commit an already prepared file map; no weather logic belongs here."""
    env = _git_env(git_dir)
    _git(["init", "--bare", "--quiet", f"--initial-branch={branch}", str(git_dir)], env)

    # mktree wants entries sorted by name.
    entries = "".join(
        f"100644 blob {_git(['hash-object', '-w', '--stdin'], env, stdin=content)}\t{name}\n"
        for name, content in sorted(blobs.items())
    )
    tree = _git(["mktree"], env, stdin=entries.encode("utf-8"))

    message = (
        f"forecast issued {issued_at}\n\n"
        f"Machine-generated by publish_forecast.py {PUBLISHER_VERSION}. "
        f"Force-pushed hourly; this branch is data only and must not be merged.\n"
    )
    # No -p: each push replaces the branch wholesale, so it stays one commit deep.
    commit = _git(["commit-tree", tree, "-m", message], env)
    _git(["update-ref", f"refs/heads/{branch}", commit], env)
    return commit


def push(git_dir: Path, remote: str, branch: str, commit: str | None = None) -> None:
    env = _git_env(git_dir)
    refspec = f"{commit or f'refs/heads/{branch}'}:refs/heads/{branch}"
    last: GitError | None = None
    for attempt, delay in enumerate(PUSH_RETRY_DELAYS_S, start=1):
        if delay:
            time.sleep(delay)
        try:
            _git(
                ["push", "--force", "--quiet", remote, refspec],
                env,
                timeout=PUSH_TIMEOUT_S,
            )
        except GitError as exc:
            last = exc
            _diagnostic(f"push attempt {attempt} failed: {exc}")
        else:
            return
    raise last if last else GitError("push produced no result")


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _report_card_failure(reason: str) -> None:
    """Report an unexpected optional-helper failure from its exception handler."""
    _diagnostic(f"warning: omitting town-card.json: {reason}")
    _diagnostic(traceback.format_exc().rstrip("\n"))


def prepare_town_card(payload: dict[str, Any], current: Any) -> PreparedFile | None:
    """An optional output may fail without stopping the core publication."""
    try:
        import town_card as helper
    except Exception:
        _report_card_failure("helper unavailable")
        return None

    api_version = getattr(helper, "TOWN_CARD_API_VERSION", None)
    implementation = getattr(helper, "TOWN_CARD_IMPLEMENTATION_VERSION", None)
    if not isinstance(implementation, str) or not implementation.strip():
        implementation = "unversioned"
    _log(
        f"town-card helper: implementation {implementation}, API {api_version!r}, "
        f"location {getattr(helper, '__file__', '<unknown>')}"
    )
    if type(api_version) is not int or api_version != SUPPORTED_TOWN_CARD_API_VERSION:
        _diagnostic(
            "warning: omitting town-card.json: incompatible helper API "
            f"(expected {SUPPORTED_TOWN_CARD_API_VERSION}, actual {api_version!r}, "
            f"helper {getattr(helper, '__file__', '<unknown>')})"
        )
        return None

    try:
        build_town_card = helper.build_town_card
        CardInputError = helper.CardInputError
        if (
            not callable(build_town_card)
            or not isinstance(CardInputError, type)
            or not issubclass(CardInputError, Exception)
            or CardInputError.__module__ == "builtins"
        ):
            raise TypeError(
                "helper API exports must be a builder and custom exception class"
            )
    except Exception:
        _report_card_failure("unexpected error")
        return None

    try:
        card = build_town_card(
            payload,
            current,
            diagnostic=lambda message: _diagnostic(
                f"warning: town-card.json: {message}"
            ),
        )
        if not isinstance(card, dict):
            raise TypeError("town-card builder must return an object")
        return PreparedFile.document(card)
    except CardInputError as exc:
        _diagnostic(f"warning: omitting town-card.json: {exc}")
    except Exception:
        _report_card_failure("unexpected error")
    return None


def publication_fingerprint(
    files: dict[str, PreparedFile], remote: str, branch: str
) -> str:
    """Identify the destination and prepared comparisons without reparsing files."""
    digests = {name: entry.comparison_digest for name, entry in files.items()}
    identity = json.dumps(
        [remote, branch, digests], sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(identity).hexdigest()


def publication_state_path(remote: str, branch: str) -> Path:
    destination = json.dumps([remote, branch], separators=(",", ":")).encode("utf-8")
    name = hashlib.sha256(destination).hexdigest()
    return STAMP.with_name("last-published-states") / f"{name}.json"


@dataclass(frozen=True)
class PublicationState:
    fingerprint: str
    issued_at: str


# Keep repeated selector/publication reads, but report each unchanged future
# record once per process. A valid/missing/changed record resets its diagnostic.
_future_history_warnings: dict[Path, str] = {}


def read_publication_state(
    remote: str, branch: str, *, eligibility_clock: datetime | None = None
) -> PublicationState | None:
    """Read history using the caller's pinned safety clock, or sample UTC once."""
    clock = eligibility_clock if eligibility_clock is not None else _utc_now()
    path = publication_state_path(remote, branch)
    try:
        content = path.read_bytes()
        state = strict_json_loads(content, path)
    except (OSError, RefusedError):
        _future_history_warnings.pop(path, None)
        return None
    digest = hashlib.sha256(content).hexdigest()
    if _future_history_warnings.get(path) != digest:
        _future_history_warnings.pop(path, None)
    if (
        not isinstance(state, dict)
        or type(state.get("schema_version")) is not int
        or state["schema_version"] != 2
        or state.get("remote") != remote
        or state.get("branch") != branch
    ):
        return None
    fingerprint = state.get("fingerprint")
    if (
        isinstance(fingerprint, str)
        and len(fingerprint) == 64
        and all(c in "0123456789abcdef" for c in fingerprint)
    ):
        try:
            issued_at = _normalise_timestamp(state.get("issued_at"), "state.issued_at")
        except RefusedError:
            return None
        try:
            refuse_future_issue(
                datetime.fromisoformat(issued_at),
                clock,
            )
        except RefusedError as exc:
            if path not in _future_history_warnings:
                _diagnostic(
                    f"warning: ignoring future-dated publication state {path}: {exc}"
                )
                _future_history_warnings[path] = digest
            return None
        _future_history_warnings.pop(path, None)
        return PublicationState(fingerprint, issued_at)
    return None


def publication_floor(
    remote: str, branch: str, state: PublicationState | None
) -> datetime | None:
    """Use only the destination-validated record; bare stamps lack provenance."""
    return datetime.fromisoformat(state.issued_at) if state is not None else None


def refuse_future_issue(issued: datetime, clock: datetime) -> None:
    ahead = (issued - clock).total_seconds()
    if ahead > CLOCK_SKEW_TOLERANCE_SECONDS:
        raise RefusedError(
            f"issued_at {issued.isoformat()} is {ahead:.6f}s in the future; "
            f"maximum clock skew is {CLOCK_SKEW_TOLERANCE_SECONDS}s "
            f"at {clock.isoformat()}"
        )


def refuse_rollback(issued: datetime, floor: datetime | None) -> None:
    if floor is not None and issued < floor:
        raise RefusedError(
            f"issued_at {issued.isoformat()} is older than the last known publication "
            f"{floor.isoformat()}"
        )


@contextmanager
def publication_lock(remote: str, branch: str) -> Iterator[None]:
    """Serialize cooperating publishers without replacing/removing the lock inode."""
    path = publication_state_path(remote, branch).with_suffix(".lock")
    descriptor = None
    try:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            deadline = time.monotonic() + PUBLICATION_LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise GitError(f"timed out waiting for publication lock {path}")
                    time.sleep(min(0.05, remaining))
        except OSError as exc:
            raise GitError(f"cannot acquire publication lock {path}: {exc}") from exc
        yield
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as exc:
                _diagnostic(f"warning: could not close publication lock {path}: {exc}")


def write_publication_state(
    fingerprint: str, remote: str, branch: str, issued_at: str
) -> None:
    """Record a successful push; write failure weakens local rollback protection."""
    path = publication_state_path(remote, branch)
    partial = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as output:
            partial = Path(output.name)
            json.dump(
                {
                    "schema_version": 2,
                    "remote": remote,
                    "branch": branch,
                    "fingerprint": fingerprint,
                    "issued_at": issued_at,
                },
                output,
            )
            output.write("\n")
        partial.replace(path)
    except OSError as exc:
        _diagnostic(f"warning: could not write publication state {path}: {exc}")
    finally:
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                _diagnostic(
                    f"warning: could not remove temporary publication state {partial}: {exc}"
                )


def write_stamp(issued_at: str) -> None:
    """Atomically update the production monitor stamp, never a rollback floor."""
    partial = None
    try:
        STAMP.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = stat.S_IMODE(STAMP.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=STAMP.parent,
            prefix=f".{STAMP.name}.",
            delete=False,
        ) as output:
            partial = Path(output.name)
            os.fchmod(output.fileno(), mode)
            output.write(f"{issued_at}\n")
        partial.replace(STAMP)
    except OSError as exc:
        # This legacy issue-time stamp is retained for production observers.
        # Publication deduplication uses the separate fingerprint state.
        _diagnostic(f"warning: could not write stamp {STAMP}: {exc}")
    finally:
        if partial is not None:
            try:
                partial.unlink(missing_ok=True)
            except OSError as exc:
                _diagnostic(
                    f"warning: could not remove temporary stamp {partial}: {exc}"
                )


@dataclass(frozen=True)
class PublicationReceipt:
    """Exact bytes and commit acknowledged by a successful push, not a branch readback."""

    commit: str
    forecast_bytes: bytes
    source_sha256: str
    issued_at: str
    published_at: str
    remote: str
    branch: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "commit_binding": "publisher successful explicit-commit push",
            "commit": self.commit,
            "forecast_base64": base64.b64encode(self.forecast_bytes).decode("ascii"),
            "forecast_sha256": hashlib.sha256(self.forecast_bytes).hexdigest(),
            "source_sha256": self.source_sha256,
            "issued_at": self.issued_at,
            "published_at": self.published_at,
            "remote": self.remote,
            "branch": self.branch,
            "publisher_version": PUBLISHER_VERSION,
            "public_schema_version": CONTRACT_VERSION,
        }


@dataclass(frozen=True)
class PublicationResult:
    exit_code: int
    outcome: str
    receipt: PublicationReceipt | None = None
    output_failed: bool = False


def _run_publication(
    *,
    source: str | Path | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
    print_payload: bool = False,
    dry_run: bool = False,
    no_push: bool = False,
    force: bool = False,
    include_dir: str | Path | None = None,
    now: datetime | None = None,
) -> tuple[PublicationResult, bytes | None]:
    try:
        if isinstance(include_dir, str) and not include_dir:
            raise RefusedError(
                "--include-dir must not be empty; omit it for forecast-only publication"
            )
        staging = Path(include_dir) if include_dir is not None else None
        source_bytes, document = _read_document(resolve_source(source))
        expected_location = configured_station_location()
        # Refuse known bad input before a potentially long lock wait. Inspection
        # modes can use this preparation; real publication prepares again below.
        preparation_time = now
        if preparation_time is None:
            preparation_time = _utc_now() if dry_run or no_push else datetime.now(UTC)
        payload, forecast_file = prepare_publishable_forecast(
            document,
            preparation_time,
            expected_location=expected_location,
        )
        extra_blobs, current = (
            collect_extra_blobs(staging) if staging is not None else ({}, None)
        )
    except RefusedError as exc:
        _diagnostic(f"refusing to publish: {exc}")
        return PublicationResult(2, "refused"), None

    body = None
    station_names = frozenset(extra_blobs)
    try:
        with nullcontext() if dry_run or no_push else publication_lock(remote, branch):
            if not dry_run and not no_push:
                # Station files may have advanced while another publisher held
                # the lock. Only this fresh snapshot is authoritative.
                extra_blobs, current = (
                    collect_extra_blobs(staging) if staging is not None else ({}, None)
                )
                missing = station_names.difference(extra_blobs)
                if missing:
                    raise RefusedError(
                        "station files disappeared while waiting for the publication lock: "
                        + ", ".join(sorted(missing))
                    )
                # Output and eligibility use the post-wait clock; an explicit
                # override controls preparation only, never safety checks.
                clock = _utc_now()
                payload, forecast_file = prepare_publishable_forecast(
                    document,
                    now if now is not None else clock,
                    expected_location=expected_location,
                )
            body = forecast_file.content
            issued_at = payload["issued_at"]
            town = prepare_town_card(payload, current)
            files = {
                "README.md": PreparedFile.raw(DATA_BRANCH_README.encode("utf-8")),
                "forecast.json": forecast_file,
                "vercel.json": PreparedFile.raw(DATA_BRANCH_VERCEL.encode("utf-8")),
                **extra_blobs,
            }
            if town is not None:
                files["town-card.json"] = town
            fingerprint = publication_fingerprint(files, remote, branch)

            if dry_run:
                _log(
                    f"dry run: {issued_at} ({payload['status']}), "
                    f"{len(payload['hourly'])} hourly + {len(payload['daily'])} daily, "
                    f"{len(body)} bytes"
                    + (
                        f", plus {len(extra_blobs)} station document(s)"
                        if extra_blobs
                        else ""
                    )
                )
                return PublicationResult(0, "dry-run"), body

            if not no_push:
                issued = datetime.fromisoformat(issued_at)
                refuse_future_issue(issued, clock)
                state = read_publication_state(remote, branch, eligibility_clock=clock)
                floor = publication_floor(remote, branch, state)
                if floor is None:
                    _diagnostic(
                        f"no trustworthy publication history for {remote} {branch}; "
                        "local rollback protection unavailable"
                    )
                refuse_rollback(issued, floor)
                if not force and state is not None and state.fingerprint == fingerprint:
                    _log(f"{issued_at}: publication state unchanged; skipping")
                    return PublicationResult(0, "unchanged"), body

            temporary = tempfile.mkdtemp(
                prefix="grounded-publish.", dir=_publication_scratch_dir()
            )
            try:
                git_dir = Path(temporary) / "repo.git"
                commit = build_commit(
                    {name: entry.content for name, entry in files.items()},
                    git_dir,
                    branch,
                    issued_at,
                )
                if no_push:
                    # Keep the debug repo so operators can inspect its tree.
                    _log(f"built {commit} (not pushed); inspect with:")
                    _log(f"  git --git-dir {git_dir} cat-file -p {commit}^{{tree}}")
                    return PublicationResult(0, "built-only"), body
                push(git_dir, remote, branch, commit)
            finally:
                if not no_push:
                    shutil.rmtree(temporary, ignore_errors=True)

            if remote == DEFAULT_REMOTE and branch == DEFAULT_BRANCH:
                write_stamp(issued_at)
            write_publication_state(fingerprint, remote, branch, issued_at)
    except RefusedError as exc:
        _diagnostic(f"refusing to publish: {exc}")
        return PublicationResult(2, "refused"), body
    except GitError as exc:
        _diagnostic(f"publish failed: {exc}")
        return PublicationResult(3, "failed"), body
    _log(
        f"published {issued_at} ({payload['status']}) as {commit[:12]} "
        f"to {branch}: {len(body)} bytes"
        + (f" + {', '.join(sorted(extra_blobs))}" if extra_blobs else "")
    )
    return (
        PublicationResult(
            0,
            "pushed",
            PublicationReceipt(
                commit,
                body,
                hashlib.sha256(source_bytes).hexdigest(),
                issued_at,
                payload["published_at"],
                remote,
                branch,
            ),
        ),
        body,
    )


def _run_with_output(
    *, print_payload: bool = False, _status: _OutputStatus | None = None, **options: Any
) -> tuple[PublicationResult, bool]:
    """Emit handled output after unlocking, retaining the publication outcome."""
    status = _status if _status is not None else _OutputStatus()
    token = _output_status.set(status)
    log_token = _active_log_stream.set(sys.stderr if print_payload else sys.stdout)
    try:
        result, body = _run_publication(print_payload=print_payload, **options)
        if print_payload and body is not None:
            error = _write_output(sys.stdout, body.decode("utf-8"))
            if error is not None:
                _diagnostic(
                    f"warning: could not write --print output: {error}; "
                    f"publication outcome remains {result.outcome} (exit {result.exit_code})"
                )
        failed = bool(status.failures)
        return replace(result, output_failed=failed), failed
    finally:
        _active_log_stream.reset(log_token)
        _output_status.reset(token)


def run_with_receipt(
    *,
    source: str | Path | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
    print_payload: bool = False,
    dry_run: bool = False,
    no_push: bool = False,
    force: bool = False,
    include_dir: str | Path | None = None,
    now: datetime | None = None,
) -> PublicationResult:
    result, _ = _run_with_output(
        source=source,
        remote=remote,
        branch=branch,
        print_payload=print_payload,
        dry_run=dry_run,
        no_push=no_push,
        force=force,
        include_dir=include_dir,
        now=now,
    )
    return result


def run(
    *,
    source: str | Path | None = None,
    remote: str = DEFAULT_REMOTE,
    branch: str = DEFAULT_BRANCH,
    print_payload: bool = False,
    dry_run: bool = False,
    no_push: bool = False,
    force: bool = False,
    include_dir: str | Path | None = None,
    now: datetime | None = None,
) -> int:
    """Compatibility API: retain the existing integer exit-code contract."""
    return run_with_receipt(
        source=source,
        remote=remote,
        branch=branch,
        print_payload=print_payload,
        dry_run=dry_run,
        no_push=no_push,
        force=force,
        include_dir=include_dir,
        now=now,
    ).exit_code


def _main_with_output(
    argv: list[str] | None = None, *, _status: _OutputStatus | None = None
) -> tuple[PublicationResult, bool]:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--source", help="forecast.json (default: active project or validated checkout sibling)")
    parser.add_argument("--remote", default=DEFAULT_REMOTE, help="git remote to push to")
    parser.add_argument("--branch", default=DEFAULT_BRANCH, help="branch to force-push")
    parser.add_argument("--print", dest="print_payload", action="store_true",
                        help="write the transformed document to stdout")
    parser.add_argument("--dry-run", action="store_true",
                        help="transform only: no git, no network, no stamp")
    parser.add_argument("--no-push", action="store_true",
                        help="always build the commit locally but do not push")
    parser.add_argument("--force", action="store_true",
                        help="publish even if the output state is unchanged")
    parser.add_argument(
        "--include-dir",
        help="directory containing current.json, daily.json and hourly.json to publish alongside",
    )
    args = parser.parse_args(argv)
    return _run_with_output(
        _status=_status,
        source=args.source,
        remote=args.remote,
        branch=args.branch,
        print_payload=args.print_payload,
        dry_run=args.dry_run,
        no_push=args.no_push,
        force=args.force,
        include_dir=args.include_dir,
    )


def main(argv: list[str] | None = None) -> int:
    result, _ = _main_with_output(argv)
    return result.exit_code


class _DiscardOutput:
    """Unbuffered shutdown sink when a process-owned descriptor cannot be repaired."""

    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        pass


def _quiet_failed_standard_streams(status: _OutputStatus) -> None:
    repaired: set[int] = set()
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if status.error_for(stream) is None:
            continue
        try:
            descriptor = stream.fileno()
            if type(descriptor) is not int or descriptor < 0:
                raise ValueError("unsupported standard-stream descriptor")
            if descriptor not in repaired:
                sink = os.open(os.devnull, os.O_WRONLY)
                try:
                    if sink != descriptor:
                        os.dup2(sink, descriptor)
                finally:
                    if sink != descriptor:
                        os.close(sink)
                repaired.add(descriptor)
        except (OSError, ValueError, AttributeError):
            # Standalone execution owns these references; imported APIs never
            # invoke this recovery or replace a caller's stream.
            setattr(sys, name, _DiscardOutput())
            try:
                stream.close()
            except (OSError, ValueError, AttributeError):
                pass


def _standalone_main(argv: list[str] | None = None) -> int:
    status = _OutputStatus()
    try:
        result, _ = _main_with_output(argv, _status=status)
        return result.exit_code
    finally:
        _quiet_failed_standard_streams(status)


if __name__ == "__main__":
    sys.exit(_standalone_main())

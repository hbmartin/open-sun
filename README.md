# Open Sun

A personal weather-station dashboard built with Next.js. It shows current conditions, a week of daily history, and per-hour detail for each day, along with sunrise/sunset information computed for Lake Arrowhead Village. The **Forecast** tab shows a ten-day grounded forecast with uncertainty bands, published from [grounded-weather-forecast](https://github.com/hbmartin/grounded-weather-forecast).

[![Deployed on Vercel](https://img.shields.io/badge/Deployed%20on-Vercel-black?style=for-the-badge&logo=vercel)](https://vercel.com/hbmartins-projects/v0-open-sun)

## How it works

- `app/page.tsx` is a server component that fetches three station documents — current conditions, daily summaries, and hourly data — plus the forecast (`lib/fetcher.ts`). All four are published files rather than live endpoints; see [the data pipeline](#the-data-pipeline).
- Responses are validated with zod schemas (`lib/schemas.ts`) and mapped into view models (`lib/mappers.ts`) before being handed to the client-side `WeatherApp` component.
- Sun times (sunrise, sunset, twilight phases) are computed locally with a vendored copy of [SunCalc](https://github.com/mourner/suncalc) (`lib/suncalc.ts`) using the fixed public Lake Arrowhead Village point.
- The rendered page is cached by Next.js. A Vercel cron job (see `vercel.json`) hits `GET /api/revalidate?secret=...` hourly, which calls `revalidatePath("/", "layout")` to refresh the cached page.
- The forecast is fetched from the same page render (`fetchForecastData`), validated against `lib/forecast-schemas.ts`, and mapped by `lib/forecast-mappers.ts`. It never throws: if the publisher is down, stale, or emitting an unrecognised shape, the Forecast tab explains why and the rest of the dashboard is unaffected.

Forecast health is separate from model approval. Publisher 2.4.10 emits a `health`
object to `forecast.json`: observation status (`fresh`, `stale`, `missing`, or
`invalid`), age in seconds at forecast issue time, and hourly/daily output
coverage. A station observation is fresh only when it is less than 30 minutes
old at issue time; a future observation is invalid. A null timestamp means no
recent observation was available, not proof of a particular receiver fault.
Source timestamps retain Python's supported microsecond precision. The frontend
uses the same precision for observation ages, including timezone offsets, so
fractional timestamps cannot cross the 30-minute cutoff through truncation.
`published_at` retains whole-second precision.
Output coverage counts all eight hourly and four daily fields in every emitted
row, including omitted or null values as missing and zero rain as available.
An empty or wholly unavailable product has `missing` output status. Counts do
not imply the advertised horizon has every timestamp; they describe emitted rows.
The UI derives document health from validated values, including older publishers;
emitted health metadata is advisory. Info labels completeness and row totals as
covering the entire published document. Evidence and method summaries instead
cover only surviving display rows after local-hour replacement, including DST
fall-back collisions. Duplicate daily dates use the last row, retaining each
date's first position; rendered days and summaries count each date once.
Raw document diagnostics still count every published row. The card retains its
independent first-matching-daily-row policy. Forecast's completeness warning uses its five selectable
metrics (temperature, humidity, wind speed, rain amount and rain probability)
in the final hourly slots and mapped daily ranges. A daily range is available
only when both bounds are finite; usable rain/POP quantiles can supply the
bounds without a point value. Humidity/wind ranges are expected on every rendered local date between the
earliest and latest dates with surviving hourly rows. An empty interior date
therefore triggers a warning, independent of daily-row order. Dates before or
after that observed hourly range remain exempt. This does not infer a fixed
96-hour horizon or detect a missing tail. Daily point POP and rainfall are checked separately
because the badge and condition icon use them. Missing points trigger a warning
without invalidating usable quantile ranges; missing POP still renders a dash.
Document health retains its independent eight/four raw-field counts; display
health counts five points per surviving hour, three ranges and two point inputs
per day, plus two humidity/wind ranges per day within the observed hourly range. Missing dew point, gust, or pressure can therefore
appear in Info without making Forecast amber. Discarded hourly rows affect
document diagnostics only. The warning stays the same when switching metric
tabs. An empty or wholly unavailable displayed product still triggers a warning;
counts do not infer individual missing hourly timestamps or an expected horizon.
`status: ready` continues to mean model approval. The public forecast shows
forecast freshness and displayed-output warnings. Station freshness warnings
belong in operator reports. Published station readings retain their observation
timestamps. Health reporting preserves the existing six-hour hold policy.

Duration labels retain lower-order units, for example “1 hour 30 minutes” and
“1 day 23 hours 59 minutes”. Age labels floor fractional seconds and retain
“less than 1 second” for subsecond ages; threshold labels preserve fractional
seconds through six digits, truncating the number's canonical decimal
representation before splitting units with integer arithmetic. Scientific
notation and large finite inputs follow the same rule, without rounding across
a cutoff. Negative and nonfinite duration inputs display as zero seconds.
Numeric health cutoffs are unchanged.

Hourly/daily variable-name lists live in a module without runtime dependencies;
schema-key tests guard agreement. Client health/provenance helpers do not import
or construct Zod schemas. Publisher-supplied health remains advisory; consuming
it as authoritative metadata is deferred.

## The data pipeline

Nothing here is served by a live API. Every document is **pushed** to the orphan [`data`](https://github.com/hbmartin/open-sun/tree/data) branch of this repository once an hour at `:45`, and open-sun reads it from `raw.githubusercontent.com` at render time; the existing `:00` revalidate cron picks up each new version.

```
grounded-weather-forecast predict ->  publish_forecast.py --include-dir  ->  branch `data`
aw2sqlite.db -> publish_station.py ->  (staged/*.json)  ---^                      |
                                       app/page.tsx  <-  raw.githubusercontent.com
```

Push rather than pull because **the station has no route from a deployed build**. It is a LAN device logged by [`ambientweather2sqlite`](https://github.com/hbmartin/ambientweather2sqlite) on a home Mac, so `localhost:8080` resolves to nothing in Vercel's build container. Since `app/page.tsx` prerenders `/`, that made every deployment fail with `ECONNREFUSED` from the moment ISR landed. Publishing the data instead needs no tunnel, no inbound port, and no always-on exposure of a home service — and the page stays buildable from anywhere, including CI and a laptop with no network path to the station.

The consequence is that freshness is bounded by the publish cadence rather than by request time. That costs nothing here: the page itself only regenerates hourly, so publishing more often than the cron would not change what anyone sees.

Both publishers write into **one commit**, because the branch is force-pushed wholesale as a single unparented commit — anything absent from that tree is deleted from the branch. `publish_station.py` therefore renders into a staging directory and `publish_forecast.py --include-dir` folds the result in. An explicitly empty `--include-dir` is refused with exit 2; omitting the flag intentionally allows forecast-only publication. Supplying a directory requires all three files: `current.json`, `daily.json` and `hourly.json`. Missing files refuse publication with exit 2, including in inspection modes; additional nonreserved JSON files remain supported. That staging directory persists between runs; each file is replaced atomically so a reader never sees a half-written file.

Station publisher 1.1.5 serializes all three documents before creating or replacing output files. A serialization failure leaves the previous files untouched and retains its original exception. Each replacement uses an exclusively created, uniquely named sibling temporary, closed before atomic replacement and cleaned up only by its owner. Existing destination permission bits are preserved; new files use the process umask. Each writer owns a separate temporary inode, so overlapping upgraded writers cannot modify another writer's published file. Files are still replaced individually: actual write/replacement failures, readers between replacements, and overlapping successful runs can yield mixed generations. Even after both successful writers finish, the three complete files can come from different runs. Generation coordination remains outside this protocol; legacy temporary files are left alone.

Station routine logs and warning/refusal messages use best-effort I/O, so failed diagnostics do not interrupt the replacement loop. Station `--print` serializes the complete object with strict nonfinite-number rejection before emitting bytes, preserving its existing structure and formatting, then writes and flushes stdout explicitly. Standalone payload write/flush failures report a best-effort stderr diagnostic, repair only failed process-owned streams before shutdown, and exit 1. Imported `main()` and `run()` rethrow the original payload exception without closing, replacing or redirecting caller-owned streams; their caller owns shutdown cleanup. Serialization and file errors retain their original exceptions. Diagnostic failures remain nonfatal, and deliberately disabled (`None`) streams remain disabled.

`main` is never touched by the publishers, and the orphan tree contains no `.github/workflows`, so publishing triggers neither a Vercel build nor a CI run.

### Town homepage document

The publisher also writes `town-card.json` in the same data-branch commit. Schema version 2 supplies the Lake Arrowhead town homepage with explicit station identity and units, timestamped observations, daily rainfall, forecast high/low and outlook, and 24 consecutive UTC-hour entries with fractional rain probability and nested 90%/60%/30% temperature intervals. The window starts at the next full hour at publication time, including across DST transitions; absent hours stay null. Card matching ignores fractional seconds in UTC hourly keys, so `13:00:00.000123` fills the `13:00:00` slot. It preserves the original instant for daylight calculations and keeps last-usable-duplicate selection. Nonzero minutes/seconds retain their existing unmatched behavior. Forecast timestamps and card issue times retain their precision; emitted card hour keys remain whole-hour timestamps. No wire-schema or helper-API bump is required. Observed rainfall keeps its actual local date. A forecast older than 12 hours is omitted while usable station observations remain available.

`scripts/town_card.py` owns the stdlib-only transformation. Condition thresholds, quantile interpolation, sunrise/sunset, and summary rules follow the UI helpers. The card additionally requires condition evidence and suppresses bands that are not nested, and its next-full-hour UTC window intentionally differs from the UI's current-hour, fixed-local-slot window. Shared document and edge fixtures exercise both Python and the production TypeScript mappers; populated spring/fall fixtures check actual weather values across DST. Run `python3 -m unittest discover -s scripts -t scripts` in addition to `pnpm test`.

Deploy both `publish_forecast.py` and `town_card.py` in the publisher directory, replacing the compatible helper first. Deploying the publisher alone does not install the fractional-hour matching fix. Publisher 2.2+ requires integer `TOWN_CARD_API_VERSION = 4`; compatible helper and publisher releases may differ. The helper declares `TOWN_CARD_IMPLEMENTATION_VERSION` independently of its API; the publisher logs the implementation version, API and loaded file location. Older compatible helpers with a missing or malformed implementation marker are logged as `unversioned` and remain usable. This marker is diagnostic only and is not added to public documents or receipts. A missing or unsupported API marker logs the expected/actual API and helper path, then omits the card without retrying an older call signature. Private station configuration is checked before any helper or Git operation; missing, malformed, out-of-area, or mismatched coordinates refuse publication with exit 2 and preserve the previous branch and publication state. Other card failures are optional: a missing helper or timezone database, invalid top-level timestamp, or unexpected card error also logs a warning and omits `town-card.json` while the forecast and station documents publish together. Because each commit replaces the branch tree, omission removes any previous card; consumers must handle a missing file as unavailable. Unexpected failures retain their traceback. API compatibility is checked before resolving helper exports; a helper claiming the supported API but missing or breaking its exports is reported as an unexpected helper failure. Its `CardInputError` export must be a custom `Exception` subclass; built-in classes such as `Exception`, `ValueError`, and `RuntimeError` are rejected so they cannot hide programming-error tracebacks.

Card validation recovers usable data with field-specific warnings: a malformed observation becomes null, invalid selected hourly values leave a gap, and a malformed quantile grid removes only that hour's bands. Rows outside the 24-hour window are ignored before weather-field validation. The last usable hourly duplicate wins; the first daily row matching the publication's local date remains authoritative even when empty or malformed. A point temperature may be null while usable uncertainty bands remain present.

An observation requires a timestamp with a UTC offset and at least one finite exported reading (zero is valid); older readings retain their actual timestamps and local rainfall dates. Forecasts expire strictly after 12 hours, before row validation. A fresh forecast also becomes null if it has no finite high/low, hourly temperature or probability, usable bands, or outlook derived from condition inputs. A sky condition requires at least one finite precipitation amount, rain probability, humidity, or wind speed; zero counts. Temperature-only and bands-only rows remain useful without inventing an outlook. Pressure-, dew-point-, gust-only, and all-null rows cannot invent sky conditions or overwrite an earlier usable hourly duplicate. When neither observation nor forecast remains usable, the card is omitted. The town Worker pulls this public file conditionally; Open Sun needs no town-site credential or outgoing webhook.

### Station location privacy

Both public documents use schema version 2 and omit station coordinates. The
map uses a fixed Lake Arrowhead Village center, independent of station identity.
Exact coordinates remain in the private forecasting project's `config.toml` and
private publisher configuration. The public app does not read or require
`LOCATION_LATITUDE` / `LOCATION_LONGITUDE`; existing private deployment values
can remain configured but are unused by the app.

The publisher validates its unpublished source against the private LOCATION
variables. If either variable is present, both must contain finite decimal
numbers (scientific notation is supported); empty strings, hexadecimal and
underscores are rejected without falling back to a file. When both variables
are absent, it reads `station-location.toml` beside the installed publisher and
helper, containing a `[station]` table with numeric `latitude` and `longitude`.
The file is ignored by Git and should have mode `0600`. Source and configured
coordinates must agree within 0.001 degree, both must be within 0.1 degree of
the Village point on each axis, and the source timezone must match
`America/Los_Angeles`. Configuration failures refuse the whole publication;
other optional town-card failures retain their documented warning behavior.

The helper API consumes only the coordinate-free public forecast and current
observations. Station identity validation belongs to the publisher, not the
optional card helper. All public sun,
twilight and moon times, including history, forecast icons and town-card icons,
use the fixed Village point (34.251, -117.189). Their timestamps can retain
millisecond precision because they describe this public point rather than the
private station. Shared fixtures and a cross-language location check keep
Python and TypeScript astronomy aligned. Tests use synthetic private inputs.

Deploy the updated consumer before the publisher: Open Sun accepts forecast
versions 1 and 2 during migration and strips legacy coordinate fields. Other
consumers of the town card must accept version 2 and use its station ID/label
instead of coordinate fields. Install the private location configuration and
both publisher helpers, then republish all data files together. This removes
coordinates from current publication; it does not rewrite existing Git history
or third-party copies.

### Contract

The forecast publisher accepts grounded-weather-forecast source schemas 5 and
6 and records the actual version in `source_schema_version`. Schema 6 updates
minutely attribution; the public forecast contract is version 2, with station coordinates omitted.
Unknown source versions are refused. Missing station observations remain
nullable.

`lib/forecast-schemas.ts` and `scripts/publish_forecast.py` are two halves of one contract and must change together. Breaking shape changes bump `schema_version` (the consumer explicitly allows supported versions); additive changes and fixes bump `publisher_version` only. The same applies to `lib/schemas.ts` and `scripts/publish_station.py`.

The station documents retain the `aw2sqlite` `/`, `/daily` and `/hourly` fields
and add `rain_total_in` for accumulated rainfall in inches. The station
publisher uses the logger's aggregation functions for other weather fields and
sums increases in the event-rain counter for each station-local day and hour.
Events spanning midnight contribute only new rain to the new day; counter
resets start a new event, and small dips/rebounds do not double-count rain.
Rainfall spanning an outage of more than ten minutes is unknown when it cannot
be assigned to a single day or hour. Unknown/missing totals display a dash,
never an average rate or a made-up zero. Two-hour history rows sum the totals
of their present hourly records. An absent hour record is skipped; if either
present record has an unknown or missing rainfall total, the row displays a
dash. If both hour records are absent, no row is shown. The current observation
card separately labels **Rain today** in inches and **Rain rate** in inches/hour,
with the actual station observation timestamp. This summary appears on Forecast
and History.

The rainfall summary first shows the observation's absolute time and date in
`America/Los_Angeles`. Relative age and freshness appear only after the screen's
shared minute clock is corrected on mount, so a cached page cannot initially
claim an age calculated at regeneration time.
The clock's `hasClientTime` flag records that browser time has been read; it
stays ready across router refreshes. The clock corrects immediately when the
tab becomes visible or the page is restored from the back/forward cache.
Relative age and its warning have reserved
space beneath the absolute timestamp so appearing text does not push the
following content down. This clock updates the age display; it does not fetch
a new observation.
Readings older than two hours are labeled **Older snapshot**. After local
midnight, **Rain today** becomes **Rain on [observation date]** for an older
day's observation, displayed as a readable date such as **Rain on Oct 10, 2026**.
Observation timestamps must be ISO datetimes with `Z` or an explicit timezone
offset. Station and forecast validation share this timestamp rule. Invalid
provided station timestamps are discarded with one structured server warning
containing the rejected value and validation issue path, code, and message,
while usable weather readings remain visible. Missing timestamps are silent.
Missing or invalid observation times
show **Reading time unavailable** and **Rain total**. Timestamps up to five
minutes ahead display **just now**; larger differences are identified as ahead
of the current time. The summary keeps one cadence note; the Info view's
**Station snapshots** card explains that a zero rain rate can still accompany
rainfall already accumulated, station collection runs every minute, dashboard
snapshots are published about hourly, and page caching can add further delay.

`publish_station.py` runs under the aw2sqlite project; the forecast publisher
stays stdlib-only. Two consequences worth knowing:

- **`daily.json` is bounded to eight days and `hourly.json` to the same window.** A published file cannot be re-queried per request, so the publisher bounds it to what the page actually shows; that also keeps `hourly.json` around 60 KB instead of dragging along the station's entire history.
- **`current.json` is the newest stored observation, not a live device read.** The collector writes every 60s, so it is at most a minute old when published — and unlike the live endpoint it does not require the station device to be reachable at publish time. `metadata.observed_at` carries its true timestamp. Fields the receiver may not report (`inTemp`, `inHumi`, `AbsPress`, `RelPress`, `pm25` and raw `uv`, which receiver firmware 4.6.2 dropped) are published as `null`; a missing value in any other sensor field refuses the station render. When making a field nullable, deploy the site before installing the publisher, because an older site rejects the `null`.

Points worth knowing when reading the forecast:

- **Freshness follows the screen's clock.** Forecast and Info warnings
  initially use the server's mapped snapshot so hydration matches first paint.
  They are recalculated from the issue time after the browser clock is corrected,
  on each minute tick, and immediately when the page resumes. Forecasts
  remain fresh through three hours, stale through twelve hours, and expired
  after twelve hours. The Forecast view keeps its absolute update timestamp.
- **Units are imperial and self-declared.** Every published document carries a `units` block that the zod schema asserts literal-by-literal, so a publisher that started emitting Celsius under `temp_f` would fail validation rather than render 25 as a plausible Fahrenheit reading.
- **`pop` is a fraction in `[0, 1]`**, never a percent. The view model scales it for display.
- **`valid_time` is the start of the clock hour.** Variables whose `truth_semantics` is `mean` (`temp_f`, `humidity_pct`, `dew_point_f`, `wind_speed_mph`) are averages over `[valid_time, valid_time + 1h)`; the rest are instantaneous at `valid_time`. This mirrors the pipeline's own `truth_hourly`, which buckets minute observations with `dt.truncate("1h")`.
- **Values may be `null` or absent, and quantile maps may be empty.** Both mean "no value"; the UI renders a dash rather than a zero.
- **Quantile grids vary in length** — six levels when a point forecast was dressed with residual quantiles, nineteen when the serving method emits a native distribution. Consumers must interpolate (`lib/quantiles.ts`), never index fixed keys. The displayed band is the 80% interval, chosen because p10/p90 are exact members of both grids.
- **`status: "ready"` is a weak guarantee.** It means *some* slice was promoted, not all of them. Per-row `release_ids` is the honest signal, and typically seven of ten daily rows carry none; those days are dimmed and labelled "unvalidated".
- **`issued_at` is the staleness signal.** If the publisher stops, the last document simply ages and the Forecast tab says so.

### Deploying the publishers

`scripts/publish_forecast.py` and `scripts/publish_station.py` are the reviewed sources of truth; the copies that actually run live outside this repository:

```bash
publisher_dir="$HOME/Library/Application Support/grounded-weather-forecast"
mkdir -p "$publisher_dir"
# Install the compatible helper before the publisher. Each rename is atomic.
cp scripts/town_card.py "$publisher_dir/town_card.py.next"
mv "$publisher_dir/town_card.py.next" "$publisher_dir/town_card.py"
cp scripts/publish_forecast.py "$publisher_dir/publish_forecast.py.next"
mv "$publisher_dir/publish_forecast.py.next" "$publisher_dir/publish_forecast.py"
cp scripts/publish_station.py "$publisher_dir/publish_station.py.next"
mv "$publisher_dir/publish_station.py.next" "$publisher_dir/publish_station.py"
```

Both need Python 3.12+ and are invoked through `uv` by the `io.github.hbmartin.grounded-predict` LaunchAgent, via `hourly-predict-publish.py`, which runs `predict`, then the station render, then the publish — one process, so nothing races on a non-atomic write and no two jobs can overwrite each other's files on the branch. `publish_forecast.py` is stdlib-only; `publish_station.py` runs under the aw2sqlite project because it imports that project's aggregation functions.

Publisher inputs are resolved at runtime, without volume or home-directory data
defaults. `publish_forecast.py --source PATH` always uses that exact input. When
omitted, it uses `forecast.json` in the working directory, or a validated sibling
`grounded-weather-forecast` checkout when invoked from an `open-sun` checkout.
An active forecast project with missing output never falls back to another
checkout; missing, ambiguous, or malformed discovery inputs are refused with exit
2 before Git runs or the publication stamp changes. Installed copies should run
with the forecast project as their working directory, as the LaunchAgent already
does through `uv --directory`.

`publish_station.py --db PATH` uses the given database. Without it, the script
uses `ambientweather2sqlite`'s existing configuration discovery (working-directory
`aw2sqlite.toml`, then `~/.aw2sqlite.toml`) and configured `database_path`.
Relative database paths follow the collector's working-directory semantics.
Missing or invalid configuration and databases are refused with exit 2 before
documents are written. The hourly wrapper instead passes the absolute database
from the forecast project's `station.db_path`, keeping forecast and station
publication on the same configured observations.

Useful flags: `publish_forecast.py --dry-run --print` inspects a transformed document without touching git, and `--no-push` always builds the commit locally, even for unchanged output, for `git cat-file -p <sha>^{tree}`. `publish_station.py --print` dumps all three station documents to stdout. `forecast.json` includes `publisher_version`, so a stale deployed publisher is visible from the raw URL alone; helper compatibility is reported separately in diagnostics.

Publisher 2.4.10 skips only when the complete meaningful output is unchanged for the exact destination remote/branch pair. Its SHA-256 fingerprint includes the forecast, station bytes, static branch files, and card contents or absence; only the forecast and card's top-level `published_at` fields are ignored. The publisher prepares comparisons directly from the document objects, keeping station bytes intact and parsing each station document once per validated snapshot. Window advancement, forecast expiry, changed readings, and card removal/restoration therefore publish even when `issued_at` stays the same. Unchanged runs with `--include-dir` can skip.

Publication state lives beside the legacy `last-published` stamp, under `last-published-states/<destination-id>.json`. The destination ID is SHA-256 of compact JSON containing the exact remote and branch strings. Each schema-version-2 record includes that destination, its fingerprint, and the normalized forecast `issued_at`, and is replaced atomically only after a successful push. Alternating destinations retains independent state. Version-1 records are ignored, causing one initial publication per destination after upgrading. Missing, corrupt, unsupported, mismatched, or implausibly future-dated records disable deduplication and local rollback protection. State schema 2 and destination IDs are unchanged in 2.4.10; no state migration is needed. The old singleton `last-published-state.json` remains ignored and can be removed after upgrading all installed publishers.

The legacy `last-published` timestamp is reserved for successful pushes to the exact default production pair, `git@github.com:hbmartin/open-sun.git` and `data`. Scratch branches, other remotes, and differently spelled aliases update only their destination-specific fingerprint records. The stamp is for monitors only: older releases wrote it for arbitrary destinations, so it is never trusted as publication history. It is replaced atomically using a unique sibling temporary file, preserving existing permission bits; newly created stamps use `0644`. Replacement operates on the stamp path itself: an existing symlink is replaced rather than followed. Forecast/card wire schemas and fingerprint calculation are unchanged.

Before a real push, the publisher refuses a forecast older than the latest trustworthy local issue time for that exact destination. Equal issue times can still publish changed readings, windows, or forecast contents. Every destination uses only its own valid schema-2 record; a legacy stamp cannot supply or raise its floor. Ready candidates below that floor cannot overwrite the cache and instead consult an eligible hold. Held snapshots below the floor are also ineligible. Without a usable hold, selection returns the incoming candidate for normal publication/refusal. Callers selecting for another destination must pass the same `remote`/`branch` to `choose_source`, `remember_good`, and publication.

A persistent sibling `.lock` file serializes cooperating publishers from history reading through rollback/dedup checks, push, and state/stamp updates. Acquisition times out after ten minutes (600 seconds) with exit 3; the lock inode is never replaced or deleted, and process exit releases the advisory lock. This is local protection: there is no remote verification, and lost/corrupt/unwritten history, older publishers, other machines, and differently spelled destination aliases can bypass it. Without a trustworthy floor, publication proceeds with an explicit diagnostic. A history-write failure after a successful push remains nonfatal but can weaken later rollback protection, even if the monitor stamp was written successfully. Upgrade all cooperating publishers before relying on this policy.

Before a real push, `issued_at` may be at most five minutes ahead of current UTC; exactly five minutes is accepted. The check occurs inside the lock, before rollback/deduplication checks, using a separately mockable trusted UTC clock. Each publication pins one safety-clock observation after lock acquisition and uses it for both candidate and history checks, so a backward step between those checks cannot discard the rollback floor. Each selection/cache-admission operation likewise shares one safety-clock observation across candidate checks, held age and history; independent operations still sample UTC afresh. The Python `now` keyword controls preparation time only and cannot override input/history future checks or held-snapshot age eligibility. Tests must freeze the safety clock explicitly; the CLI exposes no safety-clock override. Future input is refused with exit 2 even with `--force`. Future-dated history beyond the same boundary is ignored for both floor and fingerprint comparison, with the record path and timestamp logged once per unchanged record per process. A changed, missing, or recovered record resets that diagnostic. This automatically recovers poisoned history without deleting files: records are replaced only after a successful push. The policy trusts the local clock, so a backward clock jump beyond the tolerance can temporarily make genuine history unavailable.

Forecast source bytes are read once and core-prepared before waiting for the lock, including schema, status, weather and station-identity validation. Real-publication preflight uses ordinary UTC preparation time without consuming the trusted safety-clock observation. Station JSON is also read and strictly validated before waiting, including the required three-file set whenever `--include-dir` is supplied. Known invalid inputs refuse with exit 2 without attempting lock acquisition; valid inputs can still time out with exit 3. Real publication discards the preflight station snapshot and rereads the directory under the lock. Invalid or unreadable refreshed files, missing required files, and additional files that disappeared since preflight refuse publication without using old bytes. The final forecast, card, file map and fingerprint use the refreshed station documents and a post-wait clock, so a wait cannot freeze the default publication timestamp, card window or expiry decision. Independent stale staging directories can still publish older observations: this refresh fixes shared-staging overlap without adding station timestamp floors. An explicit Python `now` override intentionally freezes preparation time while safety checks still use UTC. Dry runs take precedence over `--no-push`; both use one validated inspection snapshot without locking or advancing history.

`--print` writes and flushes the exact final prepared forecast only after the publication lock has been released and the result is complete, including unchanged, refused and Git-failed outcomes that reached final preparation. Preflight refusals, lock failures and refresh failures print no provisional payload. Unexpected publication exceptions and interrupts emit no payload and retain their original exception. Routine operational logs use stdout by default and stderr under `--print`. Warnings, refusals, failures and helper tracebacks use stderr in both modes. Log routing is scoped to each operation and restored on every exit; later `choose_source()` and `remember_good()` progress and final selection summaries use current stdout rather than a previous publication's stream. Rejected input, configuration/cache problems, push retries, and history/stamp/cleanup warnings use current stderr in either mode. All forecast-publisher diagnostics use best-effort stream I/O. `OSError`s and writes to closed streams do not replace publication outcomes; unrelated programming errors still propagate. A failed stream is not retried during the same operation, and failure tracking resets for the next operation.

Either publisher treats a `None` standard stream as deliberately disabled, including descriptors closed before Python starts. Output to that channel is skipped without changing validation or exit codes. Disabled channels alone do not set the forecast result's `output_failed` flag. This differs from an initialized stream that later fails: those failures are still reported and tracked.

Forecast payload output failures produce a warning when stderr is usable, without replacing the result, exit code or successful receipt. This includes `--dry-run`, `--no-push`, full-disk and other I/O errors: exit 0 describes the publication/inspection outcome and does not guarantee a complete printed artifact. Successful publication is logged before printing, and a blocked payload pipe cannot retain the destination lock. Only standalone script execution repairs failed process-owned stdout/stderr streams before shutdown, including merged pipes; imported `main()`, `run()` and `run_with_receipt()` never redirect, close or replace caller-owned streams. Successful receipts identify the exact forecast bytes, independently of later publications or output failures.

Selected forecast sources and staged station files use strict JSON parsing: bare `NaN`, `Infinity`, and `-Infinity`, overflowing exponents, and integers too large for a finite floating-point representation refuse the run with exit 2 before Git or publication-state updates. This includes source weather values that older publishers could convert to null. Existing nulls remain valid. JSON decoder recursion/depth failures also produce exit-2 refusals; unrelated core programming errors retain tracebacks. Diagnostics identify the input file and parsing cause. The wrapper may select a validated held source instead of rejected incoming input, as described below; direct CLI/`run` calls never consult the hold implicitly.

Finite source values can still overflow during unit conversion. Converted and rounded hourly/daily values and quantiles must remain finite; overflow refuses the run with exit 2 and identifies the product and variable. Staged-file read errors also produce filename-specific exit-2 refusals. Unexpected core transformation or serialization errors retain their tracebacks.

Malformed product arrays, row objects, status/bucket types, truth-semantics maps or their string values, and quantile maps produce exit-2 refusals with field context and row indexes where applicable. Missing/null optional collections retain their empty defaults; other malformed shapes are refused even when empty or falsey.

Core validation also enforces the frontend contract: the exact `America/Los_Angeles` timezone, finite coordinates within geographic bounds, a nonempty dataset fingerprint, string source entries, a nullable string status reason, nonnegative lead hours, nonnegative safe-integer lead days, real `YYYY-MM-DD` dates, minute-precision UTC offsets, and weather ranges after conversion/rounding. Types are checked before defaults; falsey malformed collections and status reasons are refused. Shared source fixtures verify that accepted Python output passes the production frontend schema.

The hourly wrapper calls `choose_source` to validate incoming forecasts through the same strict parsing, transformation, serialization, and private station identity checks as publication. Standalone `transform`/`prepare_forecast` conversions still validate generic coordinates and timezone without reading private configuration. Valid ready input within the future tolerance and at or above the known destination floor is selected and cached. Older or future-dated ready input, valid degraded input, invalid input of either status, and unreadable incoming files consult the held snapshot instead. The hold must be ready, have an offset-bearing issue time within the inclusive six-hour age limit and five-minute future-clock tolerance, and pass full core and private station identity validation. Status, timestamp, age, and the known destination issue-time floor are checked before transforming held rows. Rejected incoming/held inputs and the selected fallback are logged. Without a usable hold, the incoming path is returned: valid degraded input can publish, while invalid input reaches normal refusal. Using a valid hold lets station readings and the card window continue updating without admitting invalid incoming data.

Only a core-valid, station-valid ready snapshot can replace `last-good-forecast.json`, using the exact validated source bytes. Each writer uses its own temporary file beside the cache, preserves an existing snapshot's permission bits, closes it before atomic replacement, and cleans up only its own file. New caches are private (`0600`). Concurrent cache writers follow last-completed-write-wins semantics; there is no timestamp ordering or locking. Cache write failures are logged and do not prevent valid ready input from publishing. Cache admission requires valid private station configuration, matching source identity, and the same future/floor checks, independently of optional card availability and push success. These checks do not order concurrent eligible writers or fix the Path selection/publication reread race. Valid but ineligible incoming forecasts retain their actual status in rejection diagnostics. Wrong-station incoming data consults a valid hold without overwriting it; wrong-station held data is ineligible, allowing valid degraded input to publish. `remember_good` remains available as a compatibility entry point, `choose_source` still returns a path, and publication always revalidates that selected file. Private configuration is loaded once per operation and shared across candidate/held checks. Missing or invalid configuration makes `choose_source` log the configuration problem and return the candidate without reading or changing the cache; `run` then refuses it with exit 2. `remember_good` raises `RefusedError` without writing. Configuration is required for actual publication, `--dry-run`, `--no-push`, and `--print`; a fresh checkout needs the existing LOCATION variables or a separately provisioned private TOML file.

`--force` bypasses deduplication only; it cannot bypass rollback or future-time checks. `--dry-run` and `--no-push` may inspect older or future-dated forecasts without publishing. Dry runs, skipped runs, failed pushes, and `--no-push` leave publication state and the legacy stamp unchanged. `--dry-run` takes precedence over `--no-push` and performs no Git operations. Exit 0 means published (possibly with a card warning) or unchanged output, exit 2 means refused core input or private station configuration (including invalid UTF-8), exit 3 means a Git operation or publication lock failed, and unexpected core errors retain their traceback and exit 1.

## Environment variables

Validated at server startup by `instrumentation.ts` via the zod schema in `lib/environment.ts` — a misconfigured deployment fails immediately rather than on the first request.

| Variable | Required | Description |
| --- | --- | --- |
| `SITE_URL` | No | Public base URL for metadata links, including protocol. Preferred over Vercel system URLs when set. |
| `NEXT_PUBLIC_SITE_URL` | No | Legacy fallback for deployments still configured with the old public site URL variable. Prefer `SITE_URL` for new deployments. |
| `WEATHER_CURRENT_API_URL` | No | Current conditions. Defaults to `current.json` on the `data` branch. |
| `WEATHER_DAILY_API_URL` | No | Daily aggregates. Defaults to `daily.json` on the `data` branch. |
| `WEATHER_HOURLY_API_URL` | No | Hourly aggregates. Defaults to `hourly.json` on the `data` branch. If the URL carries a query string — which every live `aw2sqlite` endpoint does, for `tz` and `q` — a `start_date` parameter is appended, since the live API requires one and the published file does not. |
| `WEATHER_FORECAST_API_URL` | No | Published forecast document. Defaults to `forecast.json` on the `data` branch. |
| `REVALIDATE_SECRET` | Yes | Shared secret required by `GET /api/revalidate`. |

`SITE_URL` and `NEXT_PUBLIC_SITE_URL` must be full URLs, for example `https://example.com`. If neither is set, metadata links use Vercel's `VERCEL_PROJECT_PRODUCTION_URL` or `VERCEL_URL` when available, then fall back to `http://localhost:3000`.

## Development

```bash
pnpm install
pnpm dev
```

`pnpm test` and `pnpm test:coverage` include a live publisher/frontend contract check and require **Python 3.12+**. The executable defaults to `python3` when `PYTHON` is missing or empty; set `PYTHON=/absolute/path/to/python3.13` when the default is older (including macOS system Python). `PYTHON` is an executable path, not a shell command with arguments. The check validates the interpreter before importing publisher code and resolves its paths independently of the invoking directory. CI provisions Python 3.13 before Vitest. Python preparation has a ten-second limit, interpreter preflight has five seconds, and the enclosing test allows 30 seconds.

By default the dev server reads the same published documents production does, so it needs no station API and works offline of the station's network.

To develop against live station data instead, run the logger with its JSON API enabled — note that `aw2sqlite serve` starts the HTTP server **only** when a port is given, either as `--port` or a `port` key in `aw2sqlite.toml`:

```bash
aw2sqlite serve --port 8080
```

then point the variables at it, keeping the `tz` and `q` query strings (`start_date` is appended for you):

```bash
export WEATHER_CURRENT_API_URL="http://localhost:8080/"
export WEATHER_DAILY_API_URL="http://localhost:8080/daily?tz=America/Los_Angeles&q=min_outTemp&q=avg_outTemp&q=max_outTemp&q=min_outHumi&q=avg_outHumi&q=max_outHumi&q=max_gustspeed&q=min_avgwind&q=max_avgwind&q=avg_avgwind&q=avg_rainofhourly&q=min_uvi&q=avg_uvi&q=max_uvi&q=min_solarrad&q=avg_solarrad&q=max_solarrad"
export WEATHER_HOURLY_API_URL="${WEATHER_DAILY_API_URL/\/daily/\/hourly}"
```

## Scripts

| Script | Description |
| --- | --- |
| `pnpm dev` | Start the dev server. |
| `pnpm build` / `pnpm start` | Production build / serve. |
| `pnpm test` | Run the [Vitest](https://vitest.dev) suite. |
| `pnpm test:watch` | Run tests in watch mode. |
| `pnpm test:coverage` | Run tests with V8 coverage. |
| `pnpm typecheck` | TypeScript type-check (`tsc --noEmit`). |
| `pnpm lint` | [oxlint](https://oxc.rs/docs/guide/usage/linter) checks + [oxfmt](https://oxc.rs/docs/guide/usage/formatter) format check. |
| `pnpm lf` | oxlint autofix, then oxfmt. |
| `pnpm format` | Rewrite files with oxfmt. |

## On-demand revalidation

To refresh the cached page immediately (outside the hourly cron):

```bash
curl "https://your-app.vercel.app/api/revalidate?secret=YOUR_SECRET"
```

Returns `200` with a timestamp on success, `401` for a missing or incorrect secret.


## Exact publication receipts (publisher 2.3)

Python callers may use `run_with_receipt(...)` with the same keyword options as
`run(...)`. `run` still returns the original integer exit code. The new API
returns an immutable `PublicationResult(exit_code, outcome, receipt, output_failed=False)`; outcomes
are `pushed`, `unchanged`, `dry-run`, `built-only`, `refused` and `failed`.
Unexpected programming errors retain their existing exception/traceback behavior.

The defaulted `output_failed` flag is true if payload or diagnostic output failed during that call, including when the fallback warning could not be written; deliberately disabled channels are excluded. Existing three-argument construction remains valid. This flag is local API information, not part of receipt schema 1, published documents or fingerprints. Library callers own stream recovery: failed buffered bytes can remain pending and must not be blindly reused or left for shutdown flushing. Callers that need exact publication bytes can keep `print_payload=False` and write the receipt's `forecast_bytes` themselves. `run()` and imported `main()` retain integer exit codes; use `run_with_receipt()` when machine-readable output status is needed. `sys.exit(main(...))` does not opt into standalone stream cleanup; invoke the standalone script when the publisher should own process shutdown.

Only an acknowledged successful explicit-commit push returns a receipt. Its
`to_dict()` produces receipt schema 1: full commit SHA, base64 exact forecast
bytes and their SHA-256, SHA-256 of the source bytes read once, issuance and
publication timestamps, remote/branch, publisher version and public schema
version. Public forecast schema remains 2, with hoisted top-level temperature
truth semantics. A later force-push cannot change the returned identity. Shared receipt fixtures
are generated with production transformation and Git commit construction; tests
compare their exact commit bytes and IDs with fixed Git identity timestamps,
including the publisher version in the commit message.

Unchanged output, dry runs, build-only runs and failed/refused publication return
no receipt. Consumers may reuse independently verified original local evidence;
they must not turn an unchanged outcome or a later branch readback into a new
successful-push receipt. Receipt transport is private local data and has no
signing or protection against the same operator rewriting all artifacts.

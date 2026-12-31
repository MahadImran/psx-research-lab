# PSX Research Lab — Data Contract

**Canonical Market Timezone:** `Asia/Karachi` (PKT: UTC+5, no DST)
**System Audit Timezone:** `UTC` (ISO 8601)
**Data Provenance:** Recorded for every observation (`source`, `fetched_at_utc`, `source_timestamp`, `trading_date_pkt`, `payload_sha256`)
**Storage Architecture:** Dual-Repository (Public App / Private Data Archive)

---

## 1. Primary Upstream Source: `dps.psx.com.pk` (`psx-dps`)

Vendored adapter pin: `umairsandhu/psx-dps` commit `02001d8b744aeabe284513cd6a9898d7f7189561` (MIT).

### Authentication & Header Enforcement
- **Dynamic Session Token:** Extracted from `https://dps.psx.com.pk/` (`window.__ps._k`) via `PSXTokenProvider` when session token enforcement applies. Every token refresh and upstream probe/retry reserves from the shared 250-request/24h budget.
- **Request Headers (`psx-dps` transport):**
  - `X-Requested-With: XMLHttpRequest`
  - `Referer: https://dps.psx.com.pk/`
  - `Accept-Encoding: gzip, deflate`
  - `X-Req-Id: <_k token>` (when provided by `PSXTokenProvider`)

### Endpoint Shapes & Observed Coverage Caveats
1. **Whole-Market Board Snapshot (`/market-watch`):**
   - **Format:** Server-rendered **HTML table fragment**, parsed by `TableParser` / `table_records()` into row objects (`dict` records with keys such as `symbol`, `sector`, `listed`, `ldcp`, `open`, `high`, `low`, `current`/`close`, `change`, `percentChange`, `volume`; `Client.snapshot()` coerces numeric fields and wraps rows in `{"captured_at", "session", "rows"}`).
   - **Scope:** Actively trading subset of listed symbols (e.g., `500` rows observed in M1-01 hosted probe Run `41696589374`; row count varies by session activity).
   - **Fallback:** If `/market-watch` returns `404`, `PSXDPSAdapter.get_snapshot()` falls back to `/indices/ALLSHR`, which omits `open`, `high`, `low`, and `ldcp` and preserves `None` for unparseable fields (never substituting `0.0`).
2. **Historical EOD Timeseries (`/timeseries/eod/<SYMBOL>`):**
   - **Format:** JSON `{"status": 1, "data": [[epoch, close, volume, open], ...]}` normalized by `psx-dps` `eod()` to `[{date, open, close, volume}]`.
   - **Scope:** Up to ~5 years of daily bars where available (e.g., `1,240` bars for `OGDC` and `1,223` for `ENGRO` observed in M1-01 probe; varies by listing history).
   - **High/Low Nullability:** `psx-dps` `/timeseries/eod/` responses **lack `high` and `low` fields**. These are stored as `NULL` (`GRADE_B`) in `daily_bars` and are never fabricated.
3. **Intraday Tick Observations (`/timeseries/int/<SYMBOL>`):**
   - **Format:** JSON `{"status": 1, "data": [[epoch, price, volume], ...]}` normalized to `[{time, price, volume}]` (e.g., `1,891` ticks observed for `OGDC` in M1-01 off-session probe; no per-tick turnover field).
   - **Sequence Preservation:** Monotonic `sequenceId` preserves legitimate identical price/volume ticks.
   - **Off-Session Semantics:** PSX returns current-session ticks while trading is open and **prior-session ticks during off-session** (pre-open, prayer break, post-close, weekends, holidays). Off-session responses MUST be labeled `OFF_SESSION_PRIOR_DATA`, never live active-session data.
4. **Market-wide EOD Settlement by Date (`POST /historical`):**
   - **Format:** Request `POST /historical` with form body `{"date": "YYYY-MM-DD"}` returns an **HTML table fragment** parsed via `table_records()`.
   - **Status:** Exposed by `PSXDPSAdapter.get_historical_date()`; multi-date coverage and settlement parity verification remain deferred to `M1-04`.
5. **Indices (`/indices`):**
   - **Format:** HTML table fragment parsed to objects (`18` index rows observed in M1-01 probe). Auxiliary rows may omit or zero `High`/`Low` strings.
6. **Ticker Aliases & Coverage Gaps:**
   - `ENGRO` restructured into `ENGROH` and `EFERT`. `TICKER_ALIASES` maps `ENGRO` -> `ENGROH`.
   - Point-in-time index constituents and delisted historical securities are **not** provided by `psx-dps`. Secondary `psxdata` and historical seed `PSXpert` remain unimplemented/quarantined pending license/provenance audit.

---

## 2. Market Calendar, Overrides, Timestamp Validity & Session Labeling

Implemented in `services/collector/src/collector/calendar.py` (`MarketCalendar` and module helpers).

### Canonical Karachi Dates (`Asia/Karachi`, UTC+5)
- `to_pkt(dt, assume_utc=False)`: Converts timezone-aware datetimes to `Asia/Karachi`; rejects naive datetimes (`ValueError`) unless `assume_utc=True` is explicitly passed.
- `trading_date_pkt(dt=None, assume_utc=False) -> str`: Derives `YYYY-MM-DD` in `Asia/Karachi` (so e.g. `2026-11-02T20:00:00Z` maps to `2026-11-03` PKT).

### Default Market Sessions & Post-Close EOD Settlement Window
- **Monday – Thursday:**
  - `PRE_OPEN`: before `09:15` PKT (closed)
  - `REGULAR_SESSION`: `09:15 – 15:30` PKT (open)
  - `POST_CLOSE`: after `15:30` PKT (closed; **EOD settlement reconciliation window** runs `15:30 – 18:00` PKT, 150 minutes post-close)
- **Friday (Split):**
  - `PRE_OPEN`: before `09:15` PKT (closed)
  - `FRIDAY_SESSION_1`: `09:15 – 12:00` PKT (open)
  - `FRIDAY_PRAYER_BREAK`: `12:00 – 14:30` PKT (closed)
  - `FRIDAY_SESSION_2`: `14:30 – 16:30` PKT (open)
  - `POST_CLOSE`: after `16:30` PKT (closed; **EOD settlement reconciliation window** runs `16:30 – 19:00` PKT, 150 minutes post-close)
- **Weekends & Holidays:** `CLOSED_WEEKEND` (Sat–Sun) and `CLOSED_HOLIDAY` (`PSX_HOLIDAYS_2026` plus dynamic overrides).

### Data-Driven Holiday & Ramadan Overrides
Overrides are loaded dynamically via an explicit `overrides` dictionary or environment variables `PSX_CALENDAR_OVERRIDES_FILE` / `PSX_CALENDAR_OVERRIDES_JSON` (no hardcoded lunar dates):
- `add_holidays`: List of `YYYY-MM-DD` strings or `{YYYY-MM-DD: reason}` map for lunar/emergency closures.
- `remove_holidays`: List of `YYYY-MM-DD` strings to remove shifted/tentative base holidays (conflicting add+remove on the same date fails loudly).
- `ramadan_windows`: List of date ranges (`{"start": "YYYY-MM-DD", "end": "YYYY-MM-DD", ...}` or `["YYYY-MM-DD", "YYYY-MM-DD"]`) with optional `mon_thu`, `friday_session_1`, `friday_session_2`, and `eod_grace_minutes` (default `150`).
  - Default Ramadan schedule when hours are omitted: Mon–Thu `09:00–13:30` PKT (EOD window `13:30–16:00`), Friday Session 1 `09:00–12:00` PKT, Prayer Break `12:00–14:00` PKT, Session 2 `14:00–15:00` PKT (EOD window `15:00–17:30`).
- `MarketCalendar.get_session_metadata(...)` exposes `is_ramadan`, `override_applied`, `override_details`, `in_eod_window`, and the active day's schedule.

### UTC Source/Fetch Timestamp Validity (`evaluate_timestamp_validity`)
Validates `fetched_at_utc`, optional `source_timestamp`, and `now_utc` (default `max_future_skew_seconds=60`, `stale_after_seconds=7200`):
- `INVALID_TIMESTAMP`: Unparseable, empty, bare date without time, or naive timestamp (when `allow_naive_utc=False`).
- `FUTURE_TIMESTAMP`: `fetched_at_utc > now_utc + skew` or `source_timestamp > fetched_at_utc + skew` (or `now_utc + skew`).
- `NO_DATA`: Valid timestamps when `record_count == 0`.
- `STALE`: Age (`max(fetch_age, source_age)`) exceeds `stale_after_seconds`.
- `VALID_FRESH`: Valid, non-future timestamps within freshness bounds.

### Off-Session Intraday & Closed/No-Data Labeling (`classify_session_response` / `label_intraday_response`)
Combines Karachi session state, timestamp validity, and `record_count`:
- `LIVE_SESSION_DATA`: Market open, `record_count > 0`, and fresh valid timestamps.
- `OFF_SESSION_PRIOR_DATA`: Market closed (`PRE_OPEN`, `FRIDAY_PRAYER_BREAK`, `POST_CLOSE`, `CLOSED_WEEKEND`, `CLOSED_HOLIDAY`) and `record_count > 0` — explicitly flagged `is_live_session_data = False`, `is_off_session_data = True` as prior/cached session data.
- `NO_DATA_MARKET_CLOSED`: Market closed and `record_count == 0`.
- `NO_DATA_MARKET_OPEN`: Market open and `record_count == 0`.
- `STALE_DATA`: Market open, `record_count > 0`, and age exceeds `stale_after_seconds`.
- `FUTURE_TIMESTAMP` / `INVALID_TIMESTAMP`: Propagated immediately when timestamp checks fail.

---

## 3. Daily Bar Contract (`daily_bars`)
- **Identity:** `(source, symbol, trading_date, revision)`
- **Open / Close / Volume:** Finite, positive prices (`open > 0`, `close > 0`) and finite non-negative `volume >= 0` (booleans, `NaN`, and `±Inf` rejected).
- **Revisioning:** Revisions increment from `0`. Only the latest accepted revision has `is_active = 1`.
- **Settlement Discrepancies:** When post-close settlement prices from `POST /historical` adjust preliminary intraday quotes, a new revision (`revision = 1`) is created with an audit trail in `discrepancies`.
- **Data Quality Grades:**
  - `GRADE_A`: Complete OHLCV bars satisfying strict single- and dual-sided geometric invariants.
  - `GRADE_B`: Valid price bars with nullable `high`/`low` (e.g., `/timeseries/eod/` or benchmark indices).
  - `GRADE_C`: Volume-only or synthetic baseline records.
  - `QUARANTINE`: Isolated defective records.

---

## 4. Exact Raw Bytes Archival

- **Capture boundary.** The DPS transport retains the successful HTTP body after HTTP framing and supported content encodings (`gzip`, `deflate`) are removed, before UTF-8 decoding or parsing. The adapter exposes those bytes in `UpstreamResponse.raw_bytes` and the HTTP content type when available. Offline fixtures expose exact file bytes before filtering. Text-only cache hits and parsed-only mocks leave `raw_bytes` unset. Their `raw_sha256` field retains its legacy parsed-data digest for compatibility. Exact-byte consumers check `raw_bytes is not None` before using that field as a source-body digest.
- **Staged objects.** Call `DurableArchiveManager.stage_locally(..., raw_bytes=response.raw_bytes, semantic_sha256=response.semantic_sha256, metadata=metadata)` to stage an exact response and collect the digest fields below in a caller-provided dictionary. Exact objects use `raw/YYYY/MM/DD/{source}_{endpoint}_{raw_sha256}.raw.gz`. Decompressing the object yields the input byte sequence, including its whitespace, newlines and original character bytes. Repeated staging of the same body for the same source, endpoint and date uses the same path. Readback verifies the uncompressed digest against the exact object's path and compares the returned gzip bytes with the bytes submitted for commit. The GitHub blob SHA serves as the Contents API version identifier.
- **Digests for each observation.**
  - `raw_sha256` hashes the exact pre-parser body bytes. For legacy staging the metadata value is `null`.
  - `semantic_sha256` hashes the UTF-8 encoding of the normalized adapter data as sorted-key JSON. Array order is preserved. PSX snapshots hash their rows so the locally generated capture time and session are excluded. This digest identifies adapter output before downstream validation.
  - `compressed_sha256` hashes the gzip file bytes stored in the private archive.
- **Provenance.** The private archive manifest should record the digests alongside `source`, `endpoint`, `fetched_at_utc`, `source_timestamp` when available, `trading_date_pkt`, HTTP `status_code` and `content_type` when available. Archive market-data responses through authorized private storage. Session-token responses, request headers and credentials stay outside the archive. Parse failures continue through the source error or quarantine path.
- **Legacy compatibility.** Four-argument staging calls still serialize parsed data to `raw/YYYY/MM/DD/{source}_{endpoint}_{timestamp}_{hash8}.json.gz`. Their returned digest covers the serialized JSON. Existing `.json.gz` artifacts and the pipeline's current staging calls use this legacy format. Exact-body publication and persistence of the per-observation hashes require the caller to pass the captured bytes and record the resulting metadata.
- **Storage Projections (Provisional Estimates Pending M3 Measurement):**
  - Actual daily and annual repository growth depends on collection cadence, active symbol counts, and raw payload sizes; target RPO is 1 trading day (nightly immutable archive commit) and target RTO is < 15 minutes (shallow clone + D1 rehydration, to be empirically measured in M2-10/M3-07).
  - Mitigation for multi-year growth: annual archive releases (`git bundle` or release tarballs) while keeping a rolling active window in the working tree.

---

## 5. Cumulative Integrity Manifest Contract (`manifests/YYYY-MM-DD.json`)
```json
{
  "manifestVersion": "1.0.0",
  "tradingDate": "2026-11-02",
  "generatedAtUtc": "2026-11-02T04:00:28Z",
  "verifiedArchiveFiles": [
    "raw/2026/11/02/dps_index_summary_gha-41386016819.json.gz",
    "raw/2026/11/02/dps_snapshot_gha-41386016819.json.gz"
  ],
  "cycles": [
    {
      "runId": "gha-41386016819",
      "timestamp": "2026-11-02T04:00:28Z",
      "recordCount": 1,
      "sha256": "6d50694ec3269d0d8cb30bfd30a47f02ea26871a9bf28151f11e9f131a4cbb79"
    }
  ]
}
```

---

## 6. Quarantine & Geometry Criteria
A record is quarantined (`is_quarantined = 1`, `quarantine_reason = '...'`, `dataGrade = 'QUARANTINE'`) if:
1. `close <= 0` or `open <= 0` or `volume < 0`
2. `high` and `low` are non-null and `high < low`
3. Geometric candle violation (including single-sided `high` or `low`): `high < max(open, close)` or `low > min(open, close)`
4. Numeric fields contain `NaN`, `±Inf`, booleans, or non-numeric tokens
5. Missing/invalid symbol or invalid `YYYY-MM-DD` calendar date / ISO-8601 timestamp format

---

## 7. Versioned D1 Migrations & Single-Authority Shared Coordination Cutover (M3-02)

### Versioned Schema Migrations (`apps/api/migrations/`)
- `0001_initial_schema.sql`: Canonical foundation schema matching M2-12 (`sources`, `symbols`, `raw_ingestions`, `data_publications`, `daily_bars`, `snapshots`, `snapshot_observations`, `intraday_ticks`, `index_history`, `upstream_budget`, `source_cooldowns`, `collector_leases`, `quota_days`, `quota_visitors`, `experiments`, `health_logs`, `seen_nonces`).
- `0002_coordination_cutover.sql`: Adds `schema_migrations`, singleton `coordination_state` (`id = 1`), `upstream_request_history` (exact rolling 24h ledger indexed by `requested_at_ms`), `coordination_hashes`, `coordination_pending_cycles`, and immutable `coordination_cutover_log`.
- `apps/api/src/db/migrations.ts` executes migrations strictly in version order, records SHA-256 checksums, and fails closed if any previously applied migration checksum changes.

### Protected Coordination Endpoints (`/v1/admin/coord/*`)
All endpoints enforce the exact same fail-closed auth stack as `/v1/admin/ingest`: Cloudflare Access service token, `INGEST_HMAC_SECRET` (>= 32 chars), D1 binding required, strict JSON Content-Type & 1 MiB body limit, HMAC v2 canonical signing (`METHOD\nPATH\nTIMESTAMP\nNONCE\nBODY_SHA256`), header-to-envelope binding, and durable D1 `seen_nonces` replay protection:
- `POST /v1/admin/coord/state`: Authoritative snapshot (`authorityMode`, `lease`, `leaseEpoch`, `cooldownUntilUtc`, active rolling 24h `history`, `snapshotHashes`, `semanticHashes`, `pendingCycles`).
- `POST /v1/admin/coord/lease/acquire`: Atomic fenced lease acquisition with monotonic `lease_epoch` increment (requires `authority_mode = 'D1_ACTIVE'`). Prunes expired history (`>24h`) only when acquisition succeeds.
- `POST /v1/admin/coord/lease/renew`: Fenced renewal requiring matching owner, `lease_epoch`, unexpired integer `lease_expires_at_ms`, and `D1_ACTIVE`.
- `POST /v1/admin/coord/lease/release`: Fenced release clearing lease only when owner and epoch match; never clobbers a competitor or lowers `lease_epoch`.
- `POST /v1/admin/coord/budget/reserve`: Single atomic `INSERT ... SELECT ... WHERE` enforcing `D1_ACTIVE`, `circuit_breaker_tripped = 0`, expired cooldown (`cooldown_until_ms <= now`), matching owner/epoch/unexpired lease, and rolling 24h count `< daily_limit`. Returns idempotent success for duplicate `(requestId, runnerId, endpoint)`.
- `POST /v1/admin/coord/cooldown`: Monotonic cooldown merge (`max(existing, incoming)` in UTC milliseconds) and optional circuit breaker trip.
- `POST /v1/admin/coord/hashes`: Updates `SNAPSHOT`/`SEMANTIC` hashes and pending recovery cycles (requires `D1_ACTIVE`).
- `POST /v1/admin/coord/cutover`: Audited state-machine transitions (`freeze` -> `import` -> `activate`, plus `rollback` from `FROZEN_FOR_CUTOVER`/`D1_ACTIVE` -> `ROLLED_BACK`).

### Controlled Cutover & Anti-Split-Authority Invariants
1. **No split authority:** Collectors select exactly one backend (`PSX_COORDINATION_BACKEND=github` or `d1`). In `d1` mode, missing credentials or transport failures fail closed (`RemoteStateError`) and **never** fall back to GitHub or local state.
2. **No fresh budget reset:** `cutover import` preserves exact active rolling 24h request entries (deduped by `request_key`), rejects downgrades that omit active D1 entries (unless `allowMerge: true`), enforces `mergedCount <= daily_limit`, merges `cooldown_until` monotonically, and floors `lease_epoch = max(existing, imported)`.
3. **Activation gate:** `cutover activate` requires `FROZEN_FOR_CUTOVER` and a recorded `IMPORT` audit entry for the same `cutoverId`.
4. **Safe rollback:** `cutover rollback` sets `authority_mode = 'ROLLED_BACK'` (stopping all D1 leases/reservations) and returns the complete `exportState` (active 24h history, monotonic `lease_epoch`, `cooldown_until`, hashes, pending cycles) without losing counts.

### Hosted cutover procedure

Use the reviewed M3-02 workflow on the dedicated operations refs. It runs on a standard GitHub-hosted Linux runner and calls the existing cutover logic through the authenticated Cloudflare D1 control plane. Worker deployment and Access verification belong to M3-03.

1. Push the reviewed commit to `autodev/m3-02-cutover-rehearsal`. Confirm the hosted run verifies the Free account, project database migration ledger, and transactional cutover, stale-epoch rejection, and rollback on a disposable D1 seeded with synthetic records.
2. Disable and drain the Scheduled PSX Collector, Live PSX Bounded Probe, and Bounded Durable Archive Verification workflows. Leave all collection off through the protected route acceptance and configuration of callers for D1. The archived-state lease fence covers legacy coordinators. The probe has an independent local budget and requires its own workflow disablement.
3. Push the same reviewed commit to `autodev/m3-02-cutover-activate`. The job checks the rehearsal at that exact SHA, the disabled and drained workflows, and the private archive identity. It writes and verifies a fenced lease with a higher epoch using GitHub's blob-SHA compare-and-set. It then transfers the source request history, cooldown, epoch and recovery metadata into D1, verifies parity before and after activation, and rechecks the legacy fence. The private archive Git history retains the source blob.
4. If the job stops after fencing, keep collection disabled and inspect the D1 mode and private blob before any retry. Rerun the same trusted activation job after resolving a recoverable provider interruption. To reverse the cutover, drain the collectors and push the reviewed commit to `autodev/m3-02-cutover-rollback`. The job stops D1 authority, checks the export against the fenced source, and restores GitHub authority via a verified compare-and-set. It leaves dispatch disabled for a separate readiness check.

The application import uses the lease's own epoch. A retry can carry the same epoch only for an identical lease. Imports that would give an older or different owner an existing fencing epoch fail the guarded transaction and leave history and recovery records intact.

---

## 8. Versioned Publication, KV Cache & Bounded Reader APIs (M3-04)

- **Authoritative store vs cache:** D1 (`data_publications`, `daily_bars`, `snapshots`, `snapshot_observations`, `index_history`, `symbols`) is the sole authoritative store for accepted market data and coordination state. KV holds only best-effort non-authoritative cache copies (`latest_manifest`, `manifest:v<publishVersion>`, `last_ingest_utc`) written after D1 commit; KV read/write failures never break ingestion or mask a newer D1 publication.
- **Live health & status:** `GET /v1/health` and `GET /v1/data/status` query `coordination_state`, rolling 24h `upstream_request_history`, and the latest `data_publications` row directly from D1 (no hardcoded request counts or market status strings). `marketStatus` uses Karachi time (`UTC+5`): `OPEN`, `CLOSED`, `PRE_OPEN`, `BREAK`, or `UNKNOWN`.
- **Versioned manifest lookup:** `GET /v1/data/manifest` accepts optional `?version=<publishVersion>` (positive integer primary-key read) and returns `authority: "d1"`, `publishVersion`, `activeDataVersion`, `payloadSha256`, `contentSha256`, `archivePath`, `verifiedArchiveFiles`, `fileHashes`, and `fileMetadata` when present.
- **Bounded reader APIs (human `browser`/`admin` roles only):**
  - `GET /v1/symbols`: optional `isIndex=true|false`, `limit` (default `500`, max `1000`).
  - `GET /v1/market/latest`: includes `ingestionId` and `rawSha256`; `?observations=true` returns rows ordered by `symbol ASC` with `limit` capped at `2000`.
  - `GET /v1/stocks/:ticker/history`: validates ticker format and `YYYY-MM-DD` `from`/`to` dates (`from <= to`), `limit` (default `500`, max `2000`).
  - `GET /v1/indices`: latest active revision per index code, `limit` (default/max `200`).
  - `GET /v1/indices/:code`: validates code format; includes `payload_sha256` and `ingestion_id`.
- **Collector workflow:** `.github/workflows/collector.yml` runs with `PSX_COORDINATION_BACKEND=d1` and `API_BASE_URL=https://${STAGING_HOSTNAME}` (when `vars.STAGING_HOSTNAME` is configured). Unattended `schedule:` triggers remain disabled until `M3-08`.

## 9. Bounded official settlement backfill (M3-05)

`Official Settlement Archive Backfill` is a manual workflow for completed Karachi dates. All modes require an opaque reference to verified private PSX use rights (`PSX_BACKFILL_RIGHTS_REF`) and its inclusive date limits (`PSX_BACKFILL_AUTHORIZED_FROM` and `PSX_BACKFILL_AUTHORIZED_TO`). The reference records the owner's confirmation of written permission. Keep the approval and all raw data outside the public repository and workflow logs.

| Mode | Scope | Result |
| --- | --- | --- |
| `audit` | Up to seven calendar dates, with three archive objects per date, 1 MiB per stored object or manifest, and 4 MiB per expanded body | Date-level coverage, quality and conflict counts, candidate batch IDs, and projected cost. Uses the private archive with zero market requests. |
| `collect` | One completed open-calendar date with missing settlement coverage, under the shared D1 collector lease and cooldown | One bounded capture from the official PSX origin after date-specific permission and capacity checks. Raw archive and cumulative manifest readback precede publication. |
| `publish` | One completed date with an independently audited settlement | Protected historical D1 publication, active-row count and explicit versioned manifest readback. Uses the archived body with zero market requests. |

An archive gap means the sampled private archive lacks a usable datewise settlement. A calendar closure, missing settlement object, unverified file metadata, unresolved revision, partial row coverage, and verified settlement each have separate outcomes. The audit requires an exact PSX body, a cycle bound to the date and source, and matching raw and compressed digests. The audit excludes parsed-only files and symbol-specific EOD series from datewise settlement. Historical ticker symbols retain their archived form, since retroactively applying a current alias can join unrelated series.

Identical rows collapse within an object. Conflicting rows or competing normalized archive revisions block the candidate until adjudication. Invalid rows remain in original archive evidence and are counted in the audit. Null highs or lows retain their quality grade. Each candidate has a reproducible `history-v1-` batch ID and initial row revisions of zero. The authenticated, signed ingest path reserves that batch namespace for eligible official settlements. It rejects the entire batch if a candidate conflicts with an active official row. A retry of an accepted batch returns the original version.

For `collect`, explicitly select the same completed date for both inputs. `PSX_BACKFILL_COLLECTION_RIGHTS_REF` must cover automated collection and private retention. The runner measures the private archive's full Git object store and passes the size and timestamp to the collector. The measurement must be less than 30 minutes old. The job reserves 2 MiB against the 600 MiB optional-ingestion threshold and limits itself to 12 reservations while leaving 50 requests for ongoing collection in the existing 250-per-24-hour D1 budget. Token retrieval, data requests and any reconnect account against the shared authority. The bounded data request uses the official host with one HTTP attempt and a body limit. A private coordination entry precedes the raw write. If raw readback succeeded but manifest creation failed, the same date resumes from exact archived bytes. Other pending publication work takes precedence. A journal whose object is missing stays pending if the source returns no settlement or competing archive evidence appears. Reconcile the recorded object and the cumulative manifest before clearing that marker.

Before capture or publication, the runner verifies D1 account row usage and available project and account storage. One job reserves 20,000 writes, 100,000 reads and 3 MB of D1 storage. The audit separately estimates 16 writes and 2,048 bytes per eligible row, plus 100 writes and 8,192 bytes per date. See the [Cloudflare D1 limits](https://developers.cloudflare.com/d1/platform/limits/) and [row accounting](https://developers.cloudflare.com/d1/platform/pricing/).

Publication holds the existing D1 collector lease. The collector reuses the Access service identity and signed D1 coordination state endpoint for readback. It checks historical publication support and the live publication fingerprint before submitting data. The batch readback verifies the active-row count and matches the versioned manifest to the archived settlement. Health, status, the default manifest and the KV freshness keys continue to track live collection. Historical versions remain individually addressable, and activated bars are available to authenticated stock-history readers.

The staging verification ref `autodev/m3-05-staging-verify` is reserved for a reviewed M3-05 rollout. Set `PSX_BACKFILL_APPROVED_CAPTURE_DATE` to one completed date, then push only the independently reviewed commit to that ref. The workflow runs the existing Access-gated private deployment, verifies protection, requires an existing verified archive candidate, and checks publication and replay. Use manual capture separately to fill a new archive gap. Remove the date variable after the bounded run. The main-branch workflow also supports standalone manual audit, capture and publication.

The importer covers official unadjusted daily settlement. Current index snapshots do not establish historical index return series or point-in-time membership. Keep index series, corporate actions, adjusted prices and total returns unavailable until separately verified. See the [source rights and coverage audit](DATA_QUALITY_AUDIT.md#m3-05-history-source-rights-and-coverage).

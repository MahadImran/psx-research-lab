# PSX Research Lab — Data Quality Audit & Source Specification

**Status:** M1-01 Reconciled — Accepted by Lead
**Date:** 2026-12-30 (Reconciled from 2026-11-03 historical baseline)
**Target:** Pakistan Stock Exchange (PSX) Data Ingestion & Storage Pipeline

---

## 1. Upstream Data Sources & Format Reality

PSX Research Lab interfaces with upstream PSX data interfaces to extract historical and intraday market observations. Under `M1-01`, **only `psx-dps` (`PSXDPSAdapter`) is implemented for live PSX collection**, alongside `FixtureAdapter` for synthetic offline testing.

### 1.1 Source Inventory & Implementation Status

| Source / Adapter | Upstream / Origin | License & Pin | Implementation Status | Data Granularity & Limits |
| :--- | :--- | :--- | :--- | :--- |
| **`psx-dps` (`PSXDPSAdapter`)** | `dps.psx.com.pk` (`github.com/umairsandhu/psx-dps`) | **MIT** — pinned at `02001d8b744aeabe284513cd6a9898d7f7189561` | **Implemented (Sole Live Adapter)** | Symbols, whole-market snapshot (`/market-watch`, `ALLSHR` fallback), EOD (`open`, `close`, `volume`, no `high`/`low`), current-session intraday ticks, indices; bounded by `1.0s` min interval and `250/24h` fuse |
| **`psxdata`** | `github.com/psxdata/psxdata` | Unaudited | **Unimplemented / Unaudited Secondary Candidate** | Not implemented in `services/collector`; requires independent access, license, and parser audit before any integration |
| **`PSXpert`** | `github.com/MuHamzaSheikh/PSXpert` | Unaudited | **Quarantined / Unaudited Historical Seed** | Not implemented or ingested; quarantined until file licensing, provenance, completeness, nullability, and adjustment audits pass |
| **`FixtureAdapter`** | `data/fixtures/*.json` | Repo-local synthetic | **Implemented (Synthetic Offline-Only)** | Deterministic offline test fixtures (`symbols`, `snapshot`, `eod_bars`, `indices`, `intraday_ticks`) + 429/503/malformed fault injection; never treated as live market data |

---

## 2. PSX Data Schema Realities & Nullability Rules

A critical finding of our empirical source audit is that **upstream PSX feeds exhibit distinct payload structures across different endpoints and session timings**.

### 2.1 Index Summary Table (`/indices` HTML Table Fragment)
- **Observed Behavior:** Upstream HTML table fragments for benchmark indices (`KSE100`, `KSE30`, `KMI30`, `ALLSHR`, etc.) provide High, Low, Current, and Change fields as formatted strings. However, secondary index rows and auxiliary feeds can intermittently omit or zero intraday High and Low values.
- **Sanitized Schema Example (Historical Runner Job ID `125086927135`, Timestamp `2026-11-02T04:00:28.190Z` — raw price values redacted):**
  ```json
  {
    "Index": "<str: index_code (e.g. KSE100)>",
    "High": "<numeric_str | null>",
    "Low": "<numeric_str | null>",
    "Current": "<numeric_str>",
    "Change": "<numeric_str>",
    "% Change": "<numeric_str>"
  }
  ```
- **Architectural Decision:** To ensure resilience against auxiliary index feeds where High and Low are not published, schema definitions in `packages/shared/src/schemas/market.ts` and `QuarantineAuditor` treat `high` and `low` as `Optional[float]` (`dataGrade: GRADE_B`). When High and Low are provided, geometric invariants are strictly enforced. In `PSXDPSAdapter.get_snapshot()` `ALLSHR` fallback, unparseable `CURRENT`, `CHANGE`, and `VOLUME` strings resolve to `None` (never silently substituted with `0.0` or `0`), allowing `QuarantineAuditor` to isolate malformed records.

### 2.2 Whole-Market Equity Snapshot (`/market-watch`)
- **Observed Behavior:** The PSX DPS whole-market equity watch endpoint yields ~**500 active symbols** in an active/settled board snapshot with OHLCV parameters (Open, High, Low, Current/Close, Volume), whereas `symbols()` yields a broader directory (e.g. **771 non-debt symbols** observed in Run `41696589374`).
- **Geometric Invariants Enforced (`GRADE_A`):**
  $$\text{High} \ge \max(\text{Open}, \text{Close})$$
  $$\text{Low} \le \min(\text{Open}, \text{Close})$$
  $$\text{High} \ge \text{Low}$$
  $$\text{Volume} \ge 0$$
  $$\text{Close} > 0 \quad \text{and} \quad \text{Open} > 0$$

### 2.3 Historical Bounded Probe Evidence (Hosted vs Local)

1. **Validated Historical Hosted Probe — GitHub Actions Run `41696589374`:**
   - **Commit (`headSha`):** `3457d79ad3b93a3a34e67ee034e5c83518d1a501`
   - **Timestamp:** `2026-11-03T18:43:56Z` (`23:43:56 PKT`, off-session)
   - **Outcome:** 6 endpoints succeeded: `symbols` (`771`), `snapshot` (`500`), `eod_ogdc` (`1240`), `eod_engro` (`1223`, via `ENGRO -> ENGROH` alias), `indices` (`18`), `intraday_ogdc` (`1891`).
   - **Scope Caveat:** Executed off-session; proves endpoint reachability and schema shapes at that timestamp, not active mid-session intraday turnover or unprobed endpoints (`history_by_date`, `index_constituents` history).
2. **Local Metadata Artifact (`probe-output/probe_result.json`):**
   - **Timestamp:** `2026-11-03T18:40:51.384054+00:00` (distinct earlier local live run, `adapter: psx-dps`, `requests_executed: 6`, `budget_used_24h: 64`, `budget_remaining_24h: 186`).
   - **Distinction:** `probe-output/probe_result.json` (`18:40:51Z`) is the earlier local probe run with local cache/warm transport timing; Run `41696589374` (`18:43:56Z`) is the separate GitHub-hosted runner execution. Current `probe.py` tracks `source_classification` (`actual_upstream` vs `is_cached` vs `fixture-offline`) and `upstream_requests_delta` per call, and offline probes run with an isolated temporary budget state directory so `~/.psx_budget_state.json` is never mutated.

---

## 3. Data Quality Classification System

To guarantee that downstream backtesting and analytics engines never consume corrupted records while preserving valid index observations, we introduced a 4-tier Data Quality Grade:

```mermaid
flowchart TD
    Raw[Raw Upstream Record] --> Parse[HTML / JSON Parser]
    Parse --> Sanitize[Sanitize Types & Strip Formatting]
    Sanitize --> QA{Quarantine Auditor}
    
    QA -->|Negative Price / NaN / Geometry Violation| Quarantined[QUARANTINE: Isolated in Table]
    QA -->|Complete OHLCV + Geometric Invariants Pass| GradeA[GRADE_A: Production Tier]
    QA -->|Valid Price + Nullable High/Low| GradeB[GRADE_B: Production Index Tier]
    QA -->|Volume-Only / Synthetic Baseline| GradeC[GRADE_C: Analytical Marker]
```

### 3.1 Grade Definitions

| Grade | Identifier | Characteristics | Allowed Destinations |
| :--- | :--- | :--- | :--- |
| **Tier 1** | `GRADE_A` | Full OHLCV candle. `High >= max(Open, Close)`, `Low <= min(Open, Close)`. No nulls. | Production D1 `daily_bars`, Backtester, Analytics Engine |
| **Tier 2** | `GRADE_B` | Valid Close/Current price and Volume. Nullable High/Low (Index summaries). | Production D1 `daily_bars`, Benchmark Tracking |
| **Tier 3** | `GRADE_C` | Synthetic baseline or partial volume tick without full price bounds. | Diagnostic Analytics, Volume Aggregation |
| **Quarantine** | `QUARANTINE` | Geometric violations, negative prices, NaNs, missing timestamps. | Quarantine Logs, Alert Trigger; **Blocked from Backtester** |

---

## 4. Sanitization & Normalization Protocol

Before validation and archiving, all raw inputs undergo deterministic normalization:
1. **Number Formatting:** Pakistani numerical formatting (e.g. `"1,234.56"` with commas) is cleaned and parsed to standard IEEE 754 floating-point numbers.
2. **Timestamp Alignment:**
   - Raw dates are anchored to the Karachi market timezone (`Asia/Karachi`, UTC+5).
   - Ingestion timestamps are stored in strict ISO 8601 UTC format (`YYYY-MM-DDTHH:MM:SSZ`).
3. **Symbol Canonicalization:**
   - Equity tickers are trimmed and capitalized (e.g. `"SYS " -> "SYS"`).
   - Benchmark index tickers are mapped to canonical constants (`KSE100`, `KSE30`, `KMI30`, `ALLSHR`).
4. **Idempotent Deduplication:**
   - Payloads are hashed using SHA-256 (`recordHash`).
   - Identical hashes across consecutive polling cycles are classified as `DATA_UNCHANGED` to prevent duplicate D1 writes.

---

## 5. Known Upstream Limitations & Tolerances

1. **DPS Index Scraping Latency:** PSX DPS updates index web fragments asynchronously; intraday ticks can lag physical floor execution by 30–90 seconds.
2. **End-of-Day Settlement Adjustments:** Final closing prices may undergo minor official revisions up to 30 minutes post-session close (16:30 PKT). The reconciliation module detects and logs price revisions (`PRICE_REVISION_DETECTED`).
3. **Historical Data Gaps:** Historical seed data prior to 2018 may contain intermittent holidays without formal notices. The calendar validator treats unannounced closures gracefully as `MARKET_CLOSED`.

---

## 6. Market Data Coverage Classification Matrix

> **Endpoint Support vs Verified Coverage (`M1-01` / `M1-04`):** A method existing on `PSXDPSAdapter` (`describe_capabilities()`) does **not** imply verified historical completeness or live session coverage. Items below distinguish verified bounded adapter behavior from unverified historical backfill (`M3`).

| Data Stream / Capability | Endpoint Support (`psx-dps`) | Verified Coverage (`M1-04`) | Evidence & Rationale |
| :--- | :--- | :--- | :--- |
| **Market Benchmark Indices (`get_indices`)** | `GET /indices` | **VERIFIED (Off-Session)** | 18 indices retrieved in hosted probe Run `41696589374` (`2026-11-03T18:43:56Z`) and local probe `probe_result.json` (`18:40:51Z`). |
| **Symbol Directory (`get_symbols`)** | `GET /symbols` (`ALLSHR` fallback) | **VERIFIED (Active Non-Debt)** | 771 active non-debt symbols returned in Run `41696589374`; excludes debt instruments by default and does not include delisted symbol history. |
| **Whole-Market Stock Snapshot (`get_snapshot`)** | `GET /market-watch` (`ALLSHR` fallback) | **VERIFIED (Active Board)** | 500 active equity symbols retrieved in Run `41696589374`; `ALLSHR` fallback preserves `None` on unparseable numeric fields instead of substituting `0.0`. |
| **EOD Daily Bars (`get_eod`)** | `GET /timeseries/eod/{symbol}` | **VERIFIED TWO-SYMBOL (`GRADE_B`, Sampled)** | Verified for `OGDC` (`1240` bars) and `ENGRO` -> `ENGROH` alias (`1223` bars) in Run `41696589374`, plus `StorageManager.normalize_eod_bars` preserving `high=None, low=None` (`GRADE_B`). Broad backfill deferred to `M3`. |
| **Historical Daily Snapshot by Date (`get_historical_date`)** | `POST /historical` | **BOUNDED CHECK & `NoData` SEMANTICS VERIFIED** | `PSXDPSAdapter.get_historical_date` + `probe.py` bounded `history_date` check and `FixtureAdapter.get_historical_date` verified (`2026-10-30` fixture + mocked live); `NoData` on pending settlement/holidays/weekends is classified as `PENDING_SETTLEMENT_OR_NODATA` without tripping `CooldownManager` 500 errors. |
| **Intraday Ticks (`get_intraday`)** | `GET /timeseries/int/{symbol}` | **VERIFIED OFF-SESSION & SEQUENCE PRESERVED** | Verified off-session schema (`OGDC`, `1891` ticks in Run `41696589374`), monotonic `sequenceId` (`0, 1, 2, ...`) in `StorageManager.normalize_intraday_ticks` preserving identical `(time, price, volume)` ticks, and `OFF_SESSION_PRIOR_DATA` / `LIVE_SESSION_DATA` session labeling in `probe.py`. Active-session turnover remains unverified (`M3`). |
| **Index Constituents (`get_index_constituents`)** | `GET /indices/{code}` (current snapshot only) | **CURRENT SNAPSHOT ONLY; HISTORY UNAVAILABLE** | `PSXDPSAdapter.get_index_constituents` returns current constituent snapshot tables only; point-in-time historical constituent membership is **UNAVAILABLE** from `psx-dps` (explicitly documented in `ENDPOINT_INVENTORY` and `describe_capabilities()`). |
| **Delisted Symbols & Corporate Actions** | Not provided by `psx-dps` | **UNAVAILABLE** | `psx-dps` covers currently listed symbols only (plus manual alias map e.g. `ENGRO -> ENGROH`); delisted universe and split/dividend adjustment factors are unavailable (`is_unadjusted: True`). |
| **Secondary Sources (`psxdata`, `PSXpert`)** | None | **NOT IMPLEMENTED / QUARANTINED** | `psxdata` is unaudited/unimplemented; `PSXpert` is quarantined pending licensing, provenance, and data quality audits. |

### 6.1 M1-04 Verification Note (Historical, Intraday & Constituent Source Limits)

1. **Two-Symbol Daily EOD (`OGDC`, `ENGRO` / `ENGROH`):**
   - Historical hosted Run `41696589374` (`2026-11-03T18:43:56Z`) retrieved `1240` daily bars for `OGDC` and `1223` daily bars for `ENGRO` via `TICKER_ALIASES["ENGRO"] = "ENGROH"`.
   - `StorageManager.normalize_eod_bars()` normalizes both dict and tuple/list `eod()` outputs while strictly preserving `high=None` and `low=None` (`GRADE_B`), rejecting any fabrication of highs/lows from `open`/`close`, and validating every bar through `QuarantineAuditor.audit_daily_bar()`. No broad backfill is executed in M1.
2. **Intraday Sequence Preservation & Off-Session Labeling:**
   - `StorageManager.normalize_intraday_ticks()` assigns monotonic `sequenceId` (`0, 1, 2, ...`) so consecutive trades with identical `(time, price, volume)` are retained in deterministic order and survive `QuarantineAuditor.deduplicate_and_quarantine(..., record_type="intraday_tick")`.
   - `probe.py` records PKT `session_context` via `MarketCalendar.get_session_metadata()` and tags calls via `label_intraday_response()`, preventing off-session intraday captures (such as `23:43 PKT` or weekend probes) from being mislabeled as `LIVE_SESSION_DATA`.
3. **`POST /historical` (`history_by_date`) Pending-Settlement Handling:**
   - `PSXDPSAdapter._execute_bounded_call()` catches semantic `(NoData, UnknownSymbol)` exceptions and re-raises without invoking `CooldownManager.record_error(status_code=500, ...)`, preserving `RequestBudgetManager` request accounting while preventing false circuit-breaker trips on unsettled EOD dates, weekends, or market holidays.
   - `probe.py --include-history-date` (and `FixtureAdapter.get_historical_date`) probes the latest completed weekday PKT date (or `2026-10-30` offline) and records `NoData` cleanly as `PENDING_SETTLEMENT_OR_NODATA` without failing the probe.
4. **Unavailable Historical Index Constituent Membership:**
   - `psx-dps` exposes `GET /indices/{code}` (`PSXDPSAdapter.get_index_constituents(code)`) as a current-session constituent snapshot table only. Point-in-time historical index constituent membership (additions/removals over time) and delisted symbols are **UNAVAILABLE** from `psx-dps`, and downstream backtests must treat index membership as non-point-in-time unless an independently audited historical constituent source is added in later milestones.

## M3-05 history source rights and coverage

Reviewed on 2026-12-31. The owner confirmed holding written permission from PSX DPS and pyPSX for automated collection, historical backfill, retention in the private archive, and private owner-only cloud serving for this project. Owner decision revision 10 records that confirmation. The repository's opaque authorization reference and configured date range control the official capture workflow. Keep permission documents and market records private. PSX DPS is the primary source. The MIT adapter license covers software. [PSX Data Portal terms](https://dps.psx.com.pk/?page_id=30) · [PSX market data vending policy](https://www.psx.com.pk/psx/product-and-services/data-services-vending)

| Source | Role | Current evidence and treatment |
| --- | --- | --- |
| Official PSX DPS settlement | Primary datewise source | The pre-capture private Git tree inventory was complete and listed four dated manifests from November to December 2026. It contained zero files matching the known exact datewise settlement paths. The inventory verified path coverage only. See M3-05 evidence for any subsequent capture and readback. |
| pyPSX paper REST | Candidate supplement for earlier coverage and overlapping-source audit | The historical API advertises unadjusted daily bars, adjusted variants, index history, dated constituents and actions with asymmetric coverage. Public documentation describes free paper access and personal research. The owner confirmed written private retention and serving rights. Keep this source outside batch migration until an authenticated sample verifies the schema and a same-date overlap check establishes how to handle differences. |
| `psxdata` and PSXpert | Secondary and seed candidates | Quarantined from migration until the applicable rights, provenance, symbol mapping, completeness and adjustment basis are verified. |

For a bounded pyPSX cross-check, compare the same ticker and Karachi date on the PKR unadjusted basis using the fixed paper origin and the historical endpoint with `adjust_splits=false`. Record alias resolution, first and last observed date, response status, row counts and discrepancies without logging market values or keys. Keep conflicts separate and preserve official settlement precedence. Compare adjusted and total-return series separately, and preserve effective dates for index membership and corporate actions. [pyPSX terms](https://pypsx.com/terms) · [Historical REST API](https://docs.pypsx.com/api-historical-data/) · [Advertised coverage](https://docs.pypsx.com/data-coverage/) · [Data licensing FAQ](https://docs.pypsx.com/faq/)

At the provider's advertised upper envelope of roughly 1,500 symbols and 29 years, 252 sessions per year would imply nearly 11 million rows before observed gaps and listing lifetimes. Even at 128 bytes per row, that would exceed one D1 Free database. The model is for capacity planning and does not establish actual market coverage. Measure the footprint and costs of a bounded sample before increasing scope. Keep any broader research on separately approved storage. [D1 Free limits](https://developers.cloudflare.com/d1/platform/limits/) · [D1 write accounting](https://developers.cloudflare.com/d1/platform/pricing/)

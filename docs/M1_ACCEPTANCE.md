# Milestone 1 (M1) Acceptance & Verification Document

**Milestone:** M1 — Real Source Acquisition, Calendar & Validation Semantics
**Status:** ACCEPTED BY LEAD (`M1-01`–`M1-05` DONE; unlocks M2)
**Verification Date:** 2026-12-30 UTC (reconciled from 2026-11-03 historical baseline)
**Sign-off Criteria:** Verified `psx-dps` endpoint inventory/pin, Karachi calendar & Ramadan/holiday overrides, UTC timestamp validity & off-session labeling, pipeline quarantine & Zod schemas, and bounded hosted live probe evidence.

---

## 1. M1 Scope & Objectives

Milestone 1 verifies and hardens the market data acquisition and validation layer:
- Sole implemented live adapter `psx-dps` (`PSXDPSAdapter`, pinned `02001d8b744aeabe284513cd6a9898d7f7189561`, MIT), plus `FixtureAdapter` for synthetic offline testing (`psxdata` remains unimplemented/unaudited; `PSXpert` remains quarantined/unaudited).
- Truthful `is_cached` vs `actual_upstream` vs `fixture-offline` attribution and non-zero-substitution `ALLSHR` fallback.
- `Asia/Karachi` trading calendar with Friday split, data-driven holiday & Ramadan overrides, post-close EOD settlement windows, UTC timestamp validity checks, and `OFF_SESSION_PRIOR_DATA` / `NO_DATA` / `STALE_DATA` labeling.
- Direct pipeline quarantine integration (`QuarantineAuditor.deduplicate_and_quarantine`) rejecting `NaN`/`±Inf`/`bool`/geometry/duplicate defects and failing closed on malformed/100%-quarantined batches, paired with hardened Zod contracts (`packages/shared/src/schemas/market.ts`).
- Bounded live hosted GitHub Actions verification (`probe.yml` Run `52654344935` on `2026-12-30T01:25:51Z`).

---

## 2. Requirement Verification Matrix

| Requirement | Specification Contract | Implementation & Evidence | Status | Verification Evidence |
|---|---|---|---|---|
| **Adapter Inventory, Pin & Probe (`M1-01`)** | Explicit endpoint methods/limits, verified `psx-dps` pin, cache/fixture isolation. | `adapters/{base,psx_dps_adapter,fixture_adapter}.py`, `probe.py`, `docs/DATA_QUALITY_AUDIT.md`, `docs/autodev/evidence/M1-01.md` | **VERIFIED** | `M1-01` (`72337216`): `80/80` Pytest, `21/21` Vitest, `make probe` isolated from `HOME`; historical Run `41696589374` validated. |
| **Karachi Calendar, Overrides & Timestamps (`M1-02`)** | PKT dates, Friday split, holiday/Ramadan overrides, post-close EOD window, UTC skew/staleness, off-session labeling. | `collector/calendar.py`, `tests/test_calendar.py`, `docs/DATA_CONTRACT.md`, `docs/autodev/evidence/M1-02.md` | **VERIFIED** | `M1-02` (`4dd221a6`): `103/103` Pytest (`12` calendar test functions covering UTC/PKT crossings, Ramadan/holiday overrides, timestamp validity, and off-session labeling). |
| **Validation, Quarantine & Shared Schemas (`M1-03`)** | Direct pipeline quarantine for snapshot/index/daily/tick, finite/geometry/duplicate checks, Zod parity. | `collector/{quarantine,pipeline}.py`, `packages/shared/src/schemas/market.ts`, `data/fixtures/`, `docs/autodev/evidence/M1-03.md` | **VERIFIED** | `M1-03` (`934f5639`): `97/97` Pytest, `21/21` Vitest, direct Node Zod adversarial assertions (`NaN`/`±Inf`/dates/geometry rejected). |
| **Historical & Intraday Verification (`M1-04`)** | Two-symbol daily EOD (`high`/`low` nullable), identical tick `sequenceId`, `NoData` cooldown isolation, constituent limitations. | `adapters/psx_dps_adapter.py`, `collector/{storage,probe}.py`, `tests/test_{intraday,historical_verification}.py`, `docs/autodev/evidence/M1-04.md` | **VERIFIED** | `M1-04` (`1a117500`): `114/114` Pytest, `21/21` Vitest, `make probe` with `OFF_SESSION_PRIOR_DATA` labeling. |
| **Live Hosted Bounded Probe (`M1-05`)** | Verifiable bounded execution on GitHub `ubuntu-latest` runner against live PSX. | `.github/workflows/probe.yml`, Run [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935) | **VERIFIED** | Run `52654344935` (`2026-12-30T01:25:51Z`, `PRE_OPEN`): 6/6 endpoints `actual_upstream` (`Δ=1` each), `OFF_SESSION_PRIOR_DATA` labeled truthfully. |

---

## 3. Sanitized Live Hosted Runner Evidence (Run `52654344935`)

- **Run ID:** [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935) (Job `162947030570`)
- **Commit (`main`):** `1a11750099287fcaefce47cd02a16afffd0ed424`
- **Runner / Session Context:** `ubuntu-latest` (`Python 3.11.18`), `2026-12-30T01:25:51Z` (`06:25 PKT`, `PRE_OPEN` — off-session)
- **Raw Price Redaction:** Consistent with `R-02` and `M0-02`, raw `2026-11-02` KSE100 price values from the prior baseline report are redacted; only metadata (record counts, latencies, SHA-256 prefixes, request deltas, and session labels) is recorded publicly:
  - `symbols`: `actual_upstream | OFF_SESSION_PRIOR_DATA`, `781` records, `7721.7 ms`, `Δ=1`, SHA `99284ea2dfe9...`
  - `snapshot`: `actual_upstream | OFF_SESSION_PRIOR_DATA`, `502` records, `1147.4 ms`, `Δ=1`, SHA `5b025d6876f8...`
  - `eod_ogdc`: `actual_upstream | OFF_SESSION_PRIOR_DATA`, `1,238` records, `1592.7 ms`, `Δ=1`, SHA `fc204aafd914...` (`high`/`low` null -> `GRADE_B`)
  - `eod_engro` (`ENGROH` alias): `actual_upstream | OFF_SESSION_PRIOR_DATA`, `1,221` records, `1306.2 ms`, `Δ=1`, SHA `f9eb8720b87c...` (`high`/`low` null -> `GRADE_B`)
  - `indices`: `actual_upstream | OFF_SESSION_PRIOR_DATA`, `18` records, `2395.7 ms`, `Δ=1`, SHA `dcf16be11774...`
  - `intraday_ogdc`: `actual_upstream | OFF_SESSION_PRIOR_DATA`, `2,371` records, `1498.8 ms`, `Δ=1`, SHA `e3dbcb24b94c...`
- **Uploaded Artifact:** `psx-probe-results-live` (Artifact ID `18199918758`, SHA-256 `e6b65d5d4e4f3a4ebe35008a0cc8aaefa909307eae103891d0123cfa5da1ec86`).

---

## 4. Offline Verification Summary (`M1-05`)

Executed against `main` (`1a117500`) in isolated worktree:
- `bash scripts/doctor.sh` -> **PASS**
- `pnpm install --frozen-lockfile --offline` -> **PASS**
- `pnpm lint` & `pnpm typecheck` -> **PASS** (`packages/shared`, `apps/api`, `apps/web`)
- `pnpm test` -> **PASS** (`21 / 21` Vitest tests)
- `cd services/collector && python3 -m pytest -v` -> **PASS** (`114 / 114` tests)
- `python3 -m unittest discover -s scripts/tests -p test_autodev_coord.py -v` -> **PASS** (`9 / 9` tests)

---

## 5. Known Data Gaps, Limitations & Source Boundaries

1. **Off-Session Live Probe Timing:** Run `52654344935` ran at `06:25 PKT` (`PRE_OPEN`), so intraday ticks reflect prior-session data (`OFF_SESSION_PRIOR_DATA`); active-session intraday capture and mid-session turnover remain unverified until scheduled/active-session collection in `M2`/`M3`.
2. **EOD `high`/`low` Absence:** `psx-dps` `/timeseries/eod/{symbol}` omits `high`/`low` (`GRADE_B`); `POST /historical` (`get_historical_date`) settlement parity and multi-date reconciliation are deferred to `M2-07` / `M3`.
3. **Unavailable Historical Universe Data:** `psx-dps` does not provide historical point-in-time index constituent membership or delisted securities (`ENGRO -> ENGROH` is handled via explicit alias).
4. **Unimplemented / Quarantined Sources:** `psxdata` remains unimplemented/unaudited; `PSXpert` remains quarantined/unaudited.
5. **M2 Scope:** Durable cross-runner reservation fencing, exact raw response byte archival (replacing legacy parsed `.json.gz`), cumulative manifests, HMAC/D1 atomic ingestion, and restore drills remain gated under `M2-01`–`M2-12`.

---

## 6. Milestone 1 Acceptance Decision

**Status: ACCEPTED BY LEAD (2026-12-30 UTC)**
Milestone 1 (`M1-01`–`M1-05`) passes independent lead verification and unlocks Milestone 2 (`M2-01`, `M2-03`).

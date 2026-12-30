# PSX Research Lab — Foundation Engineering Audit Report (M0–M2)

**Status:** ACCEPTED BY LEAD — M2-12 COMPLETE (`2026-12-30 UTC`)
**Target Architecture:** $0.00 Free-tier Cloudflare Workers + D1 + KV + GitHub Actions + Private GitHub Data Repository
**Scope:** Milestones 0, 1, and 2 Complete Codebase, Infrastructure, Security, Data Integrity, and Concurrency Audit
**Integrated Baseline (`main` pre-M2-12):** `d591cf78873bcc2334b13773299cade40b1b569e`

---

## Executive Summary

This report updates and reconciles the historical `2026-11-03` audit against the completed **M0–M2** engineering foundation (`M0-01`–`M0-04`, `M1-01`–`M1-05`, `M2-01`–`M2-11`, gate review `M2-12`). Every Python collector component, vendored `psx_dps` adapter, TypeScript/Zod schema, API worker route, workflow definition, and restore script was verified against **R-01 through R-12**:

1. **$0.00 Recurring Cloud Spend:** Zero paid tiers, zero R2, zero deployments (`deployments=[]`), placeholder `wrangler.toml` bindings (`triggers.crons = ["45 * * * *"]` flagged to clear before first M3 deploy), all unattended workflow schedules commented out.
2. **Fail-Closed Security & Concurrency:** Fenced monotonic lease epochs, operation-specific HTTP 409 CAS, pre-socket cooldown propagation, HMAC v2 request binding, atomic SQLite/D1 nonce locking, strict Cloudflare Access defaults, and zero `INSERT OR REPLACE` writes.
3. **Durable Exact-Byte Preservation:** Thread-local raw HTTP byte capture into content-addressed `.raw.gz` shards, distinct `raw_sha256` / `semantic_sha256` / `compressed_sha256` digests, same-read-SHA cumulative manifests, SHA-256 readback, and offline zero-network restore/replay.
4. **Data Integrity & Quarantine:** Direct pipeline `QuarantineAuditor` enforcement, `GRADE_A` / `GRADE_B` / `GRADE_C` / `QUARANTINE` classification, nullable `high`/`low` preservation without invented bounds, and live hosted verification (`52699052084`, `52699197832`).

Current reconciled verification totals on `d591cf7`: **222/222** collector `pytest` (incl. **15/15** chaos tests), **40/40** Vitest (incl. **19** real `node:sqlite` D1 emulator tests), **89/89** AutoDev `unittest`, `pnpm lint/typecheck/build`, `doctor.sh`, and hosted CI Run [`52699704500`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699704500).

---

## 1. Architectural & Boundary Audit

### 1.1 Public Monorepo vs. Private Data Archive Boundary (`M0-02`, verified `2026-12-30`)
- **`MahadImran/psx-research-lab` (PUBLIC):** Application code, schemas, API worker, UI shell, collector, offline fixtures (`data/fixtures/README.md` marked synthetic-only), and metadata-only `probe-output/README.md`. Raw sample quote numbers from historical docs are redacted.
- **`MahadImran/psx-research-data` (PRIVATE, `0` workflows):** Raw `.raw.gz` shards (`raw/YYYY/MM/DD/`), legacy `.json.gz` artifacts preserved unlabeled as exact raw bytes, cumulative manifests (`manifests/YYYY-MM-DD.json`), forensic corrupted backups (`manifests/corrupted_*`), and coordination state (`state/budget_and_lease.json`).

### 1.2 GitHub Actions Security & Permissions Boundary (`M0-01`, `M0-02`, re-verified `M2-12`)
- All 5 workflows (`backup.yml`, `ci.yml`, `collector.yml`, `probe.yml`, `verify_durable_archive.yml`):
  - Declare top-level `permissions: contents: read`.
  - Pin **14/14** action references to 40-char commit SHAs.
  - Contain **zero** active `schedule:` triggers, **zero** `wrangler deploy` steps, and **zero** `pull_request_target` triggers.
  - `ci.yml` is completely secretless on `push`, `pull_request`, and `workflow_dispatch`.
  - `collector.yml`, `probe.yml`, `backup.yml`, and `verify_durable_archive.yml` are `workflow_dispatch` only.
- `HealthchecksNotifier.redact_secret()` strips full `ping_url`, path segments (len ≥ 8), query strings, passwords, and bare UUID tokens from logs and ping bodies (`M2-06`).

---

## 2. Component-by-Component Audit Summary

### 2.1 Persistent Request Accounting & Fenced Leases (`M2-01` — `lease.py`, `persistent_budget.py`, `budget.py`)
- Unique per-instance `runner_id` (`gha-{run_id}-{uuid8}` or `gha-{uuid8}`).
- Monotonic `lease_epoch` / `fencing_token` checked in `acquire_lease_and_sync`, `renew_lease`, `reserve_request`, and `release_lease`.
- Operation-specific `_cas_update(mutator_fn, max_retries=5)` reloads authoritative remote state + `_file_sha` on HTTP 409 so stale writers cannot clobber competitor leases, epochs, histories, cooldowns (`max`), or snapshot/semantic hashes.
- Local persistence uses `fcntl.flock(LOCK_EX)` + `tempfile` + `os.fsync` + `os.replace`. Corrupt local JSON and inaccessible repos fail closed (`RemoteStateError`). HTTP 404 is treated as uninitialized only when `verify_repo_access()` confirms repository access.

### 2.2 Transport, Token Provider & Cooldown (`M2-02` — `cooldown.py`, `session_token.py`, `vendor/psx_dps/transport.py`)
- `parse_retry_after_seconds()` supports integer seconds and HTTP-date `Retry-After` (UTC-normalized).
- `CooldownManager.check_preflight()` enforced before socket creation in `Transport` (`request`, `select_node`, `probe`, `_raw`) and before token refresh/budget calls in `PSXTokenProvider`.
- HTTP 429/503 and exhausted retries propagate to `CooldownManager` and remote `cooldown_until`; `NoData`/`UnknownSymbol` do not trip error cooldown (`M1-04`).
- `node.json` persisted atomically.
- *Observation:* Adapter + Transport both reserve requests (`budgetSpent=12` per 6 actual calls in M2-11); safe over-accounting, tracked for M3 tightening.

### 2.3 Exact Raw Bytes, Immutability & Cumulative Manifests (`M2-03`, `M2-04` — `archive.py`)
- Thread-local `ResponseBody` captures exact uncompressed HTTP body bytes prior to parsing; staged into content-addressed `.raw.gz` shards with separate `raw_sha256`, `semantic_sha256`, and `compressed_sha256`.
- `raw/` and `manifests/corrupted_*` objects are strictly immutable (identical bytes idempotent; differing bytes fail closed with `Exact raw SHA-256 mismatch` or `Immutability violation`).
- `commit_daily_manifest()` enforces same-read-SHA CAS with HTTP 409/422 retry, strict schema validation (empty/null/invalid `cycles` fail closed), per-cycle `cycleId`/`cycleSha256`, unique forensic backup paths, and superseded-readback verification.

### 2.4 Pipeline Transaction, Dedup & Recovery (`M2-05`, `M2-06` — `pipeline.py`, `healthchecks.py`, `cli.py`)
- Independent per-endpoint semantic dedup keys (`source:endpoint:trading_date:session`); unchanged stocks do not suppress changed indices/EOD.
- Dedup advances only after durable manifest commit + readback via `complete_manifest_and_advance_dedup`.
- `pending_cycles` enables `recover_pending_cycles()` replay from `.raw.gz`/`.json.gz` without refetching PSX.
- `dry_run=True` emits zero Healthchecks pings; `NO_DATA` emits `ping_fail`; `ARCHIVE_COMMITTED_INGEST_PENDING` and `FULLY_SUCCESSFUL_CYCLE` are distinguished truthfully.
- `pipeline._parse_snapshot_int()` accepts exact finite whole-number floats from `psx_dps.parsing.to_number()` (`M2-11` fix `83df383`), still rejecting fractional/non-finite/bool/negative/non-numeric values.

### 2.5 Historical Reconciliation & Tick Storage (`M2-07` — `storage.py`, `reconciliation.py`, `verify_durable_archive.py`)
- Epoch conversion fixed to `.astimezone(PKT_ZONE)` (avoiding `.replace()` 5h shift), preserving monotonic `sequenceId` and identical consecutive ticks.
- `EODReconciler` eliminates unsafe `0.0`/`0` coercions, preserves nullable `high`/`low` (`GRADE_B`), validates `tradingDate`/`fetchedAtUtc`, and retains `revisionHistory`.
- *Live M2-11 finding:* Live `intraday_OGDC` reported `source_timestamp_utc` 5h behind UTC during `REGULAR_SESSION` (conservatively flagged `STALE_DATA`); verify upstream epoch semantics before M3 live intraday alerting.

### 2.6 API Auth, Atomic Staging & Read Isolation (`M2-08`, `M2-09` — `apps/api`, `packages/shared`)
- HMAC v2 canonical signing (`METHOD\nPATH\nTIMESTAMP\nNONCE\nBODY_SHA256_HEX`), 32-char secret floor, constant-time Access checks, conflicting alias header rejection, wildcard CORS disabled on `/v1/admin/*`, `5 MiB` streaming body limit, strict `.strict()` Zod schemas.
- Replay protection anchored solely in D1/SQLite `PRIMARY KEY (nonce)` (`INSERT INTO seen_nonces`); KV-only fallback removed; opportunistic pruning of nonces > 3,600s.
- Zero `INSERT OR REPLACE` writes on market tables; atomic `data_publications` table (`publish_version AUTOINCREMENT`), `ingestion_id`-scoped activation, `NOT NULL` publish preconditions, out-of-order revision safety, code-unit sorting parity with SQLite `BINARY`, and sanitized `/v1/health` + `/v1/data/manifest` strictly filtered to `ACCEPTED` publications.
- Verified against real `node:sqlite` (`PRAGMA foreign_keys = ON`, `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`) in `19` emulator tests (`10` ingest + `9` atomic staging).

### 2.7 Offline Restore & Replay (`M2-10` — `scripts/restore_archive.py`, `docs/RUNBOOK.md`)
- Reconstructs canonical SQLite store with zero outbound network (`_block_network()`), path-traversal guard, mandatory digest verification, quarantined-row skipping, and immutable revision handling.
- Representative synthetic restore benchmark: `60.21 ms` initial restore (`26,783` B compressed -> `345,201` B uncompressed; `2,463` EOD bars, `1,891` ticks, `500` snapshot obs, `18` indices); `2.16 ms` idempotent replay (`integrityDigest` exact match).

---

## 3. Supply Chain & Dependency Audit (Actual Manifests)

1. **Python (`services/collector/requirements.txt`, `pyproject.toml`, Python >= 3.11):**
   - Exact `==` locked pins (direct + transitive): `requests==2.34.2`, `pytest==9.2.0`, `pytest-cov==7.1.0`, `certifi==2026.7.22`, `charset-normalizer==3.5.1`, `coverage==7.17.0`, `idna==3.19`, `iniconfig==2.3.1`, `packaging==26.3`, `pluggy==1.7.0`, `Pygments==2.21.0`, `urllib3==2.7.0`. (`pytz` is **not** used; stdlib `zoneinfo` is used.)
   - Vendored `psx_dps` pinned to `02001d8b744aeabe284513cd6a9898d7f7189561` (MIT, verified byte-for-byte in `M0-01`).
2. **TypeScript (`pnpm-lock.yaml`, `--frozen-lockfile`, Node 24 / pnpm 10.15.1):**
   - `@psx/shared`: `zod ^3.24.2`, `typescript ^5.7.3`, `vitest ^3.0.7`.
   - `@psx/api`: `hono ^4.7.1`, `@cloudflare/workers-types ^4.20250224.0`, `wrangler ^3.111.0`, `typescript ^5.7.3`, `vitest ^3.0.7`.
   - Root dev: `prettier 3.9.10`, `typescript 5.9.3`, `vitest 3.2.7`.
3. **CI Actions:** 14/14 refs across 5 workflows pinned to 40-char commit SHAs (note: Node 20 deprecation warnings observed on runners; track refresh in M3).

---

## 4. Operational & Cost Compliance ($0.00 Budget — Reconciled to `COST_LIMITS.md`)

*(Reconciles the stale `5 GB` per-DB figure in the `2026-11-03` draft with published Cloudflare Free limits.)*

| Infrastructure Component | Published Free-Tier Limit | Planned M3 Cap / Projection | Current Actual State | Cost |
| :--- | :--- | :--- | :--- | :--- |
| **GitHub Actions Compute** | 2,000 min/mo ($12) private compute; eligible public runners free | 1,300 min/mo reservation; 1,500 min/mo ceiling | Manual-only; `0` active schedules | **$0.00** |
| **Private Data Repo Storage** | < 1 GB recommended | 600 MiB pause / 800 MiB cap | Bounded test shards only | **$0.00** |
| **Cloudflare Workers** | 100,000 req/day; 10 ms CPU | 1,204 req/day planned (1,500 cap); ≤8 ms p99 | `0` deployed | **$0.00** |
| **Cloudflare D1 Storage** | **500 MB / database**, 5 GB / account, 10 DBs | 300 MB pause / 400 MB DB cap | `0` provisioned | **$0.00** |
| **Cloudflare D1 Reads / Writes** | 5M reads/day; 100k writes/day | 1M reads/day, 60k writes/day caps | `0` provisioned | **$0.00** |
| **Cloudflare KV** | 100k reads/day; 1k writes/day; 1 GB | Cache-only: 5k reads, 60 writes/day caps | `0` provisioned | **$0.00** |
| **Healthchecks.io** | 20 free checks (Hobbyist) | 2 checks planned | Deferred to M3-06 | **$0.00** |
| **Gemini AI (M5)** | Unverified until M5-01 | App defaults: 50 global/day, 5/user/day | Disabled | **$0.00** |

---

## 5. Market Data Coverage Matrix

| Stream / Capability | Status | Evidence & Boundaries |
| :--- | :--- | :--- |
| **Symbol Directory (`/symbols`)** | **VERIFIED** | `781` entries live probe Run `52654344935` (`PRE_OPEN`). |
| **Market Benchmark Indices (`/indices`)** | **VERIFIED** | `18` fetched, `17/18` passed `QuarantineAuditor` live Runs `52699052084` / `52699197832` (`.raw.gz` SHA-256 readback). |
| **Whole-Market Snapshot (`/market-watch`)** | **VERIFIED** | `489` fetched, `488/489` passed `QuarantineAuditor` live Runs `52699052084` / `52699197832` (`.raw.gz` SHA-256 readback). |
| **Representative Daily EOD (`OGDC`, `ENGROH`)** | **VERIFIED (BOUNDED)** | `1,238` (`OGDC`) & `1,221` (`ENGROH`) bars archived as `.raw.gz`; `high`/`low` null (`GRADE_B`). Full backfill deferred to `M3-05`. |
| **Selected Intraday Ticks (`OGDC`)** | **VERIFIED (BOUNDED)** | `1,089 -> 1,131` ticks sequence-ordered in live `REGULAR_SESSION` Runs `52699052084` / `52699197832`. 5h epoch offset conservatively flags `STALE_DATA` (tracked for M3). |
| **Official `POST /historical` Reconciliation** | **UNIT-VERIFIED** | `EODReconciler` hardened (`M2-07`); live closed-market dispatch deferred (`include_history_date=false` default). |
| **Point-in-time Index Constituents / Delisted** | **UNAVAILABLE** | Not exposed by `psx-dps`. |
| **Secondary `psxdata` / `PSXpert` Seed** | **UNIMPLEMENTED / QUARANTINED** | Not audited or enabled. |

---

## 6. Audit Sign-Off

**Status: ACCEPTED BY LEAD (2026-12-30 UTC)**
No critical defects remain against **R-01 through R-12**. Residual non-blocking items and owner-only dashboard checks are tracked in [FOUNDATION_RISK_REGISTER.md](FOUNDATION_RISK_REGISTER.md) and [COST_LIMITS.md](COST_LIMITS.md).

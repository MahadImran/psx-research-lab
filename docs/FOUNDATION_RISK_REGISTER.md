# PSX Research Lab — Foundation Risk Register

**Status:** M2-12 RECONCILED & ACTIVE (`2026-12-30 UTC`)
**Scope:** Milestones 0, 1, and 2 Foundation Architecture, Security, Data Integrity, Concurrency, and Cost Controls
**Baseline (`main` pre-M2-12):** `d591cf78873bcc2334b13773299cade40b1b569e`

---

## 1. Risk Matrix Overview

| Risk ID | Category | Severity | Likelihood | Status | Title & Brief Summary |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **FR-01** | Concurrency | HIGH | HIGH | **RESOLVED** | Ephemeral runner state loss on crash before socket request (`M2-01`) |
| **FR-02** | Data Durability | CRITICAL | HIGH | **RESOLVED** | Daily manifest overwrite / stale-SHA CAS race (`M2-04`) |
| **FR-03** | Security | HIGH | MEDIUM | **RESOLVED** | Check-then-act race condition in replay attack protection (`M2-08`) |
| **FR-04** | Data Integrity | MEDIUM | HIGH | **RESOLVED** | Geometry violations & silent `0.0` substitutions (`M1-03`, `M2-07`) |
| **FR-05** | Security | HIGH | LOW | **RESOLVED** | Accidental credential/UUID leakage in CI logs & pings (`M2-06`) |
| **FR-06** | Reliability | HIGH | MEDIUM | **RESOLVED** | False-positive success pings on dry-run/empty/failed runs (`M2-06`) |
| **FR-07** | Reliability | MEDIUM | MEDIUM | **RESOLVED** | GitHub REST API edge replication lag on readback (`M2-04`) |
| **FR-08** | Data Quality | LOW | MEDIUM | **RESOLVED** | Nullable High/Low in PSX DPS index/EOD tables (`GRADE_B`, `M1-03`/`M2-07`) |
| **FR-11** | Data Durability | HIGH | HIGH | **RESOLVED** | Raw archive object overwrite & parsed-vs-raw bytes (`M2-03`, `M2-04`, `M2-11`) |
| **FR-12** | Security | HIGH | MEDIUM | **RESOLVED** | Cloudflare Access bypass when unconfigured (`M2-08`) |
| **FR-13** | Security & Concurrency | HIGH | MEDIUM | **RESOLVED** | KV-only fallback in HMAC nonce verification (`M2-08`) |
| **FR-14** | Data Integrity | HIGH | MEDIUM | **RESOLVED** | Multi-batch staging visibility & `INSERT OR REPLACE` overwrite (`M2-09`) |
| **FR-15** | Performance & Quota | MEDIUM | HIGH | **RESOLVED** | Coupled/redundant snapshot & indices archive writes (`M2-05`) |
| **FR-16** | Data Integrity | HIGH | HIGH | **RESOLVED** | Live `psx-dps` float-integer volume quarantine & snapshot key mismatch (`M2-11`) |
| **FR-17** | Reliability | HIGH | MEDIUM | **RESOLVED** | `localeCompare` vs SQLite `BINARY` collation mismatch (`M2-09`) |
| **FR-18** | Data Integrity | MEDIUM | LOW | **RESOLVED** | Unverified shards / quarantined rows in offline restore (`M2-10`) |
| **FR-09** | External | HIGH | LOW–MED | **MONITORED** | Upstream PSX DPS endpoint changes or rate-limit blocks |
| **FR-10** | Cost & Quota | LOW | LOW | **MONITORED** | GitHub Actions / Cloudflare Free-tier quota limits |
| **FR-19** | Data Timing | MEDIUM | MEDIUM | **OPEN (M3)** | Live `intraday_OGDC` epoch 5h offset yields conservative `STALE_DATA` (`M2-11`) |
| **FR-20** | Quota Efficiency | LOW | HIGH | **OPEN (M3)** | Conservative 2× budget reservation (adapter + transport = 12/6 reqs, `M2-11`) |
| **FR-21** | Data Quality | LOW | MEDIUM | **OPEN (M3)** | Live quarantine drops 1/18 indices & 1/489 snapshot rows (fail-closed, `M2-11`) |
| **FR-22** | Operations | MEDIUM | LOW | **OPEN (M3)** | `apps/api/wrangler.toml` `triggers.crons = ["45 * * * *"]` pre-deploy guard (`M0-03`) |
| **FR-23** | Governance / Billing | MEDIUM | LOW | **OPEN (M3/M5)** | Owner-only dashboard confirmations (GitHub/CF/Healthchecks/Gemini, `COST_LIMITS.md`) |
| **FR-24** | Maintenance | LOW | LOW | **OPEN (M3/M4)** | Minor hygiene backlog (CLI error redaction, `is_quarantined` filter, Node 20 Actions, UI banner) |

---

## 2. Resolved Foundation Risks (Verified Through M2-12)

- **FR-01 (Fenced Lease & Crash-Safe Pre-Reservation):** `PersistentCoordinator` (`persistent_budget.py`, `lease.py`) uses unique `runner_id`, monotonic `lease_epoch`, operation-specific `_cas_update` with HTTP 409 reload, remote pre-reservation before sockets, and `flock` + `fsync` atomic local state (`M2-01`). Verified across chaos tests and live epochs `1 -> 5` (`250 -> 202` budget) in `M2-11`.
- **FR-02 (Cumulative Manifest Overwrite / CAS Race):** `DurableArchiveManager.commit_daily_manifest()` (`archive.py`) enforces same-read-SHA CAS, strict `cycles` schema validation (failing closed on empty/null/invalid manifests), per-cycle `cycleId`/`cycleSha256`, unique remote/local forensic backups, and superseded-readback checks (`M2-04`). Verified live (`8,033 -> 9,173 -> 10,552` B) in `M2-11`.
- **FR-03 & FR-13 (Nonce Replay Race / KV-Only Fallback):** D1/SQLite `PRIMARY KEY (nonce)` insert in `apps/api/src/middleware/auth.ts`; KV-only fallback removed; `503` on non-UNIQUE DB error; opportunistic >3,600s pruning; concurrent `Promise.all` test returns `[200, 401]` (`M2-08`).
- **FR-04 & FR-08 (OHLC Geometry, Silent Zeroes & Nullable H/L):** `QuarantineAuditor.deduplicate_and_quarantine()` wired directly into `pipeline.py` and `verify_durable_archive.py`; rejects `NaN`/`±Inf`/`bool`/bad dates/geometry violations; preserves nullable `high`/`low` as `GRADE_B` (`M1-03`, `M2-07`); Zod `.superRefine()` parity.
- **FR-05 & FR-06 (Secret Leakage & False-Positive Heartbeats):** `HealthchecksNotifier.redact_secret()` uses `urlsplit` + UUID/segment/query redaction; `dry_run=True` emits zero pings; `NO_DATA` emits `ping_fail`; CLI exits `1` on all failure/empty statuses (`M2-06`).
- **FR-07 (GitHub Edge Replication Lag):** Bounded retry loop on remote readback with strict SHA-256 verification and cache-busting headers (`M2-04`).
- **FR-11 (Exact Raw Bytes & Immutability):** Thread-local `ResponseBody` captures exact HTTP body bytes into `.raw.gz` with distinct `raw_sha256` / `semantic_sha256` / `compressed_sha256`; overwrites with differing bytes rejected fail-closed (`M2-03`, `M2-04`, `M2-11` Runs `52699052084` / `52699197832`). Legacy `2026-11-03` `.json.gz` kept unlabeled as raw bytes.
- **FR-12 (Cloudflare Access Fail-Closed):** `verifyCloudflareAccess` defaults to `requireAccess !== false`, uses constant-time SHA-256 comparisons, rejects conflicting alias headers, and pairs with HMAC v2 (`M2-08`). Live deployed Access/JWT test pending `M3-03`.
- **FR-14 & FR-17 (Atomic Staging, Isolation & Collation):** Zero `INSERT OR REPLACE` writes; `data_publications` monotonic `publish_version`, `ingestion_id`-scoped activation, `NOT NULL` publish preconditions, out-of-order revision protection, code-unit sorting matching SQLite `BINARY`, and `ACCEPTED`-only `/v1/health` + `/v1/data/manifest` (`M2-09`, 9 `node:sqlite` tests).
- **FR-15 (Independent Semantic Dedup & Recovery):** Independent `source:endpoint:trading_date:session` keys; dedup advances only post-manifest; `recover_pending_cycles()` replays from archive without refetching PSX (`M2-05`).
- **FR-16 (Live Float-Integer Volume & Snapshot Normalization):** Fixed `_build_snapshot_candidate()` call in `verify_durable_archive.py` (`85ce70e`), whole-number float acceptance in `pipeline._parse_snapshot_int()` (`83df383`), and Step 7 rejection message check (`390f6c2`) caught by `M2-11` live hosted verification.
- **FR-18 (Offline Restore Fail-Closed):** `scripts/restore_archive.py` enforces zero network, strict 64-hex digest checks, path-traversal guard, quarantined-row skip, and immutable revisions (`M2-10`).

---

## 3. Open, Residual & Monitored Risks (Non-Blocking for M2-12)

### FR-09: Upstream PSX DPS Endpoint Changes or Blocks (HIGH / LOW–MED — MONITORED)
- Exact raw payloads archived pre-parse so parser regressions can be replayed offline; shared cooldown (`Retry-After`) and 250 req/24h fuse prevent aggressive retries; no proxy rotation or evasion.

### FR-10: Free-Tier Quota Exhaustion (LOW / LOW — MONITORED)
- Governed by `docs/COST_LIMITS.md` (1,500 min/mo Actions ceiling, 600/800 MiB archive caps, 300/400 MB D1 DB caps, 1M reads / 60k writes/day caps). All unattended schedules remain off until M3 readiness.

### FR-19: Live `intraday_OGDC` Epoch 5h Offset (MEDIUM / MEDIUM — OPEN, M3-05/M3-08)
- `M2-11` live `REGULAR_SESSION` runs (`06:59Z`/`07:00Z`) showed ticks advancing (`1089 -> 1131`) while `source_timestamp_utc` reported `01:54:39Z -> 01:59:35Z` (5h behind UTC), causing `label_intraday_response()` to classify live ticks as `STALE_DATA`. Behavior is **fail-closed** (never fakes freshness). Verify raw upstream `/timeseries/int/{symbol}` epoch convention before enabling scheduled intraday alerting.

### FR-20: Conservative 2× Request Budget Reservation (LOW / HIGH — OPEN, M3-02/M3-05)
- Both `PSXDPSAdapter` and `Transport` reserve requests against `PersistentCoordinator` (`budgetSpent=12` per 6 actual upstream calls in `M2-11`). Strictly safe (never under-counts), but halves effective capacity from 250 to ~125 actual calls/24h. Deduplicate reservation ownership in M3.

### FR-21: Live Quarantine Precision on 2 Rows (LOW / MEDIUM — OPEN, M3-04/M3-05)
- `M2-11` live runs passed `17/18` indices and `488/489` snapshot rows (1 each quarantined fail-closed). Inspect the sanitized quarantine-reason histogram to confirm whether those rows are genuinely defective upstream records or legitimate schema edge cases — **never** weaken validation blindly.

### FR-22: Pre-Deploy `wrangler.toml` Cron Trigger (MEDIUM / LOW — OPEN, M3-01/M3-03)
- `apps/api/wrangler.toml` currently contains `triggers.crons = ["45 * * * *"]`. Clear/verify effective deploy config before the first M3 deployment until `M3-06` watchdog verification passes.

### FR-23: Owner-Only Billing/Plan Dashboard Confirmations (MEDIUM / LOW — OPEN, M3/M5)
- Repo-scoped tokens cannot read account-wide GitHub billing, Cloudflare plan/Zero Trust/billable usage, Healthchecks.io Hobbyist quota, or Gemini Cloud Billing linkage. Obtain redacted owner confirmation before enabling M3 cloud deploys/schedules or M5 Gemini calls (`COST_LIMITS.md`).

### FR-24: Minor Non-Blocking Hygiene Backlog (LOW / LOW — OPEN, M3/M4)
- `cli.py:107`: pass caught `result["error"]` through `_redact_secrets()` (`M2-06`).
- `healthchecks.py:69`: handle query strings when appending `/start`/`/fail` (`M2-06`).
- `pending_cycles`: add retry cap / dead-letter pruning (`M2-05`).
- `apps/api/src/index.ts`: add `AND is_quarantined = 0` to `GET /v1/stocks/:ticker/history` (`M2-09`).
- `reconciliation.py` / ingest payload: isolate quarantined invalid bars cleanly from strict `DailyBarSchema` (`M2-08`).
- `pipeline.py`: ensure replay `batchId` is a UUID (`M2-08`).
- `apps/web/src/App.tsx`: add explicit synthetic-data banner; `apps/web/tsconfig.json`: add `"noEmit": true` (`M0-02`/`M0-04` -> `M4`).
- `.github/workflows/*.yml`: refresh SHA-pinned actions off Node 20 deprecation warnings (`M2-11` -> `M3`).
- `backup.yml`: remains a scaffold until encrypted D1 export & monthly cloud restore drill (`M3-07`/`M6-03`).
- `collector.yml`: live/dry-run dispatch deferred to `M3-04`/`M3-08` (unit-tested in `M2-06`).
- `R-23` USD/PKR FX provider (no fallback rate ever): implemented in `M3-10` / `M4-14`.

# PSX Research Lab — Foundation Acceptance Package (M0, M1, M2)

**Document Status:** ACCEPTED BY LEAD — M2-12 COMPLETE (`2026-12-30 UTC`)
**Gate Outcome:** **PASS** — M0–M2 technical foundation verified against **R-01 through R-12** with zero critical deficits. Unlocks **Milestone 3** automatically under delegated lead authority (`AGENTS.md`).
**Policy Authority:** Owner delegates all routine technical, architecture, and milestone approvals to lead agents. No extra owner milestone sign-off is required. Paid services, public third-party data release, and destructive operations remain prohibited.
**Verification Date:** `2026-12-30 UTC` (reconciling historical `2026-11-03` baseline)
**Integrated Baseline (`main` pre-M2-12):** `d591cf78873bcc2334b13773299cade40b1b569e`
**Session:** `antigravity-overnight-33f71793d31c40f3` (`antigravity`, included Google AI Pro allowance only)
**Repositories:**
- Public Application Monorepo: [`MahadImran/psx-research-lab`](https://github.com/MahadImran/psx-research-lab) (**PUBLIC**)
- Private Storage & Integrity Archive: `MahadImran/psx-research-data` (**PRIVATE**, `0` workflows)

---

## 1. Executive Summary & Pre-M3 Posture

This package consolidates independent engineering evidence across all 20 foundation tasks (**M0-01–M0-04**, **M1-01–M1-05**, **M2-01–M2-11**).

Through M2-12 closeout, **zero Milestone 3 cloud provisioning or unattended runtime actions have occurred**:
- **0** GitHub deployments (`gh api repos/MahadImran/psx-research-lab/deployments` returns `[]`).
- **0** Cloudflare Workers deployed; **0** D1 databases or KV namespaces provisioned (`apps/api/wrangler.toml` contains placeholder IDs only).
- **0** Cloudflare Access service tokens bound to a live Worker.
- **0** active GitHub Actions `schedule:` triggers (schedules in `.github/workflows/collector.yml` and `.github/workflows/backup.yml` remain commented out; all 4 operational workflows are `workflow_dispatch` only, and `ci.yml` is secretless on `push`/`pull_request`/`workflow_dispatch`).
- **$0.00** recurring infrastructure cost posture preserved (`docs/COST_LIMITS.md`).

> [!IMPORTANT]
> Before the first M3 deployment, `triggers.crons = ["45 * * * *"]` in `apps/api/wrangler.toml` must be cleared/verified against the effective deploy config until `M3-06` watchdog verification passes. Account-wide billing/plan confirmations accessible only in owner dashboards (`COST_LIMITS.md`) are explicit M3/M5 pre-enablement checks.

---

## 2. Foundation Milestone Completion Matrix (20/20 Predecessors DONE)

| Milestone | Tasks (Integrated Commit Prefix) | Scope & Core Verification | Status |
| :--- | :--- | :--- | :--- |
| **M0** | `M0-01` (`6517d11`), `M0-02` (`00cb305`), `M0-03` (`03e21e0`), `M0-04` (`d84050e`) | Reproducible toolchain & exact `==` Python pins, SHA-pinned Actions (14/14 refs across 5 workflows), public/private repo boundary, secretless CI, `psx-dps` pin (`02001d8b...`, MIT), $0 cost model (`COST_LIMITS.md`, `ADRS.md`). | **ACCEPTED BY LEAD** |
| **M1** | `M1-01` (`7233721`), `M1-02` (`4dd221a`), `M1-03` (`934f563`), `M1-04` (`1a11750`), `M1-05` (`9ef8f67`) | Endpoint inventory & cache/fixture isolation, `Asia/Karachi` calendar with Friday split & Ramadan/holiday overrides, timestamp/off-session labeling, direct pipeline `QuarantineAuditor` + hardened Zod schemas, bounded live hosted probe Run [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935). | **ACCEPTED BY LEAD** |
| **M2** | `M2-01` (`d81d373`), `M2-02` (`1a09a3f`), `M2-03` (`3bda559`), `M2-04` (`0d64d2f`), `M2-05` (`a847b9e`), `M2-06` (`56921f7`), `M2-07` (`cdf5e31`), `M2-08` (`edb1c21`), `M2-09` (`284fbea`), `M2-10` (`f1d5dce`), `M2-11` (`d591cf7`) | Fenced monotonic lease epochs & operation-specific CAS, transport/token cooldown & `Retry-After`, exact raw-byte `.raw.gz` archival (`raw`/`semantic`/`compressed` SHA-256), same-SHA cumulative manifest CAS, independent semantic dedup & archive recovery, truthful Healthchecks/CLI semantics, reconciled EOD & intraday verifier, HMAC v2 + SQLite D1 emulator ingest protocol, atomic `data_publications` staging/activation & read isolation, offline zero-network restore/replay, live two-run hosted acceptance Runs [`52699052084`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699052084) & [`52699197832`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699197832). | **ACCEPTED BY LEAD** |

See [M0_ACCEPTANCE.md](M0_ACCEPTANCE.md), [M1_ACCEPTANCE.md](M1_ACCEPTANCE.md), [M2_ACCEPTANCE.md](M2_ACCEPTANCE.md), and individual records under `docs/autodev/evidence/M0-01.md` through `M2-12.md`.

---

## 3. Requirements Traceability Matrix (R-01 – R-12)

| Req | Requirement Summary | M0–M2 Evidence & Verification | Disposition |
| :--- | :--- | :--- | :--- |
| **R-01** | Cloud-only $0 recurring infra/API, no personal hardware, no paid fallback | `COST_LIMITS.md` (`M0-03`), `doctor.sh`, 5/5 workflows `ubuntu-latest`/5m/no deploy, `0` deployments, `wrangler.toml` placeholders (no R2). Owner dashboard billing confirmations tracked for M3/M5. | **PASS** |
| **R-02** | Public code repo, private archive, no raw third-party redistribution or exposed secrets | `gh repo view` (`psx-research-lab` PUBLIC, `psx-research-data` PRIVATE), `M0-02` history scan clean, `data/fixtures/README.md` synthetic-only, `probe-output/README.md` metadata-only, raw sample quotes redacted from public acceptance docs, MIT `psx-dps` verified. | **PASS** |
| **R-03** | Single collector, durable rolling 24h max 250 upstream requests, >=1s spacing, pre-reservation, fenced lease, shared cooldown | `M2-01` (`lease.py`, `persistent_budget.py`), `M2-02` (`cooldown.py`, `session_token.py`, `transport.py`), `M2-11` hosted budget persistence `250 -> 244 -> 238 -> 226 -> 214 -> 202` across epochs `1 -> 5`. (Conservative 2× reservation tracked for M3 tightening.) | **PASS** |
| **R-04** | Exact raw upstream bytes preserved with metadata, immutable `.raw.gz` in private repo, byte-for-byte readback, cumulative manifests | `M2-03`, `M2-04`, `M2-05`, `M2-07`, `M2-11` live Runs `52699052084` & `52699197832` (5 endpoints `.raw.gz`, SHA-256 readback, cumulative `manifests/2026-12-30.json` `8,033 -> 9,173 -> 10,552` B, immutability + idempotency passed). Legacy `2026-11-03` `.json.gz` kept unlabeled as raw bytes. | **PASS** |
| **R-05** | Validated canonical data, explicit nulls/timing/missing/partial/stale/quarantine/grades; never invent prices | `M1-03`, `M1-04`, `M2-07`, `M2-11` (`GRADE_B` nullable EOD `high`/`low`, `17/18` indices & `488/489` snapshot validated fail-closed live, `1089 -> 1131` ticks sequence-ordered). Live `intraday_OGDC` 5h epoch offset conservatively flags `STALE_DATA` (fail-closed; tracked for M3). | **PASS** |
| **R-06** | Karachi calendar, Friday split, holiday/Ramadan overrides, post-close settlement; schedules off until accepted | `M1-02` (`calendar.py`, 12 calendar test functions), all `schedule:` entries commented out in `collector.yml` and `backup.yml`. | **PASS** |
| **R-07** | Fail-closed Cloudflare Access, HMAC timestamp/nonce/body/path contract, replay protection, parameterized SQL, CORS/XSS/no client secrets | `M2-08` (HMAC v2 `METHOD\nPATH\nTIMESTAMP\nNONCE\nBODY_SHA256`, 32-char secret floor, constant-time Access checks, atomic SQLite `PRIMARY KEY` `seen_nonces`, `5 MiB` stream cap, wildcard CORS disabled on `/v1/admin/*`, real `node:sqlite` tests). Live deployed Access/JWT testing is M3-03. | **PASS** (local emulator) |
| **R-08** | Transactional idempotent ingestion, immutable staging, content binding, manifest-last atomic activation, read isolation | `M2-09` (`data_publications` monotonic `publish_version`, zero `INSERT OR REPLACE`, `ingestion_id`-scoped activation, `NOT NULL` publish preconditions, out-of-order revision safety, `/v1/health` & `/v1/data/manifest` strictly `ACCEPTED`-only, 9 adversarial SQLite D1 emulator tests). | **PASS** (local emulator) |
| **R-09** | D1 canonical history/state, KV non-authoritative cache only, storage/rate budgets & safe stop policy | `COST_LIMITS.md` (500 MB/DB, 5 GB/account, 5M reads/day, 100k writes/day, 10ms CPU), KV cache-only enforced in `M2-08`/`M2-09`. Live D1 metering/headroom benchmark is M3-04/M3-05. | **PASS** |
| **R-10** | Truthful operational health statuses & redacted Healthchecks URLs | `M2-06` (`healthchecks.py`, `pipeline.py`, `cli.py`): dry runs emit zero pings, `NO_DATA`/failures emit `ping_fail`, `urllib.parse` + UUID/secret redaction, exact exit codes. Live Healthchecks missed-run alert drill is M3-06. | **PASS** |
| **R-11** | Independent durable archive + canonical copies; local restore/replay verified | `M2-10` (`scripts/restore_archive.py` & `.sh`, 0 network calls, 60.21 ms restore, 2.16 ms idempotent replay, strict digest/path-traversal checks, revision preservation). Encrypted daily D1 exports & monthly cloud restore drill are M3-07 / M6-03 (`backup.yml` is scaffold). | **PASS** (M2 foundation scope) |
| **R-12** | Reproducible monorepo build, exact pins, SHA-pinned actions, offline fixtures, lint/test/build, secret scan, sanitized evidence | `M0-01`, `M0-02`, `M2-11`, `M2-12`: `222/222` pytest, `40/40` Vitest, `89/89` AutoDev unittest, `pnpm lint/typecheck/build`, `doctor.sh`, CI Run [`52699704500`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699704500) (`d591cf7`). | **PASS** |

---

## 4. Major Defects Discovered & Remediated Across M0–M2

Beyond the six original `2026-11-03` baseline remediations (D1 `payload_sha256` activation mismatch, cross-runner cooldown loss, intraday `datetime` hashing, post-close `NoData` crash, unbounded nonce growth, and remote corrupt-manifest forensics), independent foundation verification caught and fixed:

1. **M0-01 / M0-02:** Replaced `>=` Python specs and mutable Action tags with exact `==` pins (`services/collector/requirements.txt`) and 40-char commit SHAs across all 5 workflows; enabled `--frozen-lockfile`; redacted public raw sample quotes in `M0_M1_RESULTS.md`, `DATA_QUALITY_AUDIT.md`, `M1_ACCEPTANCE.md`, and this package.
2. **M1-01–M1-04:** Fixed `is_cached` attribution, removed silent `0.0` `ALLSHR` fallback, added Ramadan/holiday calendar overrides & off-session labeling, wired `QuarantineAuditor` directly into `pipeline.py`, hardened Zod schemas (`NaN`/`±Inf`/dates/geometry), and stopped `NoData`/`UnknownSymbol` from tripping error cooldown.
3. **M2-01 / M2-02:** Added unique per-instance `runner_id`, monotonic `lease_epoch` fencing, operation-specific `_cas_update` (preventing stale HTTP 409 clobbers), `fcntl.flock` + `fsync` atomic local state writes, `Retry-After` HTTP-date parsing, and pre-socket cooldown enforcement in `Transport` and `PSXTokenProvider`.
4. **M2-03 / M2-04:** Captured exact raw HTTP body bytes before parsing (thread-local `ResponseBody`) into content-addressed `.raw.gz` shards with distinct `raw_sha256` / `semantic_sha256` / `compressed_sha256`; enforced same-read-SHA CAS in `commit_daily_manifest`, strict schema checks (empty/null/invalid `cycles` fail closed), and superseded-readback verification.
5. **M2-05 / M2-06:** Split snapshot/indices/EOD semantic dedup keys (`source:endpoint:trading_date:session`), blocked dedup advance until post-manifest verification, added `recover_pending_cycles()` archive replay without refetching PSX, silenced Healthchecks pings on `dry_run=True`, separated `NO_DATA` (`ping_fail`) from `DATA_UNCHANGED`, and hardened `redact_secret()`.
6. **M2-07:** Fixed UTC-to-PKT epoch tick conversion (`.astimezone(PKT_ZONE)` instead of `.replace()`), eliminated `0.0`/`0` coercions in `EODReconciler`, added revision retention, and upgraded `verify_durable_archive.py` to exact `.raw.gz` shards with representative EOD & intraday coverage.
7. **M2-08 / M2-09:** Upgraded ingestion auth to HMAC v2 (binding method/path/timestamp/nonce/raw body digest), aligned `fileMetadata` snake_case and Python `+00:00` UTC timestamps, migrated tests to real `node:sqlite` D1 emulator, eliminated all `INSERT OR REPLACE` writes, added `data_publications` atomic pointer, switched to code-unit sorting (fixing `localeCompare` vs SQLite `BINARY`), and enforced strict `ACCEPTED`-only reads on `/v1/health` and `/v1/data/manifest`.
8. **M2-10:** Built zero-network offline `scripts/restore_archive.py` (skipping quarantined bars, verifying shard digests fail-closed, immutable revisions).
9. **M2-11 (Live Hosted Verification Caught 3 Real Bugs):**
   - `85ce70e`: `verify_durable_archive.py` bypassed `_build_snapshot_candidate()` on raw `psx_dps.client.snapshot()` rows (`close` vs `current`).
   - `83df383`: `pipeline._parse_snapshot_int()` rejected whole-number `float` volumes from `psx_dps.parsing.to_number()`, which would have quarantined 100% of live `/market-watch` rows.
   - `390f6c2`: `verify_durable_archive.py` Step 7 accepted only `"Immutability violation"` instead of also accepting M2-03's earlier `"Exact raw SHA-256 mismatch"`.

---

## 5. Verified Execution Evidence (Sanitized — Raw Quotes Redacted)

Consistent with `R-02` and `M0-02`, raw upstream market quote values previously excerpted in the `2026-11-03` draft have been **redacted** to metadata-only fields (record counts, latencies, SHA-256 prefixes, request deltas, session labels).

### 5.1 Current M2-12 Independent Offline Suite (`d591cf7`)

- `cd services/collector && pytest -q` -> **PASS** (`222 passed in 14.87s`, incl. `15/15` chaos tests in `test_adversarial_failures.py`)
- `pnpm install --frozen-lockfile` -> **PASS**
- `pnpm lint` & `pnpm typecheck` -> **PASS** (`@psx/shared`, `@psx/api`, `@psx/web`)
- `pnpm test` -> **PASS** (`40 passed`: `@psx/shared` `6/6`, `@psx/api` `33/33` incl. `10` ingest + `9` atomic staging SQLite D1 emulator tests, `@psx/web` `1/1`)
- `pnpm build` -> **PASS** (`@psx/web` Vite bundle built in `258ms`; emitted `tsc` `.js` files cleaned afterward)
- `python3 -m unittest discover -s scripts/tests -p 'test_autodev_*.py'` -> **PASS** (`89 passed in 29.254s`)
- `bash scripts/doctor.sh` (with authenticated `gh`) -> **PASS** (all checks green; repo visibilities, zero tracked secrets, Free-tier guard)

### 5.2 Hosted GitHub Actions Evidence (Exact Runs & SHAs)

| Workflow | Run ID / Job ID | Commit SHA | Result | Key Metadata |
| :--- | :--- | :--- | :--- | :--- |
| `ci.yml` (`push` `main`) | [`52699704500`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699704500) | `d591cf7` | **success** | Full hosted TS + Python + AutoDev CI |
| `probe.yml` (`mode=live`, `PRE_OPEN`) | [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935) / `162947030570` | `1a11750` | **success** | 6/6 endpoints `actual_upstream \| OFF_SESSION_PRIOR_DATA` (`symbols` 781, `snapshot` 502, `eod_ogdc` 1238, `eod_engro` 1221, `indices` 18, `intraday_ogdc` 2371; `Δ=1` each) |
| `probe.yml` (`mode=offline`) | [`52698352690`](https://github.com/MahadImran/psx-research-lab/actions/runs/52698352690) / `163091452424` | `f1d5dce` | **success** | Fixture-only (`Δ=0` on all 6 endpoints) |
| `verify_durable_archive.yml` (Run 1, `REGULAR_SESSION`) | [`52699052084`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699052084) / `163093768153` | `390f6c2` | **success** | Epoch `4`, `budgetBefore=226`, `budgetSpent=12`, `budgetRemaining=214`; `indices` `17/18`, `snapshot` `488/489`, `eod_OGDC` `1238`, `eod_ENGROH` `1221`, `intraday_OGDC` `1089`; manifest `9,173` B; exact `.raw.gz` SHA-256 readback, immutability & idempotency passed |
| `verify_durable_archive.yml` (Run 2, `REGULAR_SESSION`) | [`52699197832`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699197832) / `163094264704` | `390f6c2` | **success** | Epoch `5`, `budgetBefore=214` (exact persistence), `budgetSpent=12`, `budgetRemaining=202`; `indices` `17/18`, `snapshot` `488/489`, `intraday_OGDC` `1131` (advanced), unchanged EOD skipped; manifest `9,173 -> 10,552` B; immutability & idempotency passed |

*(Historical note: `2026-11-03` Run `41687650867` wrote legacy parsed `.json.gz` artifacts before M2-03/M1-03; preserved as legacy and not relabeled as raw bytes. Run `41696589374` was the historical `2026-11-03` off-session probe reconciled in M1-01.)*

---

## 6. Zero-Dollar Cloud Operating Posture (Reconciled to `COST_LIMITS.md`)

| Component | Published Free-Tier Limit | Planned M3 Budget / Cap | Current Actual Usage |
| :--- | :--- | :--- | :--- |
| **GitHub Actions** | 2,000 min/mo ($12) on private compute; eligible public standard runners free | 1,300 min/mo project reservation; 1,500 min/mo account ceiling | Manual-only runs; no schedules active |
| **Private Data Repo** | GitHub recommends < 1 GB | Cap 800 MiB projected; pause optional growth at 600 MiB | Bounded verification shards only |
| **Cloudflare Workers** | 100,000 req/day; 10 ms CPU/call | 1,204 req/day planned (1,500 cap); ≤8 ms p99 CPU | **0 deployed** |
| **Cloudflare D1** | **500 MB/database**, 5 GB/account, 5M reads/day, 100k writes/day | 300 MB pause / 400 MB cap; 1M reads/day, 60k writes/day caps | **0 provisioned** |
| **Cloudflare KV** | 100k reads/day, 1k writes/deletes/lists/day, 1 GB | Cache-only: 5k reads, 60 writes/day caps, 250 MiB cap | **0 provisioned** |
| **Healthchecks.io** | 20 free checks (Hobbyist) | 2 checks planned (collector, backup) | Deferred to M3-06 |
| **Gemini AI API (M5)** | **Unverified until M5-01** (no assumed RPM/TPM/RPD) | App defaults: 50 global/day, 5/user/day, 30s cooldown | **Disabled until M5-01** |

---

## 7. Explicit Residual Risks & Deferred Items

Full details are tracked in [FOUNDATION_RISK_REGISTER.md](FOUNDATION_RISK_REGISTER.md):
1. **Intraday epoch 5h offset (`storage.py` / upstream `psx-dps`):** Live `REGULAR_SESSION` ticks advanced (`1089 -> 1131`) while `source_timestamp_utc` reported 5h behind UTC, causing conservative `STALE_DATA` classification (fail-closed; investigate raw payload before M3 live intraday alerting).
2. **Conservative 2× budget reservation:** `PSXDPSAdapter` and `Transport` both reserve against the coordinator (`budgetSpent=12` per 6 actual requests). Safe over-accounting; optimize in M3-02/M3-05 to avoid halving effective 250/day ceiling.
3. **Live quarantine precision:** `indices_live` (`17/18`) and `market_snapshot_live` (`488/489`) each quarantined 1 record fail-closed during M2-11; inspect sanitized reason histogram in M3 without weakening checks.
4. **Deferred live operational checks:** `collector.yml` live/dry-run dispatch (unit-tested M2-06, run in M3-04/M3-08), live `POST /historical` reconciliation, deployed Cloudflare Access/JWT/D1/KV tests (M3-03/M3-04), Healthchecks missed-run drill (M3-06), encrypted D1 exports & monthly cloud restore drill (M3-07/M6-03), and R-23 USD/PKR online provider (M3-10/M4-14).
5. **Pre-existing non-blocking hygiene:** `apps/api/wrangler.toml` cron trigger (`45 * * * *`) must be cleared before first M3 deploy; `cli.py:107` `result["error"]` redaction pass-through; `healthchecks.py:69` query-param placement; `pending_cycles` retry cap/pruning; `GET /v1/stocks/:ticker/history` `is_quarantined = 0` filter; `reconciliation.py` quarantined bars vs strict `DailyBarSchema`; `apps/web/src/App.tsx` synthetic-data banner & `apps/web/tsconfig.json` `noEmit: true` (M4); GitHub Actions Node 20 deprecation warnings.
6. **Data coverage boundaries:** `psx-dps` `eod` omits `high`/`low` (`GRADE_B`); historical point-in-time index constituents and delisted universe unavailable; `psxdata` unimplemented/unaudited; `PSXpert` quarantined/unaudited.
7. **Owner-only dashboard billing checks (`COST_LIMITS.md`):** GitHub account-wide billing/overage stop, Cloudflare Free/Zero Trust Free plan verification, Healthchecks Hobbyist quota, and Gemini unbilled Free project (M5).

---

## 8. Gate Sign-Off

```text
[X] M0 (M0-01 – M0-04): Environment, Boundaries, Cost Model & Reproducible CI — ACCEPTED
[X] M1 (M1-01 – M1-05): Source Adapter, Calendar, Quarantine & Live Probe    — ACCEPTED
[X] M2 (M2-01 – M2-12): Concurrency, Exact Raw Archive, Local D1 Atomicity,
                        Restore/Replay, Hosted Two-Run Proof & Gate Review   — ACCEPTED
[ ] M3 (M3-01 – M3-10): Protected Free Cloud Serving & Controlled Collection — UNLOCKED (NEXT)
```

**Decision:** **M2-12 PASS — Foundation Gate Accepted.** M3 (`M3-01`) unlocks automatically once M2-12 is integrated and marked `DONE` on `autodev/coordination`.

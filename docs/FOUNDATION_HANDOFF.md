# PSX Research Lab — Foundation Handoff & Milestone 3 Unlock Document

**Status:** M0–M2 ACCEPTED BY LEAD — **M3 UNLOCKED AUTOMATICALLY** (`2026-12-30 UTC`)
**Integrated Baseline (`main` pre-M2-12):** `d591cf78873bcc2334b13773299cade40b1b569e`
**Target Architecture:** $0.00/mo Free Tier (Cloudflare Workers/D1/KV/Access + GitHub Actions + Private GitHub Data Repository + Healthchecks.io)

---

## 1. Foundation Operational State

All 20 foundation predecessor packages (**M0-01–M0-04**, **M1-01–M1-05**, **M2-01–M2-11**) are **DONE** and integrated on `main`. Gate review **M2-12** independently verified **R-01 through R-12** with zero critical deficits. Under the owner's delegated technical approval policy (`AGENTS.md`), **M2-12 completion automatically unlocks Milestone 3 (`M3-01`)** — no separate owner milestone sign-off is required.

### Current Verified Baseline (`d591cf7`)
- **Application Repository:** `MahadImran/psx-research-lab` (**PUBLIC**)
- **Data Archive Repository:** `MahadImran/psx-research-data` (**PRIVATE**, `0` workflows)
- **Live Deployments:** `0` (`wrangler.toml` placeholder bindings only; `triggers.crons = ["45 * * * *"]` flagged to clear before first M3 deploy)
- **Unattended Schedules:** **Disabled** (`schedule:` commented out in `collector.yml` and `backup.yml`; `workflow_dispatch` only)
- **Offline Verification Suites (Re-run in M2-12):**
  - Collector `pytest`: **222 / 222 passed** (`14.87s`, incl. **15 / 15** chaos tests in `test_adversarial_failures.py`)
  - TypeScript Vitest (`pnpm test`): **40 / 40 passed** (`@psx/shared` 6/6, `@psx/api` 33/33 incl. 10 ingest protocol + 9 atomic staging SQLite D1 emulator tests, `@psx/web` 1/1)
  - TypeScript `pnpm lint` / `pnpm typecheck` / `pnpm build`: **PASS**
  - AutoDev `unittest`: **89 / 89 passed** (`29.254s`)
  - `bash scripts/doctor.sh` (authenticated `gh`): **PASS**
- **Hosted GitHub Actions Proof:**
  - `CI` Run [`52699704500`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699704500) (`d591cf7`): **success**
  - `probe.yml` live (`PRE_OPEN`) Run [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935) (`1a11750`): **success** (6/6 `actual_upstream | OFF_SESSION_PRIOR_DATA`)
  - `probe.yml` offline Run [`52698352690`](https://github.com/MahadImran/psx-research-lab/actions/runs/52698352690) (`f1d5dce`): **success**
  - `verify_durable_archive.yml` live Runs [`52699052084`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699052084) & [`52699197832`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699197832) (`390f6c2`): **success** (two-run budget durability `226 -> 214 -> 202`, epochs `4 -> 5`, exact `.raw.gz` SHA-256 readback, cumulative `manifests/2026-12-30.json` `8,033 -> 9,173 -> 10,552` B, immutability + idempotency verified)

---

## 2. Disaster Recovery & Offline Archive Restore Procedure

Canonical local SQLite reconstruction is implemented and tested in `scripts/restore_archive.py` / `scripts/restore_archive.sh` (`M2-10`, see full procedure in [RUNBOOK.md](RUNBOOK.md) Section 4):

```bash
# 1. Clone private archive (read-only)
git clone https://github.com/MahadImran/psx-research-data.git /tmp/psx-data

# 2. Reconstruct canonical local SQLite store offline (zero outbound network)
bash scripts/restore_archive.sh --archive-dir /tmp/psx-data --db-path /tmp/psx-restore.db
```

- Verifies `.raw.gz` embedded SHA-256 and manifest `fileHashes`/`fileMetadata` fail-closed.
- Blocks outbound sockets (`_block_network()`), rejects path traversal, skips quarantined rows, preserves immutable revisions (zero `INSERT OR REPLACE`), and supports idempotent replay with deterministic `integrityDigest`.
- Measured representative synthetic restore: `60.21 ms` initial / `2.16 ms` idempotent replay (`M2-10`).
- Encrypted daily D1 cloud exports & monthly hosted restore drill are implemented in **M3-07** and **M6-03** (`.github/workflows/backup.yml` is currently a scaffold).

---

## 3. Emergency Incident Runbooks

### 3.1 Fenced Lease Deadlock Recovery
- **Condition:** A runner terminates without releasing its lease; subsequent runs fail closed with `LeaseConflictError`.
- **Automatic Recovery:** Leases expire after TTL; the next acquisition monotonically increments `lease_epoch` / `fencing_token`, permanently fencing the expired owner.
- **Manual Override:** Only after verifying the prior workflow run has stopped, inspect `state/budget_and_lease.json` in `MahadImran/psx-research-data`, clear `"lease": null` (never reset `lease_epoch` or `history`), and commit.

### 3.2 Upstream PSX 429 / Rate Limit Emergency
- **Condition:** PSX DPS returns HTTP 429 or 503.
- **Action:** `CooldownManager` parses integer or HTTP-date `Retry-After` and persists `cooldown_until` remotely. Subsequent runs fail preflight closed before opening sockets. Never bypass rate limits or add proxy rotation.

### 3.3 Corrupted Daily Manifest Recovery
- **Condition:** `manifests/YYYY-MM-DD.json` fails strict JSON/schema validation.
- **Action:** `archive.py` fails closed and preserves corrupted bytes at `manifests/corrupted_{date}_{UTC_us}_{sha12}.json` locally and remotely (when tokenized). Inspect before restoring a valid manifest.

---

## 4. Next Eligible Work — Milestone 3 Entry Prerequisites

M3 unlocks at `M3-01` (`docs/autodev/task_registry.json`). Each M3 step stays dependency-gated and private/free-tier only:

1. **`M3-01` (Deployment plan & prerequisites):** Verify Cloudflare/GitHub free limits and redacted owner-only billing confirmations (`COST_LIMITS.md`); **clear `triggers.crons = ["45 * * * *"]` from `apps/api/wrangler.toml`** before first deploy.
2. **`M3-02` (D1/KV/migrations & shared coordination cutover):** Apply `apps/api/src/db/schema.sql` to Free D1, transition active 24h budget/cooldown/lease safely without reset; tighten the conservative 2× adapter/transport budget reservation.
3. **`M3-03` (Cloudflare Access / Worker secrets / private deploy):** Restrict all staging routes, assets, and alternate hostnames behind Access; verify positive/negative JWT & HMAC v2 tests live.
4. **`M3-04` (End-to-end publish & reader APIs):** Dispatch `collector.yml` live against deployed Worker; verify atomic `data_publications`, `/v1/health`, `/v1/data/manifest`, and D1 row/CPU headroom.
5. **`M3-05`–`M3-08` & `M3-10`:** Bounded coverage-aware backfill (inspecting `intraday_OGDC` 5h epoch offset and live quarantine reason histograms), Healthchecks missed-run alert drill, encrypted daily D1 exports + restore drill, controlled Karachi-session schedule, and verified online **USD/PKR** provider (`R-23`, no fallback rate ever).
6. **`M3-09` (M3 cloud gate):** Independent lead review before unlocking M4.

Escalation rule: ask the owner **only** for genuinely missing account credentials/permissions, owner-dashboard billing confirmations inaccessible to scoped tokens, or materially irreversible/security actions.

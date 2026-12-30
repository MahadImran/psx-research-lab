# PSX Research Lab — Setup Guide

**Cloud-Only Architecture:** No personal Mac, Orange Pi, or local server required for production.  
**Spend Posture:** Strictly \$0.00 / month recurring costs.

---

## 1. Repository & Security Boundaries

1. **Public Code vs. Private Data Archive:**
   - `MahadImran/psx-research-lab` (**PUBLIC**): Application code, CI workflows, synthetic test fixtures (`data/fixtures/`), and metadata-only probe summaries (`probe-output/`). Never commit raw PSX market archives, private user data, or credentials here.
   - `MahadImran/psx-research-data` (**PRIVATE**): Immutable raw market payloads, SHA-256 manifests, and encrypted backups.
2. **Fail-Closed & No-Config-Defaults Policy:**
   - Neither `apps/api` nor `services/collector` ships fallback secrets, default HMAC keys, or default localhost ingestion targets.
   - Missing `INGEST_HMAC_SECRET`, `CLOUDFLARE_CLIENT_ID`/`CLOUDFLARE_CLIENT_SECRET`, `DATA_REPO_TOKEN`, or D1 bindings fail closed (`500`/`403`/`401` or `ArchiveCredentialsError`/`RemoteStateError`).
   - Never hardcode secrets in `apps/api/wrangler.toml`, source files, fixtures, or CI logs.
3. **Owner Secret Rotation Policy:**
   - If any secret (`CLOUDFLARE_CLIENT_SECRET`, `INGEST_HMAC_SECRET`, `DATA_REPO_TOKEN`, `HEALTHCHECKS_PING_URL`, `GEMINI_API_KEY`) is ever suspected of exposure, immediately revoke and rotate the credential in the originating provider dashboard and update GitHub Repository Secrets / Cloudflare Worker Secrets.
   - Do **not** perform destructive git history rewrites (`git filter-repo` / force-push) without explicit owner approval.

---

## 2. Owner Cloud Setup Steps

### A. GitHub Configuration
1. Repository `MahadImran/psx-research-lab`: **PUBLIC** application codebase and engineering showcase.
2. Repository `MahadImran/psx-research-data`: **PRIVATE** immutable data archive and disaster recovery store.
3. Configure GitHub Billing: Set Spending Limit to \$0.00 at `Settings -> Billing and licensing -> Spending limits`.
4. Configure Repository Secrets in `MahadImran/psx-research-lab`:
   - `CLOUDFLARE_CLIENT_ID`: Cloudflare Access Service Token Client ID.
   - `CLOUDFLARE_CLIENT_SECRET`: Cloudflare Access Service Token Client Secret.
   - `DATA_REPO_TOKEN`: GitHub fine-grained PAT with scoped `contents: write` to `MahadImran/psx-research-data` only.
   - `INGEST_HMAC_SECRET`: Shared HMAC-SHA256 signing secret for ingestion API.
   - `HEALTHCHECKS_PING_URL`: Healthchecks.io heartbeat ping URL (always redacted in logs).

### B. Cloudflare Configuration
1. Cloudflare Workers Free: Deploy API worker (`apps/api`) only after M3-02/M3-03 prerequisites pass. `apps/api/wrangler.toml` keeps `workers_dev = false` and `triggers.crons = []` until Access (M3-03) and watchdog (M3-06) are verified.
2. Cloudflare D1: Create database `psx-research-d1` in M3-02, record its non-secret `database_id` in `apps/api/wrangler.toml`, and apply versioned migrations derived from `apps/api/src/db/schema.sql`.
3. Cloudflare KV: Create KV namespace in M3-02 for non-authoritative snapshot caching and record its non-secret `id` in `apps/api/wrangler.toml`.
4. Cloudflare Access Free: In M3-03, configure Access protecting the private staging route/custom domain (and verify no `*.workers.dev` or preview URL bypass).
5. Provision Access Service Token for GitHub Actions, saving credentials into GitHub repository secrets.
6. Set Worker Secrets via `wrangler secret put`:
   - `CLOUDFLARE_CLIENT_ID`
   - `CLOUDFLARE_CLIENT_SECRET`
   - `INGEST_HMAC_SECRET`
   - `GEMINI_API_KEY` (Milestone 5)

### C. Google AI Studio (Milestone 5)
1. Create a dedicated unbilled project at [Google AI Studio](https://aistudio.google.com/apikey).
2. Confirm model availability and unbilled free-tier quotas before enabling the gateway.
3. Save in Cloudflare Worker Secrets as `GEMINI_API_KEY`.
4. Confirm project has no billing account attached.

---

## 2a. M3 Deployment Plan & Prerequisites Status (M3-01, `2026-12-30 UTC`)

**Verified Repository & Secret Readiness (names/metadata only; values uninspected):**

| Prerequisite | Status | Notes |
| :--- | :--- | :--- |
| `MahadImran/psx-research-lab` visibility | **READY** | Confirmed `PUBLIC`; `0` deployments, `0` environments |
| `MahadImran/psx-research-data` visibility | **READY** | Confirmed `PRIVATE` |
| `CLOUDFLARE_CLIENT_ID` & `CLOUDFLARE_CLIENT_SECRET` (GH secrets) | **PRESENT / UNMATCHED ON ACCOUNT** | Secret names exist from ~1 month ago, but read-only M3-03 probe run `52838293895` observed `0` Access service tokens on this Cloudflare account (`configured_secret_matches_existing_token: false`). Owner must verify/recreate the collector service token in Zero Trust and update GH secrets. |
| `DATA_REPO_TOKEN` (GH secret) | **PRESENT** | Configured ~1 month ago; live archive proven in M2-11 |
| `INGEST_HMAC_SECRET` (GH secret) | **PRESENT** | Configured ~1 month ago; length `>= 32` confirmed by probe `52838293895`; live ingest check in M3-04 |
| `HEALTHCHECKS_PING_URL` (GH secret) | **PRESENT** | Configured ~1 month ago; live alert drill in M3-06 |
| `apps/api/wrangler.toml` pre-deploy guard (`FR-22`, `M3-03`) | **READY** | `workers_dev = false`, `preview_urls = false`, `triggers.crons = []`, `[vars] REQUIRE_ACCESS = "true"`, placeholder IDs |
| `CLOUDFLARE_ACCOUNT_ID` | **READY** | Verified in M3-02 (`52783784250`, `52836677226`) and M3-03 probe (`52838293895`) |
| `CLOUDFLARE_API_TOKEN` | **PARTIAL (Access org HTTP 403)** | Reads account, D1, KV, Workers scripts, zones, Access apps, and Access service tokens; `GET /access/organizations` returned `HTTP 403` in probe `52838293895` (missing `Access: Organizations, Identity Providers, and Groups Read` or Zero Trust org not yet accessible). |
| Owner-only billing & plan confirmations (`FR-23`) | **CONFIRMED IN M3-02** | Owner dashboard evidence recorded in M3-02 (`$0` GH budget, Workers Free, Zero Trust Free, Healthchecks Hobbyist); `GEMINI` deferred to M5 |
| Cloudflare Access staging route/hostname & IdP | **MISSING (owner action, M3-03 blocker)** | Probe `52838293895` observed `0` zones, `workers/subdomain` `HTTP 404` (unconfigured), `0` Workers, `0` Access apps, and `0` Access service tokens. Owner must configure either a Cloudflare DNS zone/route or a `workers.dev` subdomain protected by Zero Trust Access (with preview URLs off), verify Zero Trust team domain (`ACCESS_TEAM_DOMAIN`), distinct browser/admin email allowlists & audiences (`ACCESS_BROWSER_AUD`/`EMAILS`, `ACCESS_ADMIN_AUD`/`EMAILS`), and collector service token (`ACCESS_SERVICE_AUD`, updated `CLOUDFLARE_CLIENT_ID`/`SECRET`). |

**Phased M3 Rollout & Rollback Plan:**
1. **M3-02 (D1/KV & Coordination Cutover):** Stop all collection; create Free D1 (`psx-research-d1`) and KV namespace; apply versioned schema/migrations to disposable local DB then D1; transfer active 24h budget/cooldown/lease state without resetting counters or creating split authority. *Rollback:* revert collector coordination pointer to GitHub state and retain D1 export.
2. **M3-03 (Access, Secrets & Private Staging Deploy):** Populate Worker secrets via `wrangler secret put`; deploy private Worker with `workers_dev = false` and `crons = []`; run real negative/positive tests proving unauthenticated requests and alternate hosts are denied. *Rollback:* remove route/deployment in Cloudflare dashboard and keep collection manual.
3. **M3-04 (End-to-End Archive-to-D1 Publish):** Run one authorized fresh GitHub Actions cycle end-to-end; verify D1 rows, SHA-256 digests, manifest-last activation, KV cache-only role, and reader APIs. *Rollback:* previous `ACCEPTED` publication stays active automatically.
4. **M3-05 / M3-06 / M3-07 / M3-10 (Parallel Post-M3-04 Hardening):** Bounded coverage-aware backfill (M3-05), Healthchecks watchdog + re-enabling `["45 * * * *"]` only after verification (M3-06), encrypted daily D1 export & isolated restore drill (M3-07), and verified online USD/PKR FX provider with no fallback rate (M3-10).
5. **M3-08 (Controlled Collection Schedule) & M3-09 (M3 Cloud Gate):** Enable bounded nonzero-minute Karachi-calendar schedules only after M3-05/06/07 pass; record actual Free-tier usage and close M3-09 gate.

---

## 3. Local Development & Verification
```bash
# 1. Install Node.js dependencies strictly from lockfile
pnpm install --frozen-lockfile

# 2. Install pinned Python collector dependencies (no transitive drift)
python3 -m pip install --no-deps -r services/collector/requirements.txt
python3 -m pip install --no-deps -e services/collector

# 3. Run prerequisite and security doctor check
bash scripts/doctor.sh

# 4. Run lint, typecheck, and all TypeScript tests
pnpm lint
pnpm typecheck
pnpm test

# 5. Run all Python collector tests with coverage
cd services/collector && python3 -m pytest -v --cov=collector --cov-report=term-missing

# 6. Run collector CLI inspection
python3 -m collector.cli calendar
python3 -m collector.cli budget
```

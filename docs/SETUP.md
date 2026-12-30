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
1. Cloudflare Workers Free: Deploy API worker (`apps/api`).
2. Cloudflare D1: Create database `psx-research-d1` and execute `apps/api/src/db/schema.sql`.
3. Cloudflare KV: Create KV namespace for non-authoritative snapshot caching.
4. Cloudflare Access Free: Create an application protecting the staging domain (`*.workers.dev`) and web assets.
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

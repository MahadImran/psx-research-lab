# PSX Research Lab — Threat Model

## 1. Assets & Repository Boundary
1. **Market Data Records (Private):** Canonical price bars, market snapshots, tick sequences, raw upstream archives, and historical indices stored in private repository `MahadImran/psx-research-data` (PRIVATE) and authenticated Cloudflare D1/KV stores.
2. **Public Code & Synthetic Fixtures (`MahadImran/psx-research-lab`, PUBLIC):** Application source code, tests, CI workflows, sanitized documentation, metadata-only probe summaries (`probe-output/`), and clearly marked synthetic fixtures (`data/fixtures/`).
3. **Private Strategy Formulations:** User-created quantitative experiments, backtesting configurations, and conversation revisions.
4. **Ingestion & Cloud Secrets:** `INGEST_HMAC_SECRET`, `CLOUDFLARE_CLIENT_ID`, `CLOUDFLARE_CLIENT_SECRET`, `DATA_REPO_TOKEN`, `HEALTHCHECKS_PING_URL`, and `GEMINI_API_KEY` (M5).
5. **Cloud Compute Quotas:** Cloudflare Free allowances, GitHub Actions minutes, Healthchecks monitor, and Gemini unbilled Free RPD/RPM/TPM.

---

## 2. Threat Actors & Vectors

### A. Public Code Repo vs. Private Archive & Raw Data Redistribution (R-02)
- **Threat:** Unauthorized redistribution of raw PSX market archives, private user data, or credentials via the public `MahadImran/psx-research-lab` repository, or serving synthetic test fixtures as live market/FX data.
- **Mitigation:**
  - **Strict Repository Split:** `MahadImran/psx-research-lab` (`visibility: PUBLIC`) holds application code and synthetic fixtures only; `MahadImran/psx-research-data` (`visibility: PRIVATE`) holds immutable raw payloads and manifests.
  - **Scoped Archive Credential:** `DATA_REPO_TOKEN` is a fine-grained PAT scoped strictly to `contents: write` on `MahadImran/psx-research-data`.
  - **Fixture & Probe Sanitization:** `data/fixtures/` contains synthetic test fixtures only (`data/fixtures/README.md`) and must never be used as production fallback data (including R-23 USD/PKR FX rates). `probe-output/` stores metadata only (SHA-256 digests, record counts, field names/types, latency, budget counters; `probe-output/README.md`).
  - **Historical Documentation & UI Flagging (Deferred Remediation):** `M2-12` redacted historical sample quote snippets from `docs/FOUNDATION_ACCEPTANCE_PACKAGE.md`. Remaining historical reports (`docs/M0_M1_RESULTS.md`, `docs/M1_ACCEPTANCE.md`, `docs/DATA_QUALITY_AUDIT.md`) and the `apps/web/src/App.tsx` synthetic-data banner (`FR-24`) remain tracked for remediation without rewriting git history.

### B. Unauthorized Public Web Access (R-07)
- **Threat:** Unauthenticated external visitors discovering staging URLs (`*.workers.dev`, preview URLs, or web assets) and accessing private research data or triggering billable/quota load.
- **Mitigation:** `apps/api/wrangler.toml` enforces `workers_dev = false`, `preview_urls = false`, `triggers.crons = []`, and `[vars] REQUIRE_ACCESS = "true"`. `apps/api/src/middleware/auth.ts` and `apps/api/src/index.ts` enforce fail-closed exact host allowlisting (`ALLOWED_HOSTS`, rejecting alternate hosts and preview `*.workers.dev` hostnames), strict origin-allowlisted CORS (`ALLOWED_ORIGINS`, never wildcard and never on `/v1/admin/*`), hardened security headers (`CSP`, `Cache-Control: no-store`, `HSTS`, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`), RS256 Cloudflare Access JWT verification (`iss`, `aud`, `exp`/`nbf`/`iat`, JWKS `kid` pinning; `redirect: 'manual'` + strict `status === 200` for Workers compatibility dates prior to `2026-12-22`), and distinct caller roles (`browser` read-only JWT, `admin` operator JWT on `/v1/admin/identity`, and `service` collector identity accepting either edge-stripped `Cf-Access-Jwt-Assertion` with matching `common_name` and `service_token_status !== false` and no `email` — real Cloudflare Access edge behavior — or service-token headers + matching JWT when preserved, plus HMAC v2 + D1 nonce replay protection). Verified live in `M3-03` (`52857482724`, 20/20 checks PASS) behind two Zero Trust Access `self_hosted` apps (Browser on `/`, Admin/Service on `/v1/admin/*` with token-scoped `non_identity` policy and zero `bypass`/`everyone` policies); `workers.dev` subdomain unconfigured (`enabled: false`, `previews_enabled: false`). Deployment credentials (`CLOUDFLARE_API_TOKEN`) use least-privilege Workers/D1/KV/Access scopes only — never billing or global API keys.

### C. CI/CD Supply Chain & Untrusted PR Execution (R-12)
- **Threat:** Malicious pull requests exfiltrating repository secrets via `pull_request_target`, mutable action tags (`@v4`) introducing compromised action code, or over-privileged `GITHUB_TOKEN` permissions.
- **Mitigation:**
  - **Least-Privilege Permissions:** All `.github/workflows/*.yml` declare top-level `permissions: contents: read`.
  - **Secretless PR CI:** `.github/workflows/ci.yml` runs on `push`, `pull_request`, and `workflow_dispatch` with zero secrets referenced. No workflow uses `pull_request_target`.
  - **Gated Secret Workflows:** `collector.yml` and `verify_durable_archive.yml` run strictly on `workflow_dispatch` (requiring repository write authorization; unattended schedules remain disabled until M2/M3 gates pass).
  - **Immutable Pins:** All third-party GitHub Actions are pinned to 40-character commit SHAs, Node packages install with `pnpm install --frozen-lockfile`, and Python collector packages install with exact `==` hashes/versions via `pip install --no-deps -r services/collector/requirements.txt`.

### D. Fail-Closed Secret Handling & Log Sanitization (R-07, R-10)
- **Threat:** Hardcoded fallback secrets allowing unauthorized local/staging writes, or credentials leaking into GitHub Actions logs, exception traces, or tracked files.
- **Mitigation:**
  - **No Config Defaults:** `apps/api/src/index.ts`, `apps/api/src/middleware/auth.ts`, and `services/collector/src/collector/{archive.py,persistent_budget.py,ingest_client.py}` have no default fallback secrets or localhost overrides; missing `INGEST_HMAC_SECRET`, `CLOUDFLARE_CLIENT_ID`/`SECRET`, `DATA_REPO_TOKEN`, or D1 bindings fail closed (`500`/`403`/`401` or `ArchiveCredentialsError`/`RemoteStateError`).
  - **Ephemeral Upstream Token:** `services/collector/src/collector/session_token.py` extracts only the ephemeral public homepage `window.__ps._k` token at runtime from `https://dps.psx.com.pk/` and never stores credentials in source control.
  - **Log Redaction:** `HealthchecksNotifier` (`services/collector/src/collector/healthchecks.py`) redacts secret ping URLs/UUIDs to `[REDACTED]` across all warnings and exception strings.
  - **Secret Exposure & Rotation Policy:** `.gitignore` excludes `.env*`, `.dev.vars*`, `*.pem`, `*.key`, `*.egg-info/`, and `services/collector/build/`. If any real secret is ever suspected of exposure in code, logs, or artifacts, the owner must immediately revoke and rotate the credential at the provider (GitHub Secrets, Cloudflare Worker Secrets, Healthchecks.io, or Google AI Studio). Never perform destructive git history rewrites without explicit owner approval.

### E. Ingestion Poisoning & Replay Attacks (R-07, R-08)
- **Threat:** Malicious actors forging ingestion batches or replaying intercepted collector payloads to corrupt the market database.
- **Mitigation:**
  - Dual authentication: Cloudflare Access Service Token (`CF-Access-Client-Id` / `CF-Access-Client-Secret`) + HMAC-SHA256 signature (`X-Ingest-Signature`) over `timestamp.nonce.rawBody`.
  - Replay protection: Ingestion timestamp must fall within `+/- 300` seconds of server time; atomic D1 `INSERT INTO seen_nonces` enforces single-use nonces and fails closed if D1 is unavailable.
  - Schema & Quarantine: Payloads are validated against Zod / Python schemas (`packages/shared/src/schemas/market.ts`, `QuarantineAuditor`); invalid geometry or nonpositive prices are quarantined.

### F. Gemini AI Prompt & Data Isolation (R-17, R-18, R-19)
- **Threat:** Prompt injection inducing arbitrary code/SQL execution, leaking raw credentials or private user datasets to the external AI provider, or exhausting unbilled Gemini quotas.
- **Mitigation:**
  - **Unbilled Isolation:** `GEMINI_API_KEY` (M5) is stored solely in Cloudflare Worker Secrets on a dedicated project with no billing account attached.
  - **Strict Structured Output:** Gemini acts solely as a compiler to whitelisted `ExperimentSpec` JSON validated server-side; model tools (Search/Maps/code execution) remain disabled, and deterministic backtesting runs locally in the browser Web Worker without AI-computed numbers.
  - **Data Minimization:** Never transmit raw credentials, API keys, private portfolio holdings, raw market archives, or unbounded chat history in Gemini prompts.
  - **Quota & Concurrency Guards:** Atomic D1 quota reservations enforce global/per-user daily limits (50 global/day, 5/user/day, 30s cooldown, 1 in-flight per user) before provider calls.

### G. Upstream IP Blocking & Resource Exhaustion (R-03)
- **Threat:** PSX data portal blacklisting runner IPs due to aggressive polling, or runaway loops exhausting D1 writes.
- **Mitigation:** Single collector architecture, shared durable 250 requests/24h fuse, minimum 1.0s interval between requests, and 300s cooldown on HTTP 429/503 with `Retry-After` compliance. No proxy rotation or block evasion.

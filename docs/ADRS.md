# PSX Research Lab — Architectural Decision Records (ADRs)

## ADR-001: Zero-Dollar Cloud-Only Hosting Topology
- **Status:** Accepted (Updated 2026-12-30)
- **Context:** The system requires scheduled automated collection, data persistence, and API serving with exactly $0 recurring spend. Production uptime must not depend on the owner's MacBook or personal hardware.
- **Decision:** Utilize GitHub Actions standard hosted Linux runners (2,000 free minutes/month in GitHub Free) for scheduled Python collectors; Cloudflare Workers Free (100k requests/day, 10 ms CPU/invocation, D1 <=500 MB/db and <=5 GB/account, KV <=1 GB and 1,000 writes/day) for serving; Healthchecks.io Hobbyist for missed-run heartbeats; and Google AI Studio Gemini unbilled Free tier in M5. Local development is permitted, while cloud deployment and unattended schedules remain disabled until M2-12 and M3 readiness gates pass.
- **Consequences:** Ephemeral runners mean state must be persisted remotely. GitHub cron can jitter or skip runs; pipeline must handle best-effort scheduling gracefully with visible staleness badges.

## ADR-002: Durable Raw Archive in Dedicated Private Repository
- **Status:** Accepted (Updated 2026-12-30)
- **Context:** Actions artifacts expire and D1 Time Travel Free provides only 7 days retention. Loss of accepted historical market data is prohibited.
- **Decision:** Maintain a dedicated private repository (`MahadImran/psx-research-data`) for immutable compressed exact raw upstream payloads (preserving raw response bytes alongside distinct raw and gzip SHA-256 hashes, with legacy parsed JSON artifacts preserved separately), daily cumulative SHA-256 manifests, and daily encrypted D1 exports.
- **Consequences:** Decouples durable archival storage from ephemeral compute and operational database limitations.

## ADR-003: App-Level Shared Persistent Request Pre-Reservation & Distributed Lease
- **Status:** Accepted (Updated 2026-12-30)
- **Context:** PSX data portal is a public utility. Aggressive scraping or multi-runner retries could trigger IP blocks or service degradation. Recording requests in memory loses count on runner crashes.
- **Decision:** Impose a hard app-level fuse of 250 requests per rolling 24 hours with >=1.0s per-source spacing. During M2, persist shared state in `MahadImran/psx-research-data` (`state/budget_and_lease.json`); in M3-02, cut over coordination authority cleanly to transactional D1 reservations (`upstream_budget`, `source_cooldowns`, `collector_leases`) with no split authority or budget reset. Before opening any outbound network socket, the runner pre-reserves the request quota under a fenced lease. If quota or state is unavailable, collector fails closed.
- **Consequences:** Guarantees fair use, prevents runaway crash-loops from bypassing limits, and eliminates concurrent split-brain execution across runners.

## ADR-004: Dual-Gate Ingestion Security (Cloudflare Access + HMAC)
- **Status:** Accepted
- **Context:** Public exposure of staging endpoints or unauthenticated ingestion could lead to unauthorized database writes or data poisoning.
- **Decision:** All staging endpoints are gated by Cloudflare Access Free. The collector must present a Cloudflare Access Service Token (`CF-Access-Client-Id` / `CF-Access-Client-Secret`), and payload must be HMAC-signed with replay timestamp protection (+/- 300s window) and nonces.
- **Consequences:** Direct unauthenticated requests are blocked at Cloudflare's edge before consuming Worker CPU.

## ADR-005: AI as Compiler, Not Calculator
- **Status:** Accepted (Updated 2026-12-30)
- **Context:** LLMs produce non-deterministic calculations and hallucinations if asked to compute financial metrics directly, and free-tier model availability/rate limits vary by project.
- **Decision:** Keep Gemini disabled until M5 independently verifies an unbilled free-tier project and model entitlements (candidate `gemini-3.5-flash-lite`), enforcing atomic D1 pre-reservations (default max 50 global/day, 5/user/day, 30s user cooldown, 1 in-flight/user, 8k prompt / 1.5k output tokens, `America/Los_Angeles` reset, shared 429 cooldown). Gemini translates natural language strictly into validated `ExperimentSpec` JSON conforming to a whitelisted DSL (`BUY_HOLD`, `DCA`, `SMA_CROSS`, `RSI`, etc.), with all model tools disabled. The browser Web Worker computes equity curves, CAGR, and Sharpe ratios deterministically, and manual research works with AI disabled.
- **Consequences:** 100% reproducible backtests with zero LLM hallucination risk on financial outcomes and zero surprise AI billing.

## ADR-006: Cumulative Daily Manifests with SHA-256 Readback Verification
- **Status:** Accepted
- **Context:** Intraday polling runs execute multiple times per day. Overwriting a daily manifest on each run wipes out the catalog of earlier intraday files.
- **Decision:** `DurableArchiveManager` merges incoming verified file paths with existing entries in `manifests/YYYY-MM-DD.json` and records cycle executions in an immutable history array. All commits (gzip shards and manifests) undergo immediate readback verification via GET and SHA-256 hash comparison.
- **Consequences:** Preserves an unbroken audit trail of all intraday snapshots for every trading day.

## ADR-007: Atomic SQLite Replay Lock in D1
- **Status:** Accepted
- **Context:** Check-then-act validation of nonces in eventual consistency stores (like KV) allows replay race conditions under simultaneous requests.
- **Decision:** Anchor nonce replay protection in Cloudflare D1 using an atomic SQL insert `INSERT INTO seen_nonces (nonce, timestamp_sec)` leveraging SQLite's primary key constraint. KV is utilized purely as an optional edge read-cache.
- **Consequences:** Provable atomic replay rejection without race conditions.

## ADR-008: Verified Online USD/PKR Exchange Rate — Zero Fallback Policy (R-23)
- **Status:** Accepted (2026-12-30)
- **Context:** Users need USD <-> PKR conversion inside the financial terminal and optional FX translation in historical backtests, without ever fabricating or masking stale currency quotes.
- **Decision:** Source current USD/PKR rates solely from a verified free online reference provider (M3-10), validating currency pair, finite positive rate, and quote timestamp, and persisting only verified observations durably. Never embed hardcoded numeric fallback rates, test fixture defaults, or silent provider substitutions. On provider outage or stale expiration, explicitly report `"Exchange-rate API unavailable"` (or `"No verified exchange rate available"` if none has ever been stored), display only the actual last verified quote with source and timestamp, and disable new current-rate conversions until a fresh quote is verified. Historical backtesting converts only using a date-aligned verified historical FX series.
- **Consequences:** Prevents silent currency distortion and guarantees truthful provenance across live, stale, and outage states.

# PSX Research Lab — Historical Milestone 0 & 1 Baseline Report (Reconciled)

> **Reconciliation Note (2026-12-30, M0-04 / M1-05):** This historical `2026-11-02` report has been reconciled with verified M0 & M1 findings (`M0-01`–`M0-04`, `M1-01`–`M1-05`):
> - `MahadImran/psx-research-lab` is **PUBLIC** (portfolio showcase); `MahadImran/psx-research-data` is **PRIVATE** (raw archive).
> - Raw sample PSX index quote numbers previously embedded in Section 2 have been redacted to metadata-only fields in accordance with `R-02` and `M0-02`.
> - Secret variable names follow `CLOUDFLARE_CLIENT_ID` / `CLOUDFLARE_CLIENT_SECRET` (`docs/SETUP.md`), collector CLI uses `python3 -m collector.cli`, and M1 was independently verified in [M1_ACCEPTANCE.md](M1_ACCEPTANCE.md) (including bounded hosted probe Run `52654344935`). M2 (`M2-01`–`M2-12`) remains required before M3 unlocks.
> - See [M0_ACCEPTANCE.md](M0_ACCEPTANCE.md) and [M1_ACCEPTANCE.md](M1_ACCEPTANCE.md) for current accepted M0 & M1 status.

**Original Date:** 2026-11-02
**Historical Git Commits:**
- M0 Scaffolding & Architecture: [`74f669c`](https://github.com/MahadImran/psx-research-lab/commit/74f669c)
- M1 Live Probe & Node Routing: [`a89cebc`](https://github.com/MahadImran/psx-research-lab/commit/a89cebc)
**Historical GitHub Actions Live Run ID:** `41368820539` (Status: `SUCCESS`; awaiting M1 independent verification)
**Repositories:**
- Application Repo: [MahadImran/psx-research-lab](https://github.com/MahadImran/psx-research-lab) (**PUBLIC**)
- Durable Archive Repo: [MahadImran/psx-research-data](https://github.com/MahadImran/psx-research-data) (**PRIVATE**)

---

## 1. Historical Summary

Initial M0/M1 scaffolding established monorepo directory contracts, shared schemas, Cloudflare Workers API skeleton, financial terminal skeleton, Python collector service, circuit breakers, request budget fuses, and doctor scripts under a \$0 recurring spend posture.

A historical bounded, read-only probe was executed on a GitHub-hosted Ubuntu runner (`run ID: 41368820539`), querying `dps.psx.com.pk` during an off-session window.

---

## 2. Historical GitHub-Hosted Probe Metadata (Sanitized)

Executed on GitHub Actions Ubuntu 24.04 runner (`2026-11-02` off-session):

| Endpoint | Target | HTTP Status | Records | Latency | SHA-256 (prefix) | Observed Schema / Notes |
|---|---|---|---|---|---|---|
| **Symbol Directory** | `/indices/ALLSHR` (Fallback) | `200 OK` | 559 | 7,030 ms | `5a44bb7f21f5...` | `symbol`, `name`, `sectorName`, `isETF`, `isDebt` |
| **Market Snapshot** | Whole-market derived snapshot | `2026-11-02` | 559 | 3,874 ms | `0ad4d42070b8...` | `symbol`, `current`, `change`, `volume`, `name` |
| **Daily Bars (EOD)** | `/timeseries/eod/OGDC` | `404 Not Found` | 0 | 0.0 ms | N/A | Unavailable outside trading hours or route change |
| **Daily Bars (EOD)** | `/timeseries/eod/ENGRO` | `404 Not Found` | 0 | 0.0 ms | N/A | Unavailable outside trading hours or route change |
| **Market Indices** | `/indices` | `200 OK` | 18 | 1,177 ms | `249fcfc29ec1...` | `Index`, `High`, `Low`, `Current`, `Change`, `% Change` (raw values redacted to private archive) |
| **Intraday Ticks** | `/timeseries/int/OGDC` | `404 Not Found` | 0 | 0.0 ms | N/A | Market session closed (Mon 05:45 AM PKT) |

---

## 3. Upstream Data Discovery & Engineering Notes

1. **PSX Node Discovery & Health Probe:**
   - The upstream library `psx-dps` pinned its health check to `PROBE_PATH = "/data/symbol-position"`.
   - On active PSX IP, `/data/symbol-position` returned `404 Not Found`, causing `psx-dps` to falsely assume the node was dead (`NoHealthyNode`). Updating the probe path to `/indices` restored connectivity.
2. **Constituent Fallback for Symbols & Snapshot:**
   - Outside trading hours, `/symbols` and `/market-watch` returned `404`; `/indices/ALLSHR` returned 559 constituent entries. Independent endpoint/coverage verification continues in `M1-01` and `M1-04`.
3. **Timeseries Route Session Sensitivity:**
   - `/timeseries/eod/{symbol}` and `/timeseries/int/{symbol}` returned 404 while closed (`05:45 AM PKT`). 404s do not trip the 120s circuit breaker.
4. **Request Budget Used:**
   - Bounded probe executed 3 outbound HTTP calls against the 250 requests/24h safety fuse.

---

## 4. Historical Verification Snapshot (Superseded by M0-01..M0-04)

- At commit `a89cebc`, Vitest reported `12 passed` and Pytest reported `14 passed`.
- As of `M0-04` (`2026-12-30`), the reconciled offline suite reports `21 passed` (Vitest), `75 passed` (Pytest), and `9 passed` (`test_autodev_coord.py`). See [M0_ACCEPTANCE.md](M0_ACCEPTANCE.md).

---

## 5. Unavoidable Cloud Limitations

1. **GitHub Actions Schedule Jitter:** GitHub cron triggers are best-effort and may delay or skip runs. Schedules target non-zero minutes and Cloudflare Cron watchdog flags stale data rather than creating retry storms.
2. **Current-Session Intraday Expiration:** PSX intraday tick buffers clear after session turnover; uncollected intraday ticks cannot be fabricated.
3. **Cloudflare Free 10ms CPU Limit:** Heavy backtesting executes in the browser Web Worker; Workers handle routing, auth, and bounded D1 lookups only.

---

## 6. Authoritative Setup & Next Milestone Gates

For current setup and secret names (`CLOUDFLARE_CLIENT_ID`, `CLOUDFLARE_CLIENT_SECRET`, `DATA_REPO_TOKEN`, `INGEST_HMAC_SECRET`, `HEALTHCHECKS_PING_URL`), follow [SETUP.md](SETUP.md) and [COST_LIMITS.md](COST_LIMITS.md). M1 (`M1-01`–`M1-05`) and M2 (`M2-01`–`M2-12`) must pass independent lead acceptance before M3 deployment or scheduled collection begins.

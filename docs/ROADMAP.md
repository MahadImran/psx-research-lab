# PSX Research Lab — Delivery Roadmap

> **Current operating policy (2026-12-30):** Read [AGENTS.md](../AGENTS.md), the [mandatory repository skill](../.agents/skills/autonomously-code-this/SKILL.md), and [current task coordination instructions](autodev/STATE.md) before work. The owner has delegated all routine technical and milestone approvals to the lead AI. Independent acceptance of **M2-12** on `2026-12-30` **automatically unlocks M3 (`M3-01`)**. Private free-tier provisioning, deployment, and collection scheduling remain strictly dependency-gated inside M3. No paid services, unauthorized public third-party data release, destructive operations, or bypass of missing access are permitted.

## Milestone Overview

### M0: Repository, Monorepo Scaffolding, and Cloud Architecture (**ACCEPTED BY LEAD — DONE**)
- [x] Dual-repository boundary: `MahadImran/psx-research-lab` (**PUBLIC**) and `MahadImran/psx-research-data` (**PRIVATE**, `0` workflows) (`M0-02`).
- [x] Monorepo structure (`apps/web`, `apps/api`, `services/collector`, `packages/shared`, `docs`) and architecture/cost/threat contracts (`M0-01`, `M0-03`).
- [x] Reproducible lockfiles: exact `==` Python pins in `services/collector/requirements.txt`, `--frozen-lockfile` pnpm, 14/14 40-char SHA-pinned GitHub Actions across 5 workflows (`M0-01`).
- [x] Vendored `psx-dps` commit pin (`02001d8b744aeabe284513cd6a9898d7f7189561`, MIT) verified (`M0-01`).
- [x] Zero-dollar cost model verified (`docs/COST_LIMITS.md`, `M0-03`).
- [x] Gate sign-off: [M0_ACCEPTANCE.md](M0_ACCEPTANCE.md) (`M0-04`, `d84050e`).

### M1: Source Adapter Abstraction, Calendar, Quarantine & Live Probe (**ACCEPTED BY LEAD — DONE**)
- [x] Adapter inventory, cache/fixture isolation, and non-zero-substitution `ALLSHR` fallback (`M1-01`, `7233721`).
- [x] `Asia/Karachi` calendar with Friday split, data-driven holiday/Ramadan overrides, timestamp validity, and off-session labeling (`M1-02`, `4dd221a`).
- [x] Direct pipeline `QuarantineAuditor` enforcement (`NaN`/`±Inf`/`bool`/geometry/duplicates) and hardened Zod schemas (`M1-03`, `934f563`).
- [x] Representative daily/intraday normalization (`high`/`low` nullable `GRADE_B`, monotonic `sequenceId`, `NoData` cooldown isolation) (`M1-04`, `1a11750`).
- [x] Live bounded hosted probe Run [`52654344935`](https://github.com/MahadImran/psx-research-lab/actions/runs/52654344935) (6/6 `actual_upstream | OFF_SESSION_PRIOR_DATA`) (`M1-05`, `9ef8f67`).
- [x] Gate sign-off: [M1_ACCEPTANCE.md](M1_ACCEPTANCE.md) (`M1-05`, `9ef8f67`).

### M2: Persistent Concurrency, Exact Raw Archive, Local D1 Atomicity & Gate (**ACCEPTED BY LEAD — DONE**)
- [x] Fenced monotonic `lease_epoch`, unique `runner_id`, operation-specific `_cas_update`, and `flock` + `fsync` atomic local state (`M2-01`, `d81d373`).
- [x] UTC-safe `Retry-After` cooldown, pre-socket enforcement in `Transport`/`PSXTokenProvider`, and atomic `node.json` (`M2-02`, `1a09a3f`).
- [x] Exact raw-byte `.raw.gz` capture with distinct `raw_sha256` / `semantic_sha256` / `compressed_sha256` (`M2-03`, `3bda559`).
- [x] Same-read-SHA cumulative manifest CAS, strict `cycles` schema, corrupt forensics, and superseded readback (`M2-04`, `0d64d2f`).
- [x] Independent semantic dedup keys (`source:endpoint:date:session`), post-manifest advance, and archive recovery without refetch (`M2-05`, `a847b9e`).
- [x] Truthful Healthchecks/CLI semantics, dry-run zero-ping, and `urlsplit`/UUID redaction (`M2-06`, `56921f7`).
- [x] Epoch `.astimezone(PKT_ZONE)` fix, zero-coercion-free `EODReconciler` with revision history, and `.raw.gz` verifier (`M2-07`, `cdf5e31`).
- [x] HMAC v2, 32-char secret floor, `5 MiB` stream cap, D1/SQLite `PRIMARY KEY` nonce atomicity, and real `node:sqlite` tests (`M2-08`, `edb1c21`).
- [x] Zero `INSERT OR REPLACE`, atomic `data_publications` pointer, `ingestion_id`-scoped activation, code-unit sorting, and `ACCEPTED`-only reads (`M2-09`, `284fbea`).
- [x] Offline zero-network `scripts/restore_archive.py` / `.sh` with strict digests & immutable revisions (`M2-10`, `f1d5dce`).
- [x] Live two-run hosted archive acceptance (`52699052084`, `52699197832`), 3 real live bug fixes (`85ce70e`, `83df383`, `390f6c2`), and `15/15` chaos scenarios (`M2-11`, `d591cf7`).
- [x] Consolidated foundation acceptance package & independent gate review: [FOUNDATION_ACCEPTANCE_PACKAGE.md](FOUNDATION_ACCEPTANCE_PACKAGE.md), [M2_ACCEPTANCE.md](M2_ACCEPTANCE.md) (`M2-12`).

---

### GATEWAY: FOUNDATION TECHNICAL ACCEPTANCE — **PASSED (2026-12-30)**
> [!NOTE]
> **M0–M2 passed independent engineering acceptance (`M2-12`). Milestone 3 (`M3-01`) is unlocked automatically.**
> Zero cloud deployments or unattended schedules exist yet. Before the first M3 deployment, clear `triggers.crons = ["45 * * * *"]` from `apps/api/wrangler.toml` and complete `M3-01` prerequisites (incl. owner-only dashboard billing confirmations listed in [COST_LIMITS.md](COST_LIMITS.md)).

---

### M3: Protected Free Cloud, Continuous Trustworthy Data (**UNLOCKED — NEXT**)
- [ ] `M3-01`: Deployment plan, free-tier limit verification, and `wrangler.toml` pre-deploy hygiene.
- [ ] `M3-02`: D1/KV migrations, shared coordination cutover, and 2× budget reservation tightening.
- [ ] `M3-03`: Cloudflare Access, Worker secrets, private deployment, and live authz/HMAC tests.
- [ ] `M3-04`: End-to-end archive publish to D1/KV/reader APIs (`collector.yml` live verification).
- [ ] `M3-05`: Bounded coverage-aware backfill (plus `FR-19` intraday epoch & `FR-21` quarantine audits).
- [ ] `M3-06`: Cloud data health & Healthchecks missed-run alert drill.
- [ ] `M3-07`: Daily encrypted D1 exports & isolated restore drill.
- [ ] `M3-08`: Controlled Karachi-session collection schedule.
- [ ] `M3-10`: Verified online **USD/PKR** rate provider (`R-23`, no fallback rate ever).
- [ ] `M3-09`: M3 cloud gate review (unlocks M4).

### M4: Quantitative Financial Terminal & Deterministic Backtesting (DEPENDENCY-GATED: `M3-09`)
- [ ] `M4-01`–`M4-03`: Responsive terminal shell (2–3 theme options, default best), market board, stock detail & charts.
- [ ] `M4-04`–`M4-10`: Strict `ExperimentSpec`, calendar/features, event simulation engine, rules, corporate actions/FX/CPI, metrics, Web Worker.
- [ ] `M4-11`–`M4-12`, `M4-14`: Manual builder/export, persistence/Data Health/Admin, **USD ↔ PKR converter UI (`R-23`)**.
- [ ] `M4-13`: M4 gate review (unlocks M5).

### M5: Gemini Conversational Research Compiler (DEPENDENCY-GATED: `M4-13`)
- [ ] `M5-01`–`M5-06`: Verified unbilled Gemini gateway, atomic D1 quotas, NL-to-`ExperimentSpec` compiler, immutable revision graph, chat UI, live bounded acceptance.

### M6: Resilience, Security, Zero-Cost Proof & Portfolio Delivery (DEPENDENCY-GATED: `M5-06`)
- [ ] `M6-01`–`M6-06`: Outage/missed-run drills, optional Worker fallback feasibility, disaster recovery drills, security/cost review, portfolio docs/demo, final acceptance.

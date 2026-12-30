# Milestone 2 (M2) Acceptance & Verification Document

**Milestone:** M2 — Durable Archive, Fenced Coordination, Local Transactional Ingestion, Restore/Replay & Foundation Gate
**Status:** ACCEPTED BY LEAD (`M2-01`–`M2-12` DONE; unlocks M3 automatically)
**Verification Date:** `2026-12-30 UTC` (reconciling historical `2026-11-03` baseline)
**Integrated Baseline (`main` pre-M2-12):** `d591cf78873bcc2334b13773299cade40b1b569e`
**Sign-off Criteria:** Fenced monotonic lease epochs & CAS concurrency, pre-socket cooldown propagation, exact raw-byte `.raw.gz` archival, same-read-SHA cumulative manifests, independent semantic dedup & recovery, truthful Healthchecks/CLI semantics, hardened HMAC v2 + atomic local SQLite D1 ingestion/isolation, offline zero-network restore/replay, live two-run hosted acceptance verification, and independent M2-12 foundation gate review.

---

## 1. M2 Task Completion Matrix (11/11 Predecessors DONE)

| Task | Integrated SHA | Summary | Evidence |
| :--- | :--- | :--- | :--- |
| **M2-01** | `d81d373` | Unique `runner_id`, monotonic `lease_epoch`, operation-specific `_cas_update`, `flock` + `fsync` atomic local state | [M2-01.md](autodev/evidence/M2-01.md) |
| **M2-02** | `1a09a3f` | UTC-safe `Retry-After` cooldown, pre-socket enforcement in `Transport` & `PSXTokenProvider`, atomic `node.json` | [M2-02.md](autodev/evidence/M2-02.md) |
| **M2-03** | `3bda559` | Thread-local exact raw HTTP byte capture into `.raw.gz`, distinct `raw`/`semantic`/`compressed` SHA-256 | [M2-03.md](autodev/evidence/M2-03.md) |
| **M2-04** | `0d64d2f` | Same-read-SHA manifest CAS + HTTP 409/422 retry, strict `cycles` schema, remote/local corrupt forensics, superseded readback | [M2-04.md](autodev/evidence/M2-04.md) |
| **M2-05** | `a847b9e` | Independent `source:endpoint:date:session` semantic dedup, post-manifest advance, `recover_pending_cycles()` without refetch | [M2-05.md](autodev/evidence/M2-05.md) |
| **M2-06** | `56921f7` | Dry-run zero-ping, `NO_DATA` fail, truthful statuses, `urlsplit`/UUID redaction, exact CLI exit codes | [M2-06.md](autodev/evidence/M2-06.md) |
| **M2-07** | `cdf5e31` | Epoch `.astimezone(PKT_ZONE)` fix, zero-coercion-free `EODReconciler` + revision retention, `.raw.gz` archive verifier | [M2-07.md](autodev/evidence/M2-07.md) |
| **M2-08** | `edb1c21` | HMAC v2 signing, 32-char secret floor, `5 MiB` stream cap, D1/SQLite `PRIMARY KEY` nonce atomicity, Zod `.strict()`, `10` SQLite tests | [M2-08.md](autodev/evidence/M2-08.md) |
| **M2-09** | `284fbea` | Zero `INSERT OR REPLACE`, `data_publications` atomic pointer, `ingestion_id`-scoped activation, code-unit sorting, `ACCEPTED`-only reads, `9` SQLite tests | [M2-09.md](autodev/evidence/M2-09.md) |
| **M2-10** | `f1d5dce` | Zero-network `scripts/restore_archive.py` / `.sh`, mandatory digests, quarantined-row skip, immutable revisions (`60.21 ms` / `2.16 ms`) | [M2-10.md](autodev/evidence/M2-10.md) |
| **M2-11** | `d591cf7` | Fixed 3 live bugs (`85ce70e`, `83df383`, `390f6c2`), `15/15` chaos tests, two consecutive live `REGULAR_SESSION` hosted archive runs | [M2-11.md](autodev/evidence/M2-11.md) |
| **M2-12** | *(this branch)* | Consolidated acceptance docs, R-01–R-12 traceability, raw-quote redaction, independent gate review | [M2-12.md](autodev/evidence/M2-12.md) |

---

## 2. Live Hosted Verification Evidence (`M2-11` on `390f6c2`)

- **Run 1 (`REGULAR_SESSION`):** [`52699052084`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699052084) (Job `163093768153`, `2026-12-30T06:59:02Z`)
  - Runner `gha-52699052084-4da2aecc`, epoch `4`, `budgetBefore=226`, `budgetSpent=12`, `budgetRemaining=214`.
  - Archived `indices_live` (`17/18` valid); 4 identical shards skipped idempotently (`market_snapshot_live` `488/489`, `eod_OGDC` `1238`, `eod_ENGROH` `1221`, `intraday_OGDC` `1089`).
  - Cumulative `manifests/2026-12-30.json` grew `8,033 -> 9,173` bytes. Immutability rejection & idempotency passed.
- **Run 2 (`REGULAR_SESSION`):** [`52699197832`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699197832) (Job `163094264704`, `2026-12-30T07:00:09Z`)
  - Runner `gha-52699197832-e33ed431`, epoch `5`, **`budgetBefore=214`** (exact persistence from Run 1), `budgetSpent=12`, `budgetRemaining=202`.
  - Updated live shards archived (`indices_live` `17/18`, `market_snapshot_live` `488/489`, `intraday_OGDC` `1131` ticks — up from `1089`); unchanged EOD skipped idempotently.
  - Cumulative `manifests/2026-12-30.json` grew **`9,173 -> 10,552` bytes**. Immutability rejection & idempotency passed.
- **Budget Continuity Across 5 Fresh Runners:** `250 -> 244 -> 238 -> 226 -> 214 -> 202` (epochs `1 -> 2 -> 3 -> 4 -> 5`).
- **Legacy Reconciliation:** Prior `2026-11-03` Run `41687650867` (`95903756`) wrote parsed `.json.gz` artifacts before M2-03/M1-03; preserved as legacy and **not** relabeled as raw bytes.

---

## 3. Current Offline Suite Results (`M2-12` on `d591cf7`)

- `services/collector` `pytest -q`: **222 / 222 passed** (`14.87s`, incl. `15/15` adversarial chaos scenarios in `test_adversarial_failures.py`, see [FAILURE_TEST_REPORT.md](FAILURE_TEST_REPORT.md)).
- `pnpm install --frozen-lockfile && pnpm lint && pnpm typecheck && pnpm test && pnpm build`: **PASS** (`40 / 40` Vitest: `6` `@psx/shared`, `33` `@psx/api` incl. `19` real `node:sqlite` D1 emulator tests, `1` `@psx/web`).
- `python3 -m unittest discover -s scripts/tests -p 'test_autodev_*.py'`: **89 / 89 passed** (`29.254s`).
- `bash scripts/doctor.sh` (authenticated `gh`): **PASS**.
- Hosted CI on `d591cf7`: Run [`52699704500`](https://github.com/MahadImran/psx-research-lab/actions/runs/52699704500) **success**.

---

## 4. Residual Findings & M3 Carry-Forwards

Non-blocking items tracked in [FOUNDATION_RISK_REGISTER.md](FOUNDATION_RISK_REGISTER.md):
- `FR-19`: Live `intraday_OGDC` epoch 5h offset yields conservative `STALE_DATA` classification (fail-closed; verify before M3 live intraday alerting).
- `FR-20`: Conservative 2× budget reservation (`12` reserved per `6` actual requests; tighten in M3).
- `FR-21`: Inspect 2 quarantined live rows (`1/18` indices, `1/489` snapshot) without weakening validation.
- `FR-22`: Clear `apps/api/wrangler.toml` `triggers.crons = ["45 * * * *"]` before first M3 deploy.
- `collector.yml` live/dry-run dispatch (unit-tested M2-06) and live `POST /historical` reconciliation remain deferred to M3.

---

## 5. Milestone 2 Acceptance Decision

**Status: ACCEPTED BY LEAD (`2026-12-30 UTC`)**
Under the owner's delegated technical approval policy (`AGENTS.md`), Milestone 2 (`M2-01`–`M2-12`) passes independent engineering review and **automatically unlocks Milestone 3 (`M3-01`)**.

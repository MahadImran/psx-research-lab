# Milestone 0 (M0) Acceptance & Verification Document

**Milestone:** M0 — Foundation, Environment, $0.00 Cloud Boundary, and Tooling
**Status:** ACCEPTED BY LEAD (`M0-01`–`M0-04` DONE; unlocks M1)
**Verification Date:** 2026-12-30 UTC (reconciling historical 2026-11-03 report)
**Sign-off Criteria:** Zero-dollar hosting contract, repository boundary separation, supply chain pinning, reproducible test runner, secret isolation.

---

## 1. M0 Scope & Objectives

Milestone 0 establishes the bedrock infrastructure and operational environment for PSX Research Lab under strict zero-dollar cost and private-first data constraints:
- Monorepo directory topology separating apps, shared schemas, and background services.
- Deterministic TypeScript (Node 24 / pnpm 10) and Python (Python >= 3.11; verified locally on 3.14.10) toolchains with locked dependencies and SHA-pinned GitHub Actions.
- Strict isolation between public application code (`MahadImran/psx-research-lab`, `PUBLIC`) and private raw data archives (`MahadImran/psx-research-data`, `PRIVATE`).
- Least-privilege CI workflow permissions (`permissions: contents: read`), secretless PR execution, and fail-closed credential handling with no config defaults.
- Complete documentation of architecture decisions, cost models, threat boundaries, and operating runbooks.

---

## 2. Requirement Verification Matrix

| Requirement | Specification Contract | Implementation & Evidence | Status | Verification Evidence |
|---|---|---|---|---|
| **Zero-Dollar Budget (R-01, R-09)** | Exactly $0.00 recurring cloud spend; unattended collection/deploy disabled through M2. | `docs/COST_LIMITS.md`, `docs/ADRS.md`, `apps/api/wrangler.toml`, `docs/autodev/evidence/M0-03.md` | **VERIFIED** | `M0-03` (`03e21e00`): Gregorian 400-yr max-weekday & projection math (1,300 <= 1,500 min/mo ceiling), 5/5 workflows manual-only/no deploy, `wrangler.toml` placeholder bindings (cron `45 * * * *` gated before first M3 deploy). |
| **Repository Separation (R-02)** | Public code repo, strictly private data archive repo. | `gh repo view`, `data/fixtures/README.md`, `probe-output/README.md`, `docs/autodev/evidence/M0-02.md` | **VERIFIED** | `M0-02` (`00cb3059`): `psx-research-lab` confirmed `PUBLIC`, `psx-research-data` confirmed `PRIVATE`; fixtures marked synthetic-only; `probe-output/` verified metadata-only. |
| **Monorepo & Reproducible Toolchain (R-12)** | Locked pnpm & Python deps, immutable GitHub Action SHAs, reproducible offline CI. | `package.json`, `pnpm-lock.yaml`, `Makefile`, `services/collector/requirements.txt`, `.github/workflows/*.yml`, `docs/autodev/evidence/M0-01.md` | **VERIFIED** | `M0-01` (`6517d111`): `pnpm install --frozen-lockfile`, exact `==` Python pins in `requirements.txt` (Requires-Python compatible >=3.11), 6 GitHub Actions pinned by 40-char SHAs across 5 workflows, `make probe` offline target. |
| **Secret Isolation (R-07, R-12)** | Zero committed secrets, fail-closed auth, no secret-bearing PR execution. | `.gitignore`, `docs/THREAT_MODEL.md`, `docs/RISK_REGISTER.md`, `docs/SETUP.md` | **VERIFIED** | `M0-02` (`00cb3059`): read-only repo/history scan clean; all 5 workflows `permissions: contents: read`; `ci.yml` secretless; no hardcoded fallback secrets. |
| **Third-Party Licensing (R-02, R-12)** | Permissive open-source licenses and verified pin. | `services/collector/src/collector/vendor/psx_dps/COMMIT_PIN`, `LICENSE` | **VERIFIED** | `M0-01`: `COMMIT_PIN` (`02001d8b744aeabe284513cd6a9898d7f7189561`) matches upstream `umairsandhu/psx-dps` HEAD; MIT `LICENSE` verified byte-for-byte. |

---

## 3. Independent Lead Verification Results (2026-12-30, M0-04)

Executed against integrated `main` (`03e21e001035fb87f363dece068e4e23264c2b8e`) in isolated worktree:
- `bash scripts/doctor.sh` -> **PASS**
- `pnpm install --frozen-lockfile` -> **PASS**
- `pnpm lint` -> **PASS**
- `pnpm typecheck` -> **PASS**
- `pnpm test` -> **PASS** (`21 / 21` Vitest tests: `6` `@psx/shared`, `1` `@psx/web`, `14` `@psx/api`)
- `pnpm build` -> **PASS** (`@psx/web` `tsc && vite build`, local emitted `.js` cleaned via `make clean` / tracked for M4 `noEmit`)
- `cd services/collector && python3 -m pytest -v` -> **PASS** (`75 / 75` tests)
- `python3 -m unittest discover -s scripts/tests -p test_autodev_coord.py -v` -> **PASS** (`9 / 9` tests)
- `make probe` -> **PASS** (offline `FixtureAdapter`, output written to temp dir)

(Historical CI baseline reference: GitHub Actions run `41687349531` / `41385970867` on prior baseline.)

---

## 4. Residual Risks & Deferred Follow-Ups

- Account-wide GitHub billing usage (`users/MahadImran/settings/billing/usage`), Cloudflare Free/Access inventory, Healthchecks.io Hobbyist check, and Gemini unbilled project quotas require redacted owner confirmation before M3/M5 cloud enablement (`docs/COST_LIMITS.md`).
- Historical docs (`docs/FOUNDATION_ACCEPTANCE_PACKAGE.md`, `docs/M1_ACCEPTANCE.md`, `docs/DATA_QUALITY_AUDIT.md`) still carry `2026-11-02`/`2026-11-03` sample quote values (tracked for `M1-01`/`M1-05`/`M2-12`), and `apps/web/src/App.tsx` displays synthetic placeholder quotes without an explicit synthetic banner (tracked for `M4`).
- `apps/web/tsconfig.json` lacks `"noEmit": true` (tracked for `M4`).

---

## 5. Milestone 0 Acceptance Decision

**Status: ACCEPTED BY LEAD (2026-12-30 UTC)**
Under the owner's delegated technical approval policy (`AGENTS.md`), Milestone 0 (`M0-01` through `M0-04`) passes independent lead verification and unlocks Milestone 1 (`M1-01`).

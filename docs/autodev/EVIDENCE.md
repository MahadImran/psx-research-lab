# Evidence ledger — append-only

Each accepted task needs actual evidence tied to exact code SHA and reviewed by lead. Do not call a fixture/mock a live run, confuse CI success with all acceptance criteria, or accept a self-authored report on its own. Never commit raw market data, private archive contents, user data, secret values or unsanitized logs to this public file. Existing detailed foundation reports remain preserved as historical records.

## 2026-12-29 — planning checkpoint (no task signed off)
- Reviewer: Codex interactive lead; no code implementer invoked for planning.
- Baseline: [a7131e5d99a696105f0abf760cc1ae9ca9e19f8c](https://github.com/MahadImran/psx-research-lab/commit/a7131e5d99a696105f0abf760cc1ae9ca9e19f8c).
- Inspected: GitHub repository metadata, main/tree, original Master Spec/coding checklist, docs/FOUNDATION_ACCEPTANCE_PACKAGE.md, FOUNDATION_HANDOFF.md, FOUNDATION_AUDIT.md, DATA_QUALITY_AUDIT.md, ROADMAP.md, probe report, workflows, actual pipeline/archive/persistent budget/API/strategy schema.
- Observed: public code on main; collector and backup manual-only; backup scaffold; foundational implementation exists, but specific unresolved verification leads listed in STATE.md. Earlier agent says private vault and live archive proof; do not conflate that with independent verification today.
- Test commands: NOT RUN (documentation task only). No fresh PSX calls, no paid service, no deployment or collection schedule enabled. Outcome: roadmap created; M0-01 next. Foundation sign-off NOT granted.

### Prior evidence references (historical, revalidate relevance, actual logs and commit)
- [Live bounded probe 41696589374](https://github.com/MahadImran/psx-research-lab/actions/runs/41696589374), report says 6 endpoint successes and daily/intraday samples; off-session timestamp; actual budget/log validation outstanding.
- [Live archive verification 41687650867](https://github.com/MahadImran/psx-research-lab/actions/runs/41687650867), report claims 10 steps, snapshot/indices private archive and hash readback, idempotency/tamper test.
- [CI run 41688684768](https://github.com/MahadImran/psx-research-lab/actions/runs/41688684768), previous agent reports 71 Python/19 TypeScript tests; later foundation report claims 75/21; confirm actual latest relevant tests.
- [CI run 41687349531](https://github.com/MahadImran/psx-research-lab/actions/runs/41687349531), earlier foundation evidence.
- [Manual collector 41386086661](https://github.com/MahadImran/psx-research-lab/actions/runs/41386086661), reported market-closed clean skip; not proof of live active session collection.
- See [foundation acceptance package](../FOUNDATION_ACCEPTANCE_PACKAGE.md), [foundation audit](../FOUNDATION_AUDIT.md). Status: historical evidence, not automatic DONE.

## Entry template (append)
- UTC / task / implementer & independent reviewer:
- Reviewed code SHA / merged ref:
- Scope and requirement IDs:
- Exact commands and actual PASS / FAIL / NOT RUN, CI workflow/run/job link:
- Direct evidence for required test or authorized external integration (sanitized):
- Known limitations / open blockers / risk disposition:
- Acceptance decision (DONE / REVIEW / PARTIAL / BLOCKED / READY_FOR_OWNER):

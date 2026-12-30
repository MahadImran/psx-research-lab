# PSX Research Lab — shared agent instructions

Applies to Codex, Antigravity, their implementers/reviewers, and every directory unless a more specific instruction applies. The public code repository is `MahadImran/psx-research-lab`; the data vault `MahadImran/psx-research-data` is private. GitHub, not either agent's conversation or local filesystem, is the source of truth.

## Read before making any changes
1. [Master technical specification](PSX_RESEARCH_LAB_MASTER_SPEC.md) (original scope).
2. [Product requirements](docs/autodev/REQUIREMENTS.md) (complete current scope and amendments).
3. [Work packages](docs/autodev/TASKS.md) (ordered IDs, dependencies, acceptance criteria).
4. [Current state](docs/autodev/STATE.md), [handoff](docs/autodev/HANDOFF.md), [evidence ledger](docs/autodev/EVIDENCE.md).
5. [Autonomous coding protocol](docs/autodev/AUTONOMOUS_CODING.md). The owner's command **“autonomously code this”** means execute that protocol, not merely describe a plan. A platform skill installation is not required to read or follow this repository protocol.

## Hard constraints
- M0–M2 foundation is a **candidate awaiting independent acceptance and owner sign-off**. No M3 implementation/deployment, Cloudflare provisioning, or scheduled collection/backup until the owner explicitly unlocks M3. Local foundation API integrity tests/fixes are M2, not deployment.
- Code may be public; market archives, credentials, user/research data, and private serving must not be public. No raw datasets, sensitive logs, or secrets in PRs, fixtures, reports, or messages. Use synthetic fixtures.
- Recurring infrastructure/API spend must be $0; no paid fallback, personal hardware, paid hosts, paid runners or billing upgrades. Verify provider limits before enabling any service; fail closed at ceilings.
- Do not exceed the shared PSX request fuse, bypass source blocks, or make user-facing API requests scrape upstream. Follow the master spec's data integrity, deterministic backtesting and AI constraints.
- One active lead session at a time (Codex OR Antigravity); delegate one bounded package at a time to a sub-agent if supported. Lead reviews, independently tests, rejects/returns defects, and accepts only with evidence. No self-certified completion.
- Keep `main` runnable. Preserve pre-existing work. No force push, destructive migration, unauthorized secret/account changes, or widening data exposure.
- Checkpoint immediately at task claim, after each coherent change, before lengthy verification, and at handoff; publish verified refs. Stop early when usage is low/unobservable per the protocol.

Only request owner intervention for real credentials/account, paid/irreversible/security or milestone-gate decisions, unavoidable missing capability, or insufficient quota to safely continue. Otherwise resolve defects autonomously. Do not ask for repeated routine approvals.

# Unattended AutoDev supervisor — engineering verification

Date: 2026-12-29 (America/Chicago). Development tooling only, separate from product runtime milestones and collection scheduling.

## Observed problem
The remote coordination ledger records M2-03 DONE at 3bda55979df888ae0c2c040d1ff6403fb23e2220 and no open claims. Antigravity reported its intentional 14.93% reserve pause while Codex's primary window was reported at 93%, sending a handoff but ending its lead turn. A GitHub mailbox and one-shot CLI do not themselves schedule inactive providers. Owner required opt-in deterministic control and explicit stop reasons, either or both providers, timed or until-stopped use.

## Independent hosted verification
- Read-only quota adapter suite: 21/21 tests (synthetic Antigravity JSON, fake Codex stdio RPC, both windows, exhausted vs unknown, auth/paid credit safeguards, timeouts).
- Supervisor suite: 20/20 tests (fixture quota, disjoint tasks, duplicate lock and foreign claims, disabled provider, quota wait/resume, auth/unknown, per-run stop, fixed mailbox STOP_ALL and stale stop, deadline, no-progress exit, retained active claim/merge lock, safe peer continuation).
- Combined new test suite: 41/41.
- Existing coordinator integration suite: 9/9 (local bare Git remote, including concurrent scope locks, review/merge, recovery and pause/resume). The coordinator and test blobs match those on main at review.
- Python compilation and Bash installer syntax passed.
- Installer exercised with simulated Darwin and Git file reads in isolated temporary HOME: six command controls generated, all shell syntax valid; View Status/Stop All report no run started; no running supervisor or status created. No real auth, network billing or AI execution in this fixture.
- Review found and remediated per-worker deadline in until-stopped mode, stale STOP_ALL, retained claims, approval failure reporting, disabled-provider handling and scope for CLI launches. No product tasks were claimed, modified or marked DONE as part of this governance change.

## Local Mac verification

- The installed supervisor matched the upstream release and was idle at verification. The Antigravity CLI 1.6.5 returned authenticated usage for both quota windows. Its help text goes to stderr, which the original supervisor missed. The corrected command discovered the required flags and passed a harmless model prompt using the same session settings as a managed worker. A second bounded prompt committed a synthetic fixture from a scoped linked worktree and pushed it to a disposable local bare remote. The pushed commit was verified independently.
- Both installed Codex binaries authenticated with ChatGPT Plus and returned real short and long quota windows. Both reported spendable credits. The original verification used the policy in force at the time and reported `BILLING_BLOCKED`. Under the updated owner policy, a matching local authorization allows verified existing-credit fallback after the included quota is exhausted. Account billing settings were left as found.
- The Mac process preflight previously mistook bundled desktop helpers for independent workers. It now checks executable identity and recognizes only the verified bundled Codex transports with the expected desktop ancestry. Independent workers, older bridge scripts and foreign claims still block duplicate dispatch.
- The process drill used the real supervisor, OS subprocesses, linked worktrees and a disposable Git remote with fixture workers and simulated quota changes. It verified disjoint dispatch, peer progress during quota pause, Git checkpoint publication, reset-driven resume, the local Stop All command, and the exact mailbox stop and acknowledgement. The installed controls were also checked while OFF. No product claims, project workers, or collection jobs were started.

## Updated billing policy and live two-provider verification

- The owner authorized existing Codex credits and confirmed automatic reload is disabled. The supervisor recorded the confirmation in private account-bound state. Both CLIs exposed live allowance, and the Codex read-only adapter verified a positive existing balance with the included short window exhausted.
- The first live attempt found that the older standalone Codex CLI inherited a model that the authenticated service rejected. The supervisor now prefers the verified desktop bundle and explicitly selects a model from the authenticated CLI catalog. A harmless bundled Codex model call and the subsequent two-provider run succeeded.
- In a disposable local Git repository with the real scheduler, quota endpoints, authenticated model calls and Git coordinator, Antigravity ran on included allowance and Codex ran with verified existing-credit backing. Both leads reported native delegation. Each task had an independent review, arithmetic checks and a verified Git checkpoint before integration. Their completion automatically unlocked and dispatched a third task. The fixed mailbox Stop All was acknowledged, the third worker handed off a verified partial checkpoint, and the supervisor exited with `USER_STOP` and no active worker.
- The live run verified credit-backed dispatch under exhausted included quota. It did not measure a per-worker credit debit or force a quota reset. The disposable run did not modify any product task or production service. All 73 AutoDev tests passed locally.

## Remaining verification

Every unattended project run still requires explicit start authorization and verified billing safety. An unexpected provider or process failure can leave a claim reserved pending inspection. The older local `psx_bridge.py` is separate and must stay idle while the supervisor owns a run.

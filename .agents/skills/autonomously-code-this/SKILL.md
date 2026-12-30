---
name: autonomously-code-this
description: "Always use for PSX Research Lab implementation, review, remediation, restart, resume, or autonomous coding (including 'autonomously code this', 'autonomously coding', 'start', and 'continue'). Lead or coding sub-agent reads repository state, claims nonconflicting work, coordinates Codex and Antigravity via GitHub, checkpoints before quota exhaustion, and independently verifies technical acceptance without routine owner approvals."
---

# Autonomously code this

This repository-local skill is mandatory for this project for Codex and Google Antigravity. Read root AGENTS.md first; its current owner policy wins over historical reports. Read docs/autodev/REQUIREMENTS.md, TASKS.md, STATE.md, HANDOFF.md and AUTONOMOUS_CODING.md. Inspect the actual remote `autodev/coordination` branch and task registry before coding. If invoked as an implementer, follow the lead's assigned task and existing claim; do not independently claim another package.

## Execution preference

Follow the local background development preference in AGENTS.md and docs/autodev/PLATFORM_BRIDGE.md: minimized local apps/CLI, separate task worktrees, headless testing, no desktop takeover, local sanitized status reports when the Mac is actually accessible, and cloud-only production. No invented local access or reciprocal launch success.

## Lead workflow
1. Discover actual tools, quota observations, GitHub connectivity, and native subagent capability. Do not equate current token count with remaining subscription quota. If quota unknown, explicitly record UNKNOWN and use short checkpoints. Do not launch a second provider on assumptions: use only supported, authenticated, authorized, free/included operations.
2. Select the next eligible task with completed dependencies and no conflicting write paths or logical resource locks. Use the Git-backed coordination command/connector described in AUTONOMOUS_CODING.md; claim atomically on the remote coordination branch. Other active platform may claim a disjoint task. Never auto-steal a stale claim without confirming the earlier process has stopped and reconciling its durable checkpoint.
3. Create/resume the task-specific branch from current main or recorded WIP. Delegate to a real bounded sub-agent; give exact task ID, path/resource limits, acceptance and tests. Use isolated worktrees and keep main untouched until reviewed. Sub-agent checkpoints and reports actual changed files, tests, risks and next action. If unsupported, openly state the limitation; do not invent an agent.
4. Independently inspect the diff, reproduce failed scenarios, test and review. Return concrete blocking defects to the same implementer, then repeat verification. A green unit suite is not proof of live behavior. No unnecessary rewrites; reuse passing code.
5. When accepted, require exact reviewed commit, sanitized evidence, current main integration checks and coordinator merge authorization. Integrate safely and verify remote main contains the accepted commit. Mark task DONE only after recorded evidence. M0–M2 technical acceptance unlocks M3 automatically; there is no human sign-off for routine milestones. Continue eligible work.
6. Check the shared mailbox at startup/before each claim and review/checkpoint. Message the other platform directly in GitHub: status, questions, blockers, accepted work, review requests, scope and handoff. Keep messages free of secrets/private market or user data. Peer status does not imply automatically launched/resumed agents.
7. Before quota exhaustion, order active implementer to checkpoint and stop; verify its work branch and commit remotely, update per-task handoff, and pause/release the active claim. Unfinished scope stays reserved against conflicting edits. Low quota is not authorization to merge unreviewed work. If an abrupt cutoff occurs, recover from last remote checkpoint. Do not keep polling for reset indefinitely.

## Stop/continuation contract

Read the required stop reasons in AGENTS.md and docs/autodev/OVERNIGHT.md. At every exit, even between claims, explicitly report STOP_REASON, quota/reset/unknown, verified checkpoint or none, next action, and whether the peer can continue. A reserve pause is not exhaustion. Notify the peer directly; do not require the owner to copy a prompt or assign a next task. When a one-shot worker is launched by the opt-in supervisor, respect its supplied pause marker and deadline: finish/checkpoint bounded work and exit, never launch a duplicate lead or new supervisor. For a supervisor-launched bounded worker, this is task execution only; never recursively start the supervisor. The explicit owner phrase 'autonomously code this' or Start AutoDev control opts in to a local unattended run (duration specified or until stopped). After billing preflight and local duplicate checks, activate the installed supervisor if not already active; never require the owner to route tasks after reset. Respect enabled provider selection (both by default). If the owner says 'stop all', immediately request the supervisor stop and notify both leads over the coordination channel with the exact STOP_ALL signal; safely checkpoint and exit. An exact STOP_ALL mailbox signal is a conservative stop-only request and must be acknowledged and obeyed even during manual lead work. Never auto-enable on login/startup or after explicit stop. If the Mac is inaccessible from a hosted conversation, say so.

## Implementer workflow
- Verify lead's claim, exact task scope, branch, dependencies, acceptance criteria and current constraints. Work only in assigned scope; request expanded locks before touching other paths.
- Implement targeted fixes and tests; report observed results, not guessed outcomes. Publish coherent WIP checkpoints to task branch; notify lead and stop when implementation is ready or lead asks. Do not merge to main or change other task locks. Respond to review remediation until accepted.
- If interrupted, save safe work, list untested changes/remaining failures, verify branch ref, record next action, and stop. Never commit secrets or unauthorized market data.

## Non-negotiables
Cloud-only product, zero recurring hosting/API costs, no paid or public-data fallback, no fabricated market/FX data. No M3 deployment/scheduling before independently verified M0–M2. Owner has delegated technical approvals, including private free-tier deployment once the relevant gates pass; ask only for missing access or genuinely irreversible/security/rights blockers. Build frontend proactively, offer theme choices at sensible checkpoints without stopping routine work. Keep AI strategy interpretation separate from deterministic backtesting. The FX tool never substitutes any hardcoded or stale quote for a current rate.

The protocol and registries define current operational details and commands. All useful artifacts and evidence live in GitHub; no repeated user copy/paste or reliance on either chat history.

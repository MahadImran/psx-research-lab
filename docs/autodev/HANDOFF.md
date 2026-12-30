# Resume PSX Research Lab — agent handoff index

Date: 2026-12-29. Owner delegated all routine engineering approvals to lead agents and requested safe simultaneous cross-platform work. Foundation implementation is a candidate to verify, not a rewrite. Original M0–M2 code baseline: `a7131e5d99a696105f0abf760cc1ae9ca9e19f8c`; initial planning commit: `49368cd102c7c2f28958fddd56ea898d34fb6d5a`.

## Exact startup
1. Read root AGENTS.md and the mandatory [autonomously-code-this skill](../../.agents/skills/autonomously-code-this/SKILL.md). Fetch main.
2. Fetch `autodev/coordination` and inspect its live ledger, inbox and [owner decision revision](OWNER_DECISIONS.md). Verify and acknowledge the decision for your provider before new claims or recovery. Resolve any shared policy hold before proceeding. Read the machine registry and relevant TASKS acceptance criteria, then use the live coordinator to identify current claimants, branches, checkpoints and blockers.
3. Resume an eligible paused task from its remotely verified branch and checkpoint, or claim another eligible disjoint package. Claim or recover against the current `--policy-revision`. M3 remains gated on lead acceptance of M2-12.
4. Verify the task checkpoint and exact scope, then assign bounded implementation and independently review the result. Keep simple assignments narrow. Use fresh scoped contexts for complex implementation and review. Check the mailbox and real provider availability before scheduling further work.
5. When pausing, preserve the checkpoint branch/commit, record implementation/test details and exact next action in the coordinator and optional task checkpoint file. Release your active claim without dropping the paused task's scope reservation. Other eligible tasks remain available. If you cannot verify remote persistence, do not claim a successful handoff.

## Checkpoint record
UTC / session / platform / task / status / base main SHA / latest WIP branch & commit / verified remote yes/no / changed files and completed work / commands and PASS, FAIL, NOT RUN / failed checks and untested areas / risk / next action / actual quota or UNKNOWN. Use sanitized texts only; no secrets or private data. Record acceptance evidence by task after lead review. 

The workflow is intended to require no user copy/paste between agents. When both platforms pause, either may resume when accessible; if no authenticated launch mechanism exists, starting a fresh session still requires the user or a separately configured supported automation.

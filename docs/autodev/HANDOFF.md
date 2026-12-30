# Resume PSX Research Lab — agent handoff index

Date: 2026-12-29. Owner delegated all routine engineering approvals to lead agents and requested safe simultaneous cross-platform work. Foundation implementation is a candidate to verify, not a rewrite. Original M0–M2 code baseline: `a7131e5d99a696105f0abf760cc1ae9ca9e19f8c`; initial planning commit: `49368cd102c7c2f28958fddd56ea898d34fb6d5a`.

## Exact startup
1. Read root AGENTS.md and the mandatory [autonomously-code-this skill](../../.agents/skills/autonomously-code-this/SKILL.md). Fetch main.
2. Fetch `autodev/coordination`, inspect its ledger using the coordinator and your mailbox. Read the machine registry and relevant TASKS acceptance criteria. The coordinator—not this static handoff index—names current claimants, status, branches, checkpoint SHA, blockers and notes.
3. Resume a paused/partial eligible task from the remotely verified branch and checkpoint, or claim another eligible disjoint package. If the two agents start now with no claims, M0-01 and M0-03 may proceed in parallel. If peer already holds one, take the other or the next eligible. No M3 before lead accepts M2-12.
4. Read the task's named checkpoint in its branch, verify exact commit and work scope, then spawn bounded implementer and review. Check mailbox frequently. Do not assume agent usage or availability.
5. When pausing, preserve the checkpoint branch/commit, record implementation/test details and exact next action in the coordinator and optional task checkpoint file. Release your active claim without dropping the paused task's scope reservation. Other eligible tasks remain available. If you cannot verify remote persistence, do not claim a successful handoff.

## Checkpoint record
UTC / session / platform / task / status / base main SHA / latest WIP branch & commit / verified remote yes/no / changed files and completed work / commands and PASS, FAIL, NOT RUN / failed checks and untested areas / risk / next action / actual quota or UNKNOWN. Use sanitized texts only; no secrets or private data. Record acceptance evidence by task after lead review. 

The workflow is intended to require no user copy/paste between agents. When both platforms pause, either may resume when accessible; if no authenticated launch mechanism exists, starting a fresh session still requires the user or a separately configured supported automation.

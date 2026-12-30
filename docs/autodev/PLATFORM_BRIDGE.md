# Cross-platform communication and launch options

## What works without a computer-control interface
GitHub is the transport and scheduler of **work packages**, not an AI compute provider. Two authenticated running Codex/Antigravity lead sessions can fetch the same coordination branch, claim independent scopes via atomic Git updates, write checkpoints, read peer mailbox messages, and publish reviewed commits. No desktop clicking or copying one agent's conversations into the other is required. They continue eligible work independent of each other. The coordination script never launches an AI process and never stores credentials.

Both agents use `.agents/skills/autonomously-code-this/SKILL.md` and root AGENTS.md. Codex and Antigravity current official docs recognize repository-local `.agents/skills`:
- https://developers.openai.com/blog/skills-agents-sdk
- https://antigravity.google/docs/skills/

## Starting an inactive agent
The project cannot itself magically start a disconnected desktop or cloud AI session using GitHub commits. An active session can send a request, but if its peer is paused/offline, the peer sees it at next startup. A cross-platform launch requires a documented, authenticated execution mechanism and verified included allowance, not a shared password, raw subscription token, paid API, unofficial endpoint, or remote computer control.

Antigravity officially supports `agy -p "<prompt>" --output-format json` for one-shot headless tasks using previously authenticated CLI credentials. Codex CLI supports non-interactive `codex exec`. If BOTH executables and their authorized subscription logins exist in the same approved execution environment, either can launch a bounded peer task there via that documented CLI, then observe the durable GitHub checkpoint. Verify presence, authentication, included usage (not paid API billing), version, sandbox and tools before first launch. Use isolated branch/worktree and task claim; do not enable global permission bypass. No such shared authenticated environment is verified for this project yet.
- https://antigravity.google/docs/cli/headless/
- https://developers.openai.com/cookbook/examples/codex/workflow_review/readme/

**Recommended no-hardware option:** start Antigravity Remote Agents through its official web/app interface using the GitHub project, if your current subscription/account includes it; Google documents cloud-backed execution continuing when the laptop is offline. Run the same repository skill and coordinator. Its cloud automations can periodically start a fresh prompt for eligible plans (Google AI Pro/Ultra at the time of writing); use only already-included allowance and explicitly stop once quotas are low or all work is complete. Do not set up a paid plan or rely on a local daemon. A future development-only scheduled launch is separate from product collector scheduling and must be verified for availability/allowance, task eligibility and safeguards. Do not create indefinite loops or repeated retries when quota is exhausted.
- https://antigravity.google/docs/remote-agents/
- https://antigravity.google/docs/commands/automation/

Current capability status (2026-12-29): Codex GitHub connector and local Codex CLI are available; no Antigravity connector or `agy` executable in the current Codex host. No logged-in cross-provider command launch or subscription-quota API has been demonstrated. Do not report direct reciprocal launching as implemented. The GitHub mailbox and nonconflicting task queue are independent of that later optional integration.

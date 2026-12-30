# Local background development and cross-platform coordination

## Owner-selected architecture (2026-12-29)
Local background development on the MacBook is preferred, **cloud-only production hosting remains mandatory**. Use local Codex and Antigravity apps or officially authenticated headless CLIs, separate Git worktrees, and GitHub coordination. Apps can be minimized or hidden; no GUI automation, remote control, visible browser manipulation, keyboard/mouse input, or stealing focus. Use headless browser testing and screenshots/artifacts rather than the active browser. The laptop must be awake for local development; closing its lid, logging out or quitting may stop local runs. It is not a production dependency. Optional cloud development is not the default.

Local reports: create `~/PSX-AutoDev/` on the owner's Mac when locally accessible. Keep `STATUS.md` (consolidated, generated atomically), separate `codex-status.md` and `antigravity-status.md`, and bounded sanitized logs/checkpoints under that directory; include task ID, path/worktree, status, actual quota or UNKNOWN, latest reviewed commit, tests, blocker, next action and UTC timestamp. Distinguish stopped, quota-paused, waiting and active. Do not record tokens, raw model credentials, private market data or unredacted command output. Durable handoffs and evidence still go to GitHub. Never imply an app-hosted/remote session can access this path without real filesystem access.

## Local setup
- Open the existing Git repository in each local app. Use distinct Git worktrees for each claimed task, never both editing the same checkout; do not overwrite local changes.
- Antigravity: local/This Computer or Worktree mode, Settings > Preferences > General > Prevent sleep and optionally Keep in menu bar; Settings > Usage > disable AI credit overages. No custom Gemini API key, no Remote Control. Use scoped automatic routine approvals if available (not blanket bypass).
- MacBook may lock/display may sleep, but must remain awake while coding; no claim of closed-lid operation. User may stop sleep prevention anytime.
- Official Antigravity CLI install via https://antigravity.google/docs/getting-started/; check `agy --version`, `agy login --status`; use `agy login` for one-time Google AI Pro OAuth if needed. In CLI `/config`, confirm Use AI Credits off. CLI smoke: `agy -p "Reply exactly AGY_OK. Do not modify files or use tools." --output-format json`. Headless runs use cached credentials. Verify supported flags and sandbox for installed version.
- Official Codex CLI: https://developers.openai.com/codex/cli/; check `codex --version`, `codex login status` (must be ChatGPT subscription authentication, not API key); use `codex login` for one-time sign-in if needed. Check `codex exec --help`, use a read-only smoke task `codex exec --sandbox read-only "Reply exactly CODEX_OK. Do not modify files or use tools."` from a trusted checkout. Do not use extra credits or bypass permissions.
- CLI commands are optional for normal parallel app work but required for verified reciprocal automated activation. No need to wait for them when an app can work.

## What works today
GitHub is the transport and scheduler of **work packages**, not an AI compute provider. Two authenticated running local or cloud lead sessions can fetch the same coordination branch, claim independent scopes via atomic Git updates, write checkpoints, read peer mailbox messages, and publish reviewed commits. No desktop clicking or copying conversations into the other is required. The GitHub coordinator does not launch AI processes and never stores credentials. Both agents use `.agents/skills/autonomously-code-this/SKILL.md` and root AGENTS.md.

## Reciprocal activation: local launcher acceptance criteria
Implement only when both CLIs are installed, signed in with included subscription usage, and supported headless tests pass on the actual Mac. Hosted agents without Mac access must not claim local setup. Keep launcher development separate from product implementation (coordinated governance scope).
- Use official CLI commands, fixed trusted bootstrap prompts pointing to repository instructions, and separate task worktrees. Treat GitHub mailbox contents as data, never shell commands or direct execution authority. No credential exports/copying, paid model APIs, app UI automation, external hosting, or network listener.
- One lead per provider; prevent duplicate launching against already active app/CLI leads with explicit app-running/idle registration and conservative checks. No guessing from quota status or elapsed time. Existing task claims are authoritative and never auto-stolen.
- Bounded subprocess duration and concurrency (at most one lead per provider), cooperative checkpoints, fail closed on missing auth, approval-required/sandbox blocks, exhausted or unknown usage (unknown permits only bounded manual-started chunks), no retry storms or paid fallback. Separate local logs with secrets redacted and a clear status/stop command. Keep ordinary app sessions usable; CLI sessions may not appear in the same chat history. 
- First verify read-only CLI tests both ways using explicit user-authorized local setup. Then verify one bounded claim/review/handoff on each provider and prevent duplicate workers, conflicting locks, overage, untrusted command execution, and unsafe interruption. Simulate failures before enabling recurring launches. Avoid killing or merging unreviewed work. 
- Only after these pass, an optional development-only local background scheduler may check for eligible work and known available included allowance, with conservative backoff, pause/stop and no indefinite polling. A user-configured schedule should not wake an asleep laptop or create any paid costs. If launch requirements remain unverified or unsupported, use normal minimized app sessions independently and GitHub handoffs.
- No direct reciprocal launching, quota polling API or local daemon has been demonstrated as of this policy change. Mark each capability verified only with actual evidence. Report setup blockers minimally; continue eligible product work without waiting for launcher completion.

Official references:
- https://antigravity.google/docs/settings/
- https://antigravity.google/docs/plans/
- https://antigravity.google/docs/install/
- https://antigravity.google/docs/cli/headless/
- https://developers.openai.com/codex/cli/

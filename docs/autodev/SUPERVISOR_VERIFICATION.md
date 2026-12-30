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

## Unverified
Live Mac login, actual installed CLI payload shape/config, automatic credit reload setting (owner must confirm), sandbox/linked-worktree Git permissions, actual process start/stop and quota refresh require local smoke/real-run evidence. No Mac process was installed or activated by hosted review. No additional paid credits, API keys, default scheduler, daemon, GUI takeover, or production dependency. No hard guarantee of cooperative checkpoint under sudden provider/process failure; retained claims must remain reserved until safely recovered. Existing local psx_bridge.py is not part of this repository; this is a separate deterministic controller and must not run concurrently with it.

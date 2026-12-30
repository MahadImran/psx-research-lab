# Shared owner decisions

Codex and Antigravity share project-relevant owner decisions through the Git-backed coordination ledger. Either provider can record a decision received directly from the owner in its app. The ledger records the sanitized decision, its source reference, revision and acknowledgments on the remote `autodev/coordination` branch. Git commit history preserves earlier revisions. The coordinator uses compare-and-set updates so both leads can see the same state.

Record only what the other lead needs to apply the decision. Use an opaque reference such as an existing mailbox ID. Keep credentials, billing identifiers, private chat transcripts, market data and personal information out of the public ledger. A peer message is evidence to check against verified owner instructions. A decision record or acknowledgment does not by itself authorize a command, a purchase, a wider scope or an unattended start.

## Record and acknowledge a decision

1. When the owner gives a project-relevant instruction in either app, record a short summary and public-safe source reference with your own provider identity. The coordinator posts a revision notice to both providers' mailboxes.
2. On startup and resume, read current main, `decision-status` and your inbox from the live remote. Check the source and governing instructions. Verify your provider's acknowledgment. If it is missing or stale, acknowledge the current revision after reading it. The coordinator records which provider acknowledged the revision and clears its outstanding decision notices through that revision.
3. Before a claim or recovery, check the latest revision and your own acknowledgment again. Pass that revision with `--policy-revision`. The coordinator verifies it with the claim in the same transaction. Acknowledgments are separate for each provider, so a lead that has acknowledged a clear revision can continue even if its peer is offline.
4. Pause affected work and preserve verified checkpoints when authority, scope or funding is uncertain. For a conflict in a shared owner decision, record the conflict with `--hold`. Both providers stop claiming until a new verified owner decision explicitly resolves that revision. Then read and acknowledge the new revision. A local billing blocker pauses the affected provider under its own funding checks.

Illustrative commands from a Git-authenticated clone:

```sh
python3 scripts/autodev_coord.py decision-record --session SESSION --platform codex \
  --source PUBLIC_REFERENCE --note 'Sanitized decision received directly from the owner'
python3 scripts/autodev_coord.py decision-status
python3 scripts/autodev_coord.py inbox --session SESSION --platform codex
python3 scripts/autodev_coord.py decision-ack --session SESSION --platform codex --revision REV
python3 scripts/autodev_coord.py claim --session SESSION --platform codex --task TASK \
  --policy-revision REV --quota UNKNOWN
```

Use `decision-record --hold` with the same session, platform, source and note flags for an unresolved shared conflict. Use `decision-record --resolves REV` with a new source reference and a sanitized account of the verified resolution. Substitute `antigravity` when you are the Antigravity lead. Read exact command help and verify the resulting remote state. A superseded active claim can preserve checkpoints and pause. Resume it under the newly acknowledged revision before extending scope, recording a review or taking a new merge lock. An already-verified integration can still be recorded to release its lock.

## Governance inbox during an enabled run

Use `send --governance --to codex|antigravity` for a peer notice that must be handled before that provider's next claim. Notices about new decision revisions are classified automatically. The live coordinator lists pending message IDs separately from delivery. Reading or dispatching an inbox pass does not acknowledge a message.

During an explicitly enabled AutoDev run, the supervisor checks that list in its normal deterministic coordination poll. Affected claims and dispatch wait for the provider to handle the messages. Leads process the inbox on startup, resume and at checkpoints, acknowledge handled items and send a sanitized response when needed. A separately authorized bounded inbox verification cannot claim or recover product work. If quota, authentication, billing or stop prevents handling, status preserves the last pending count and reason. An off supervisor performs no automatic mailbox checks or model launches.

The decision and acknowledgment practices apply across both providers and can be reused in future projects. This repository's remote, registry, resource claims, deployment gates and billing authorization remain specific to their verified scope. A new project needs its own trusted repository and authority to run, spend, access data or deploy.

# Project state — start here

Updated: 2026-12-29. The owner's latest policy delegates every technical approval to lead agents. Foundation is **candidate, not yet independently accepted**. Code baseline inspected: `a7131e5d99a696105f0abf760cc1ae9ca9e19f8c` (2026-11-03); earlier planning commit `49368cd102c7c2f28958fddd56ea898d34fb6d5a`.

## Authoritative live coordination

**Fetch [autodev/coordination](https://github.com/MahadImran/psx-research-lab/tree/autodev/coordination)**. Its `docs/autodev/coordination.json` is the durable machine-readable task, claim, mailbox, checkpoint and merge-lock ledger. The latest remote main's `docs/autodev/task_registry.json` defines dependency, path and shared-resource locks. Use the coordination script or equivalent compare-and-set GitHub updates. This main-branch document is a stable baseline and policy, not a frequently rewritten status file. Never determine active ownership from this file alone.

- Initial ledger status: all 57 product packages TODO (existing code remains reusable). Initial parallel candidates: M0-01 build/CI and M0-03 cost-model audit (nonoverlapping scopes).
- M0–M2 is the only eligible engineering phase now. Complete M2-12 by independent lead review and evidence, then M3 unlocks automatically. No separate owner gate. M3–M6 remain ineligible until dependency gates pass; private Free-tier provision/deploy/schedule is authorized once relevant checks pass, not before.
- Prior collector and backup workflow schedules were commented out/manual-only; verify on resume. Do not deploy or enable unattended collection before foundation acceptance and M3 readiness.
- Owner reports DATA_REPO_TOKEN, CLOUDFLARE_CLIENT_ID, CLOUDFLARE_CLIENT_SECRET, INGEST_HMAC_SECRET and HEALTHCHECKS_PING_URL configured. Values uninspected. Cloudflare Access account setup and spending protection reported. Live deployment unverified. Ask only for real missing access; Gemini project/key only M5.
- Agent quotas are distinct from product quotas. Observe actual subscription status when available; else UNKNOWN. Codex and Antigravity can run disjoint packages at once; neither should assume it can start or monitor the other process without an authenticated launch surface.
- USD ↔ PKR is mandatory: approved online quote only, no hardcoded or stale-rate fallback for current conversion. On outage display actual last verified source/date/rate or none and disable current conversion (R-23, M3-10/M4-14).

## Open foundation verification findings (baseline, not exhaustive)

These are concrete review leads, not fixed. Confirm against current diff and reproduce; do not chase hypothetical perfection. Relevant task IDs are already in TASKS.md.
- M0-01: reported strict Python pins are `>=` in historical audit; collector workflow uses mutable action tags and unbounded pip install. Verify actual lock/install.
- M0-02: public probe/report files contain example market values; source/data rights and sanitized evidence need review; private archive and secret boundary must be confirmed.
- M1-03: pipeline builds observations using symbol + positive current, without visible comprehensive geometry/finite/coverage quarantine in that path; index adapter keys/format need verification.
- M1-04/M2-07: latest public probe lists 771 directory entries, 500 snapshot stocks, 18 indices, 1,240 OGDC daily bars, 1,223 ENGRO daily bars, 1,891 OGDC ticks. Report timestamps are outside regular trading session; probe != durable representative history verification. Historical coverage is partial; verify actual run logs and context, don't repeat broad probes.
- M2-01: generic conflict merge in persistent_budget checks competitor when both leases truthy; release with null desired lease may still clobber a new owner. Reproduce with stale release/expired reacquire; also verify SHA/state sync, cooldown merge and reservation bounds.
- M2-03: archive.stage_locally serializes parsed objects to JSON rather than exact upstream body; source byte preservation is a separate required fix.
- M2-04: daily manifest first read discards SHA then commit_file_to_archive re-reads fresh SHA; stale merged body can overwrite another update. Invalid cycles list reset and empty existing bytes treated as new. Test same-read CAS/retry and strict failure.
- M2-05: snapshot hash written before verified daily manifest; snapshot duplicate gate also skips independent indices archive. Crash/retry and changed-index tests needed; ensure retry comes from archive and no false dedup.
- M2-06: final status defaults to successful/pending even dry run/empty observations, success heartbeat unconditional in final path. Test and fix truthfulness.
- M2-09: API index writes occur during staging into unfiltered index_history; INSERT OR REPLACE can displace prior accepted bars even if publication fails; raw manifest/health reads must filter ACCEPTED. Activation digest mismatch reportedly patched latest, verify real atomic SQLite/D1-emulator behavior rather than assume. 
- M2-10/11: existing restore runbook and tests are useful but actual isolated replay + complete read isolation evidence need validation. Backup workflow is explicitly a scaffold and not proof of cloud backup (M3 task).
- Existing reports claim readiness, some counts differ (71/19 vs 75/21) and earlier documentation claims live Cloudflare edge security while deployment explicitly absent. Lead must differentiate historical claims, passing test proof, actual live deployment and current scope; consolidate with current commands and run IDs rather than another self-certified report.

Technical decisions: lead approves all routine code, infrastructure, deployment readiness, and milestone acceptance. Frontend theme choices are user feedback, not blockers; propose 2–3 alternatives and proceed with a good default. Paid infrastructure, public third-party data release, and destructive/irreversible changes are not authorized. Only genuine account/credential/permission or high-risk blockers require owner input.

## Updates
Use the coordinator's atomic operations for live claims, reviews, checkpoints, mailbox, status transitions and integration. Put detailed sanitized evidence in task-specific `docs/autodev/evidence/<ID>.md` and task handoff in task work branch `docs/autodev/checkpoints/<ID>.md` (or coordinator note for no-code tasks). Do not both edit this main-branch state file every checkpoint. Git history and work branches retain past handoffs.

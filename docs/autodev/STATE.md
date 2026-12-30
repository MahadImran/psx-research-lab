# Current project state (single source of truth)

Updated: 2026-12-29 | Initialized by Codex lead (planning/documentation only).
Baseline inspected: `main` at `a7131e5d99a696105f0abf760cc1ae9ca9e19f8c` (2026-11-03).
Original specs remain intact. No application code, runtime infrastructure or scheduling changed by this planning checkpoint.

## Gates & session ownership
- Foundation: **CANDIDATE — independent acceptance pending**. Existing M0–M2 implementation and evidence are substantial; NOT a fresh build. Owner has not signed off.
- M3: **LOCKED**. M3–M6 implementation/deployment not authorized. No Cloudflare provisioning, no live Worker deployment, no unattended collection/backup. Foundation local API fixes allowed.
- Authorized now: M0–M2 bounded code/test/review, safe rate-limited existing manual hosted validation, public code docs; no secrets or raw/private data disclosure, paid or destructive action.
- Latest inspected workflow files: collector and backup schedules commented out, workflow_dispatch only. Verify again on resume.
- Active lead: NONE (PAUSED; planning checkpoint only).
- Next task: **M0-01**.
- Active work branch: NONE. Latest remote checkpoint: this documentation commit (resolve with git log; do not mistake baseline for the checkpoint).
- Coding assistant subscription quota: UNKNOWN (no reliable quota tool exposed in this session); no code sub-agent started.
- Secrets: user reports DATA_REPO_TOKEN, CLOUDFLARE_CLIENT_ID, CLOUDFLARE_CLIENT_SECRET, INGEST_HMAC_SECRET, HEALTHCHECKS_PING_URL configured. Values uninspected; validate presence/behavior without exposing them. Cloudflare Access account setup and billing protections reported by owner, live deployment unverified. Do not ask again unless actual missing prerequisite identified. Gemini project/key later M5, not now.

## Task status ledger

All work is TODO for the new independent review system, **not** a claim existing code is missing. Reuse verified implementation and existing valid run evidence; mark DONE only after lead acceptance. Rows in TASKS.md expand exact criteria/dependencies. On resume update only changed task(s).

| Milestone | Status | Next / task status |
|---|---|---|
| M0 | Candidate, revalidate | M0-01 TODO; M0-02 TODO; M0-03 TODO; M0-04 TODO |
| M1 | Candidate, revalidate | M1-01 TODO; M1-02 TODO; M1-03 TODO; M1-04 TODO; M1-05 TODO |
| M2 | Candidate, known issues | M2-01 TODO; M2-02 TODO; M2-03 TODO; M2-04 TODO; M2-05 TODO; M2-06 TODO; M2-07 TODO; M2-08 TODO; M2-09 TODO; M2-10 TODO; M2-11 TODO; M2-12 TODO |
| M3 | BLOCKED by M2-12 owner gate | M3-01..M3-09 TODO (locked) |
| M4 | BLOCKED by M3-09 | M4-01..M4-13 TODO (locked) |
| M5 | BLOCKED by M4-13 | M5-01..M5-06 TODO (locked) |
| M6 | BLOCKED by M5-06 | M6-01..M6-06 TODO (locked) |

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

Owner decisions later: explicit M3 unlock after lead evidence; authorize provisioning/protected deployment and schedule separately; confirmation of source rights before public data release; verified unbilled Gemini before AI enable. Defaults: hourly only after evidence and gate; <=5 intraday symbols; zero recurring cloud spend.

## Future update format
Replace the active ownership fields with session ID, platform, claim UTC, task ID, base ref, work branch, latest checkpoint and quota observation. Update task ledger to IN_PROGRESS/REVIEW/PARTIAL/BLOCKED/DONE plus link to evidence. On task acceptance update next eligible task; on pause clear active lead, preserve work branch and write HANDOFF. No undocumented status transitions.

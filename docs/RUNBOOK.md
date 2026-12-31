# PSX Research Lab — Operational Runbook

## 1. Routine Verification & CLI Commands
- `bash scripts/doctor.sh`: Verify toolchain, dependencies, environment, repository visibility, and zero-cost posture.
- `pnpm test`: Run full TypeScript Vitest suite (`packages/shared`, `apps/api`, `apps/web`).
- `pytest services/collector`: Run full Python collector suite with coverage.
- Inspect market session:
  ```bash
  python -m services.collector.src.collector.cli calendar
  ```
- Inspect persistent 24h budget and active runner lease:
  ```bash
  python -m services.collector.src.collector.cli budget
  ```
- Run a dry-run collection cycle:
  ```bash
  python -m services.collector.src.collector.cli run --dry-run
  ```
- Run a forced collection cycle (bypasses out-of-market-hours calendar check):
  ```bash
  python -m services.collector.src.collector.cli run --force
  ```

## 2. Handling Upstream 429 / 503 Cooldown
1. When an upstream error occurs, `CooldownManager` records the timestamp and sets `cooldown_until`.
2. Inspect cooldown status:
   ```bash
   cat ~/.psx_cooldown_state.json
   ```
3. To view current 24-hour request count and runner lease:
   ```bash
   python -m services.collector.src.collector.cli budget
   ```
4. Never rotate IP proxies or bypass cooldowns. Wait for the cooldown window to elapse.

## 3. Investigating stale data and missed collector runs

1. Compare protected `/v1/health` with the GitHub Actions collector run list and the independent Healthchecks check. `lastAttemptUtc` is the collector's recorded start time. `lastCollectorOutcome` distinguishes a started run, a closed market, cooldown, archive or publication failures, unchanged data, and verified completion. `lastSuccessfulIngestUtc` and `lastPublishUtc` describe the latest accepted live version. The freshness age uses the stored fetch time. The exchange trading date is reported separately. `lastVerifiedSourceCycleUtc` is when D1 received a successful or verified unchanged cycle receipt.
2. `recentCollectionGapCount` counts recorded live attempts in the past 24 hours that failed, still need publication, or remained unfinished for at least 15 minutes. Market closure and lease conflict are reported separately. When `collectionGapWindowComplete` is false, the receipt limit was reached before the full window could be inspected. A job that never started leaves no D1 receipt, so check the independent monitor for a completely missed run.
3. A start ping begins Healthchecks' grace timer. Healthy publication and verified unchanged observations can send success. Expected skips use the log signal. Pending publication and failures keep the monitor from falsely reporting successful completion. Dry runs emit neither a heartbeat nor a monitor ping.
4. For archive or publication failures, inspect the outstanding cycle, recover from the verified private archive, and observe protected readback. Use the calendar, lease, request budget, and cooldown before any manual collection. The watchdog makes no upstream requests and dispatches no jobs.

### Monitoring rollout and acceptance

- Keep the production watchdog Cron Trigger and collector schedule disabled while validating staging and the independent check. Cloudflare Cron Triggers use UTC. `45 * * * *` is the existing candidate for read-only watchdog evaluation after the trigger audit and private staging test. Record execution status and confirm zero PSX calls and zero workflow dispatches. [Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)
- Match the production Healthchecks schedule to the actual M3-08 collector schedule in `Asia/Karachi`. A candidate 30-minute grace accommodates a five-minute job and queue delays. Verify the calendar and holiday exception procedure before enabling scheduled alerts. A market-closed log does not satisfy a scheduled ping. Keep the check paused or remove the affected expected slots for planned closures, then restore the verified schedule. [Healthchecks schedule and grace](https://healthchecks.io/docs/configuring_checks/)
- Verify Hobbyist capacity, then use a dedicated test check and authorized test integration. Send one synthetic success and confirm its logged receipt. Omit the next expected success and observe the status transition to down and actual alert delivery. Record sanitized timestamps for successful ping, expected deadline, down transition and confirmed notification. Pause the test check after the drill. Keep URLs, keys and destination identifiers out of logs and evidence. The ping credential submits a signal. Management or dashboard access is needed to verify configuration, history and status changes. [Healthchecks Management API](https://healthchecks.io/docs/api/)
- In private staging, exercise the signed collector receipt and protected health readback using an isolated test setup. Check publication pending, missed completion, stale publication and successful recovery. Verify anonymous access is denied. Confirm real alert delivery before accepting M3-06.

## 4. Offline Restore & Replay from Verified Archive (M2-10)
To reconstruct a fresh isolated local SQLite canonical store (matching `apps/api/src/db/schema.sql`) from a verified local copy of the private market archive **with zero PSX/network/Cloudflare calls**:

```bash
bash scripts/restore_archive.sh \
  --archive-dir /path/to/psx-research-data \
  --db-path /tmp/psx-restored.sqlite \
  --report-out /tmp/psx-restore-report.json
```

Optional flags:
- `--date YYYY-MM-DD` (repeatable): replay only specific trading-date manifests.
- `--schema-path PATH`: override default `apps/api/src/db/schema.sql`.

Guarantees:
1. **Zero network access:** runs under an in-process socket guard (`socket.create_connection` and `socket.socket.connect` blocked).
2. **Integrity verification:** enforces path traversal checks, gzip decompression checks, content-addressed `.raw.gz` SHA-256 verification, and manifest `fileHashes` / `fileMetadata` (`rawSha256`, `compressedSha256`) validation before starting each DB transaction. Any mismatch fails closed with exit code `1`.
3. **Lineage & revision safety:** writes `raw_ingestions`, `data_publications`, `row_hash`, `payload_sha256`, and `ingestion_id`. Never uses `INSERT OR REPLACE`: identical replayed rows are skipped idempotently, while revised daily bars or index rows append `revision + 1` and deactivate strictly prior active revisions while preserving them immutably.
4. **Nullable OHLC & tick ordering:** preserves nullable `high`/`low` daily bars (`GRADE_B`) and monotonic `sequence_id` intraday ticks (including identical consecutive ticks).

Verify a restored database:
```bash
python3 -c "import json; r=json.load(open('/tmp/psx-restore-report.json')); assert r['status']=='OK' and r['networkCallsAttempted']==0; print(r['counts'], r['integrityDigest'])"
```

## 5. Disaster Recovery & Offline Mode
If PSX upstream is completely unreachable:
- Terminal continues serving the latest accepted snapshot from Cloudflare D1/KV.
- Backtesting engine continues to operate offline in the browser using cached and historical datasets.
- Gemini AI strategy compilation remains available as long as application quota allows.

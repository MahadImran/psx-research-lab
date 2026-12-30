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

## 3. Investigating Stale Data Badge
If the terminal UI displays `STALE DATA (LAST GOOD: YYYY-MM-DD HH:MM PKT)`:
1. Check GitHub Actions collector workflow runs:
   ```bash
   gh run list --workflow=collector.yml
   ```
2. Verify if GitHub Actions scheduled runs were delayed by GitHub runner queues.
3. Check Healthchecks.io ping status for failure reasons.
4. If a scheduled run was skipped or failed, trigger a manual dispatch:
   ```bash
   gh workflow run collector.yml -f force=true
   ```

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

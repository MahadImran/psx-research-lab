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

## 6. Daily Encrypted D1 Export & Isolated Restore Drill (M3-07)

Cloudflare D1 Time Travel on the Free plan retains only 7 days. `scripts/backup/d1_backup.py` and `scripts/backup/aead.mjs` provide zero-dependency, cloud-only, authenticated encrypted offsite exports to the private archive repository (`MahadImran/psx-research-data`) under `backups/d1/YYYY/MM/`.

### Cryptographic Design (`PSXBKUP1`)
- **Compression:** gzip (level 9) before encryption, with bounded max-decompressed-size enforcement on decrypt (`--max-plaintext-bytes`).
- **Key Derivation:** HKDF-SHA256 with a fresh 32-byte random salt per export and domain-separated info string (`psx-research-lab:d1-backup:v1`).
- **Authenticated Encryption:** AES-256-GCM (via native `node:crypto`, zero third-party packages) with a fresh 12-byte random IV and 16-byte authentication tag.
- **AAD Binding:** The entire envelope prefix (`magic`, `version`, `alg`, `headerLen`, and canonical JSON header including `keyId`, `saltB64`, `ivB64`, `createdAtUtc`, `exportId`) is authenticated as AAD. Any single-bit modification fails decryption.
- **Zero Plaintext Leakage:** The unencrypted envelope header and committed sidecar `.manifest.json` omit all table rows, research/chat payloads, and plaintext content hashes. Only `ciphertextSha256`, `ciphertextBytes`, non-reversible `keyId`, timestamps, and aggregate metadata are recorded.
- **Private Repo & Integrity Guards:** Fails closed if `BACKUP_ENCRYPTION_KEY` is missing/invalid, if the target repo is not `private == true`, if repo size exceeds the headroom cap (default `400,000 KB`), if D1 export contains non-finite numbers or fails `PRAGMA integrity_check` / `foreign_key_check`, or if remote readback SHA-256 disagrees with the committed ciphertext.

### Owner Key Custody (`BACKUP_ENCRYPTION_KEY`)
1. Generate a 256-bit key in a trusted terminal (never commit or paste into chat/logs):
   ```bash
   node scripts/backup/aead.mjs keygen
   ```
2. Store `keyBase64` (and its non-secret `keyId` fingerprint) in your **password manager** outside GitHub so disaster recovery never depends on GitHub Secret readback (GitHub secrets are write-only).
3. Add `keyBase64` as GitHub Actions secret `BACKUP_ENCRYPTION_KEY` on `MahadImran/psx-research-lab`.
4. Never reuse `INGEST_HMAC_SECRET`, `CLOUDFLARE_API_TOKEN`, or `DATA_REPO_TOKEN` as the backup encryption key.
5. **Key rotation:** Generate a new key, store it in your password manager under its new `keyId`, update `BACKUP_ENCRYPTION_KEY`, and run a `backup` dispatch immediately. Retain old keys in your password manager for as long as older `.enc` snapshots remain archived.

### Operations & Restore Drills
- **Hosted backup (manual dispatch while schedule stays disabled until M3-08):** Trigger `.github/workflows/backup.yml` with `mode=backup`. It exports `psx-research-d1` via Cloudflare's polling D1 export API, verifies SQLite integrity, encrypts, commits the `.enc` object to private `MahadImran/psx-research-data`, reads the `.enc` bytes **back from GitHub**, verifies `ciphertextSha256`, decrypts and restores into a fresh isolated SQLite DB under a socket guard (`networkCallsAttempted = 0`), checks all table/row/migration hashes, and only then commits the sidecar manifest and updates `backups/d1/latest.json`.
- **Hosted restore drill (monthly target):** Trigger `.github/workflows/backup.yml` with `mode=restore_drill` to download `backups/d1/latest.json` and the referenced `.enc`, verify ciphertext SHA-256, decrypt, and restore into a fresh isolated SQLite DB while recording empirical RTO (`restoreElapsedMs`) and RPO (`rpoSeconds`).
- **Emergency offline restore (requires owner-held key):**
  ```bash
  export BACKUP_ENCRYPTION_KEY='<from password manager>'
  python3 scripts/backup/d1_backup.py verify-restore \
    --in-enc /path/to/d1-YYYYMMDDTHHMMSSZ.enc \
    --expected-sha256 '<ciphertextSha256 from sidecar manifest>' \
    --target-db /tmp/psx-d1-restored.sqlite \
    --report-out /tmp/psx-d1-restore-report.json
  ```
- **Target RPO/RTO:** Target RPO = `24 hours` (once daily scheduled backup is enabled in `M3-08`); target RTO = `< 15 minutes`. Record actual hosted RPO/RTO once `BACKUP_ENCRYPTION_KEY` is configured and `.github/workflows/backup.yml` completes a live run.
- **Free-tier budget:** At ~328 KB uncompressed D1 size (measured in M3-05), gzip-compressed encrypted snapshots are expected to be tens of KB per day (~10–25 MB/year), keeping `MahadImran/psx-research-data` well below GitHub's 1 GB soft cap. The script enforces a hard `400,000 KB` preflight stop before committing.

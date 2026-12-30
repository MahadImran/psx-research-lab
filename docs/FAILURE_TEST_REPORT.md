# PSX Research Lab — Adversarial Failure, Hosted Acceptance & Chaos Test Report

**Status:** UPDATED FOR M2-11 (`2026-12-30`)
**Adversarial Suite:** `services/collector/tests/test_adversarial_failures.py` (`15` tests — reconciled from historical `8`-test snapshot)
**SQLite D1 Emulator Suites:** `apps/api/src/__tests__/ingest_protocol.sqlite.test.ts` (`10` tests), `apps/api/src/__tests__/atomic_staging_isolation.sqlite.test.ts` (`9` tests)
**Execution Environments:** macOS Darwin (local offline) & Ubuntu Linux (GitHub Actions hosted runner, CI Run `52698025562`)
**Result:** **PASS** (`222/222` collector pytest, `40/40` Vitest, `89/89` AutoDev unittest, `15/15` chaos scenarios)

---

## Executive Summary

To satisfy the M2-11 Foundation Adversarial & Hosted Acceptance gate, we verified fail-closed behavior across concurrency coordination, quota pre-reservation, exact raw-byte archival, cumulative manifest CAS, transaction isolation, Healthchecks truthfulness, and offline archive restore/replay — **plus** live bounded GitHub Actions runs against `dps.psx.com.pk` and private `MahadImran/psx-research-data`.

Live hosted verification in M2-11 caught and remediated **three real integration defects** not previously exposed by mock-only tests:
1. `verify_durable_archive.py` passed raw `psx_dps.client.snapshot()` rows directly to `QuarantineAuditor.deduplicate_and_quarantine()`, bypassing `_build_snapshot_candidate()` (`close` vs `current` key mismatch).
2. `pipeline._parse_snapshot_int()` rejected exact whole-number `float` volumes emitted by `psx_dps.parsing.to_number()`, which would have quarantined 100% of live `/market-watch` snapshot rows in both `verify_durable_archive.py` and `CollectorPipeline.run()`. Fixed by accepting `math.isfinite(value) and value.is_integer()` (matching `storage._coerce_optional_int`), while still rejecting fractional, non-finite, boolean, negative, and non-numeric values.
3. `verify_durable_archive.py` Step 7 expected only `"Immutability violation"` when overwriting a `.raw.gz` object with tampered bytes, whereas M2-03's `_verify_exact_raw()` rejects mismatched `.raw.gz` hashes earlier with `"Exact raw SHA-256 mismatch"`.

All 15 adversarial chaos scenarios and live hosted checks pass with verified commit SHAs and redacted logs.

---

## 1. Adversarial Chaos Scenarios (`test_adversarial_failures.py`, 15/15 PASSED)

| # | Test | Target & Injected Failure | Observed Fail-Closed Behavior |
|---|---|---|---|
| 1 | `test_concurrent_runners_racing_for_lease_fails_loser_closed` | `PersistentCoordinator.acquire_lease_and_sync()` — HTTP `409` race | Loser reloads remote state, sees competitor lease, raises `LeaseConflictError`. |
| 2 | `test_crash_between_quota_reservation_and_network_request` | `PersistentCoordinator` — crash after reservation commit | Reserved count persists; successor runner enforces daily ceiling. |
| 3 | `test_crash_between_archive_commit_and_manifest_update` | `DurableArchiveManager` — crash before manifest update | Existing blob verified idempotently; cumulative manifest records shard without duplication. |
| 4 | `test_remote_state_corruption_fails_closed` | `PersistentCoordinator.load_remote_state()` — invalid JSON | Raises `RemoteStateError`; never falls back to empty local state. |
| 5 | `test_malformed_html_table_parsing_resilience` | `psx_dps.parsing.table_records` — unclosed/partial HTML | Extracts complete valid rows without unhandled exceptions. |
| 6 | `test_same_day_collection_collision_preserves_all_files` | `DurableArchiveManager.commit_daily_manifest()` — 3 same-day runs | Cumulative `verifiedArchiveFiles` and `cycles` retain all 3 executions. |
| 7 | `test_lease_expiration_mid_execution_blocks_requests` | `PersistentCoordinator.reserve_request()` — expired TTL | Raises `LeaseConflictError` and blocks outbound requests. |
| 8 | `test_false_positive_heartbeat_prevention` | `CollectorPipeline.run()` & `HealthchecksNotifier` — upstream error | Emits `ping_fail()`; never emits `ping_success()`. |
| 9 | `test_transport_429_poisons_shared_cooldown_and_blocks_successor_runner` | `Transport` / `CooldownManager` — HTTP `429` + `Retry-After` | Persists shared cooldown; fresh successor process fails preflight closed. |
| 10 | `test_transport_retry_exhaustion_and_atomic_node_state_crash_safety` | `Transport` — retry exhaustion & atomic state write | Retains request accounting; corrupt/interrupted state write cannot clobber prior state. |
| 11 | `test_two_writer_manifest_collision_cas_preserves_both_writers` | `DurableArchiveManager.commit_daily_manifest()` — HTTP `409` CAS | Re-reads and re-merges against current SHA; preserves both writers. |
| 12 | `test_manifest_readback_superseded_by_concurrent_writer` | `DurableArchiveManager` — concurrent writer updates manifest | Detects superseded readback accurately without losing committed cycles. |
| 13 | `test_manifest_readback_rejects_stale_expected_sha_and_mutated_cycle` | `DurableArchiveManager` — stale SHA / mutated cycle body | Rejects stale/mutated manifest tamper fail-closed. |
| 14 | `test_409_cas_semantic_hashes_and_pending_cycles_no_resurrection` | `PersistentCoordinator` — `409` CAS merge on hashes/pending cycles | Deleted/completed entries are not resurrected by stale writer. |
| 15 | `test_crash_before_manifest_rerun_does_not_false_dedup` | `CollectorPipeline` — crash before durable manifest commit | Dedup does not advance; rerun recovers from archive without false skip. |

---

## 2. Historical Reconciliation

- Earlier `docs/FAILURE_TEST_REPORT.md` (pre-M2-02/04/05) listed `8` chaos tests. As of M2-11, `services/collector/tests/test_adversarial_failures.py` contains **`15` passing adversarial tests**.
- Earlier `2026-11-03` hosted archive verification Run `41687650867` (`95903756`) wrote parsed `.json.gz` artifacts before exact raw-byte preservation (`M2-03`) and strict `QuarantineAuditor` normalization (`M1-03`). Those legacy shards remain preserved and are not relabeled. M2-11 verified exact `.raw.gz` archival and SHA-256 readback on GitHub Actions (see [docs/autodev/evidence/M2-11.md](autodev/evidence/M2-11.md) for exact run IDs, job IDs, SHAs, and hashes).
- Offline, forced, and market-closed workflow paths remain strictly separated from live verification; unattended cron schedules in `.github/workflows/collector.yml` and `.github/workflows/backup.yml` remain **disabled (commented out)**.

---

## 3. Conclusion

The M0–M2 foundation fails closed on lease races, expired leases, quota exhaustion, remote state corruption, manifest CAS collisions, `429`/cooldowns, tampered `.raw.gz` objects, staging/activation faults, and unverified restore shards. Residual non-blocking observations (e.g., conservative double-reservation accounting between adapter and transport, and `intraday_OGDC` upstream timestamp age classification during live session) are documented in `docs/autodev/evidence/M2-11.md` for M2-12/M3 follow-up.

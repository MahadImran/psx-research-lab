"""
Authorized Bounded Integration Verification for PSX Research Lab Durable Archiving.
Performs full live verification against PSX DPS and the real private archive repo:
1. Retrieves real live market indices and whole-market equity snapshot
2. Retrieves representative daily EOD history (e.g. OGDC, ENGROH) preserving nullable high/low
3. Retrieves selected intraday ticks (e.g. OGDC) preserving monotonic sequenceId and session label
   (if intraday is temporarily unavailable, records date/session-specific unavailability without claiming full history)
4. Validates all datasets through QuarantineAuditor
5. Commits exact raw compressed response shards (.raw.gz when raw_bytes present) to MahadImran/psx-research-data
6. Reads every shard back via GitHub REST API and verifies bytes and SHA-256 hashes
7. Optionally reconciles official POST /historical settlement bars via EODReconciler
8. Commits cumulative daily manifest referencing all verified objects, hashes, and session metadata
9. Tests immutability protection and idempotency on repeated commit of identical bytes
10. Verifies persistent request pre-reservation and releases distributed lease cleanly
"""

from datetime import datetime, timezone
import gzip
import hashlib
import json
import logging
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

from .adapters.psx_dps_adapter import PSXDPSAdapter
from .archive import ArchiveCommitError, DurableArchiveManager
from .calendar import MarketCalendar, label_intraday_response
from .persistent_budget import PersistentCoordinator
from .pipeline import _build_snapshot_candidate
from .quarantine import QuarantineAuditor
from .reconciliation import EODReconciler
from .session_token import PSXTokenProvider
from .storage import StorageManager
from .vendor.psx_dps.errors import NoData, UnknownSymbol

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("verify_durable_archive")

DEFAULT_REPRESENTATIVE_EOD_SYMBOLS = ("OGDC", "ENGROH")
DEFAULT_INTRADAY_SYMBOLS = ("OGDC",)


def _archive_and_verify_shard(
    archive_mgr: DurableArchiveManager,
    *,
    source: str,
    endpoint: str,
    trading_date: str,
    data: Any,
    raw_bytes: Optional[bytes],
    semantic_sha256: Optional[str],
    commit_message: str,
) -> Dict[str, Any]:
    metadata: Dict[str, Optional[str]] = {}
    rel_path, comp_bytes, expected_hash, raw_len = archive_mgr.stage_locally(
        source=source,
        endpoint=endpoint,
        trading_date=trading_date,
        data=data,
        raw_bytes=raw_bytes,
        semantic_sha256=semantic_sha256,
        metadata=metadata,
    )
    archive_mgr.commit_file_to_archive(
        rel_path=rel_path,
        content_bytes=comp_bytes,
        commit_message=commit_message,
    )
    readback_bytes, _ = archive_mgr.read_remote_file(rel_path, retries=3, retry_delay=0.75)
    if readback_bytes is None:
        raise ArchiveCommitError(f"File {rel_path} not found upon readback!")
    if readback_bytes != comp_bytes:
        raise ArchiveCommitError(f"Bit-for-bit mismatch for {rel_path}!")
    decompressed = gzip.decompress(readback_bytes)
    recomputed = hashlib.sha256(decompressed).hexdigest()
    if recomputed != expected_hash:
        raise ArchiveCommitError(f"Hash mismatch for {rel_path}: expected {expected_hash}, got {recomputed}")

    return {
        "path": rel_path,
        "endpoint": endpoint,
        "rawSha256": metadata.get("raw_sha256"),
        "semanticSha256": metadata.get("semantic_sha256"),
        "compressedSha256": metadata.get("compressed_sha256"),
        "uncompressedBytes": raw_len,
        "compressedBytes": len(comp_bytes),
        "exactRawPreserved": raw_bytes is not None,
    }


def run_verification(
    *,
    repo_name: str = "MahadImran/psx-research-data",
    token: Optional[str] = None,
    eod_symbols: Sequence[str] = DEFAULT_REPRESENTATIVE_EOD_SYMBOLS,
    intraday_symbols: Sequence[str] = DEFAULT_INTRADAY_SYMBOLS,
    include_history_date: bool = False,
    history_date: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    resolved_token = token or os.environ.get("DATA_REPO_TOKEN")
    if not resolved_token:
        logger.error("DATA_REPO_TOKEN is required for live archive verification.")
        sys.exit(1)

    now_dt = now_utc or datetime.now(timezone.utc)
    now_pkt = MarketCalendar.to_pkt(now_dt)
    trading_date = now_pkt.strftime("%Y-%m-%d")
    now_utc_iso = now_dt.isoformat()
    session_meta = MarketCalendar.get_session_metadata(now_dt)

    logger.info("==================================================================")
    logger.info("Starting Authorized Bounded Durable Archiving & Historical Verification")
    logger.info("Target Archive: %s | Trading Date: %s | Session: %s", repo_name, trading_date, session_meta.get("session"))
    logger.info("==================================================================")

    coordinator = PersistentCoordinator(repo_name=repo_name, token=resolved_token, require_remote=True)
    logger.info("--> Acquiring remote lease and loading persistent budget...")
    coordinator.acquire_lease_and_sync()
    budget_before = coordinator.get_remaining_requests()
    logger.info("Remote lease acquired. Remaining upstream budget: %d/250", budget_before)

    try:
        token_provider = PSXTokenProvider(budget_recorder=coordinator)
        adapter = PSXDPSAdapter(token_provider=token_provider, budget_manager=coordinator)
        archive_mgr = DurableArchiveManager(repo_name=repo_name, token=resolved_token, require_remote=True)
        reconciler = EODReconciler(source_name="psx-dps")

        archived_shards: List[Dict[str, Any]] = []
        archived_files: List[str] = []

        # 1. Indices
        indices_resp = adapter.get_indices()
        indices_data = indices_resp.data
        idx_list = indices_data if isinstance(indices_data, list) else indices_data.get("rows", [])
        if len(idx_list) < 10:
            raise AssertionError(f"Expected at least 10 indices, got {len(idx_list)}")
        audited_indices = QuarantineAuditor.deduplicate_and_quarantine(idx_list, record_type="index")
        valid_indices = sum(1 for item in audited_indices if not item.get("is_quarantined"))
        if valid_indices < 5:
            raise AssertionError(f"Expected >= 5 valid indices, found {valid_indices}")

        idx_shard = _archive_and_verify_shard(
            archive_mgr,
            source="psx-dps",
            endpoint="indices_live",
            trading_date=trading_date,
            data=indices_data,
            raw_bytes=indices_resp.raw_bytes,
            semantic_sha256=indices_resp.semantic_sha256,
            commit_message=f"data(indices): live verification {trading_date}",
        )
        archived_shards.append(idx_shard)
        archived_files.append(idx_shard["path"])

        # 2. Whole-market snapshot
        snapshot_resp = adapter.get_snapshot()
        snapshot_data = snapshot_resp.data
        stock_rows = snapshot_data.get("rows", []) if isinstance(snapshot_data, dict) else []
        if len(stock_rows) < 400:
            raise AssertionError(f"Expected at least 400 equity stocks, got {len(stock_rows)}")
        snapshot_candidates = [_build_snapshot_candidate(row) for row in stock_rows]
        audited_snapshot = QuarantineAuditor.deduplicate_and_quarantine(snapshot_candidates, record_type="snapshot")
        valid_stocks = sum(1 for item in audited_snapshot if not item.get("is_quarantined"))
        if valid_stocks < 350:
            reason_counts: Dict[str, int] = {}
            for item in audited_snapshot:
                if item.get("is_quarantined"):
                    raw_reason = str(item.get("quarantine_reason") or "unknown")
                    key = raw_reason.split(":", 1)[0].split("(", 1)[0].strip()
                    reason_counts[key] = reason_counts.get(key, 0) + 1
            sample_keys = sorted(stock_rows[0].keys()) if stock_rows and isinstance(stock_rows[0], dict) else []
            raise AssertionError(
                f"Expected >= 350 active trading stocks, found {valid_stocks}/{len(stock_rows)} "
                f"(keys={sample_keys}, quarantineReasons={json.dumps(reason_counts, sort_keys=True)})"
            )

        snap_shard = _archive_and_verify_shard(
            archive_mgr,
            source="psx-dps",
            endpoint="market_snapshot_live",
            trading_date=trading_date,
            data=snapshot_data,
            raw_bytes=snapshot_resp.raw_bytes,
            semantic_sha256=snapshot_resp.semantic_sha256,
            commit_message=f"data(snapshot): live whole-market verification {trading_date}",
        )
        archived_shards.append(snap_shard)
        archived_files.append(snap_shard["path"])

        # 3. Representative daily EOD history (preserves nullable high/low)
        eod_summary: Dict[str, Dict[str, Any]] = {}
        total_eod_bars = 0
        for sym in eod_symbols:
            norm_sym = sym.strip().upper()
            eod_resp = adapter.get_eod(norm_sym)
            raw_bars = eod_resp.data if isinstance(eod_resp.data, list) else []
            normalized_bars = StorageManager.normalize_eod_bars(
                norm_sym, raw_bars, source="psx-dps", fetched_at_utc=now_utc_iso
            )
            valid_bars = sum(1 for b in normalized_bars if not b["isQuarantined"])
            nullable_hl_count = sum(1 for b in normalized_bars if b["high"] is None and b["low"] is None)
            total_eod_bars += len(normalized_bars)

            eod_shard = _archive_and_verify_shard(
                archive_mgr,
                source="psx-dps",
                endpoint=f"eod_{norm_sym}",
                trading_date=trading_date,
                data=eod_resp.data,
                raw_bytes=eod_resp.raw_bytes,
                semantic_sha256=eod_resp.semantic_sha256,
                commit_message=f"data(eod): representative archive {norm_sym} {trading_date}",
            )
            archived_shards.append(eod_shard)
            archived_files.append(eod_shard["path"])
            eod_summary[norm_sym] = {
                "totalBars": len(normalized_bars),
                "validBars": valid_bars,
                "nullableHighLowBars": nullable_hl_count,
                "archivePath": eod_shard["path"],
                "rawSha256": eod_shard["rawSha256"],
                "semanticSha256": eod_shard["semanticSha256"],
            }

        # 4. Selected intraday ticks (preserves monotonic sequenceId and occurrence ordering)
        intraday_summary: Dict[str, Dict[str, Any]] = {}
        for sym in intraday_symbols:
            norm_sym = sym.strip().upper()
            try:
                int_resp = adapter.get_intraday(norm_sym)
                raw_ticks = int_resp.data if isinstance(int_resp.data, list) else []
                normalized_ticks = StorageManager.normalize_intraday_ticks(
                    norm_sym, raw_ticks, trading_date_pkt=trading_date
                )
                audited_ticks = QuarantineAuditor.deduplicate_and_quarantine(
                    normalized_ticks, record_type="intraday_tick"
                )
                valid_ticks = sum(1 for t in audited_ticks if not t.get("is_quarantined"))
                latest_ts = normalized_ticks[-1]["timestampUtc"] if normalized_ticks else None
                session_label = label_intraday_response(
                    dt_utc=now_dt,
                    source_timestamp=latest_ts,
                    record_count=len(normalized_ticks),
                    now_utc=now_dt,
                )
                int_shard = _archive_and_verify_shard(
                    archive_mgr,
                    source="psx-dps",
                    endpoint=f"intraday_{norm_sym}",
                    trading_date=trading_date,
                    data=int_resp.data,
                    raw_bytes=int_resp.raw_bytes,
                    semantic_sha256=int_resp.semantic_sha256,
                    commit_message=f"data(intraday): representative archive {norm_sym} {trading_date}",
                )
                archived_shards.append(int_shard)
                archived_files.append(int_shard["path"])
                intraday_summary[norm_sym] = {
                    "status": "ARCHIVED" if normalized_ticks else "NO_DATA",
                    "sessionLabel": session_label,
                    "totalTicks": len(normalized_ticks),
                    "validTicks": valid_ticks,
                    "sequenceOrdered": [t["sequenceId"] for t in normalized_ticks] == list(range(len(normalized_ticks))),
                    "archivePath": int_shard["path"],
                    "rawSha256": int_shard["rawSha256"],
                    "semanticSha256": int_shard["semanticSha256"],
                }
            except (NoData, UnknownSymbol) as exc:
                intraday_summary[norm_sym] = {
                    "status": "UNAVAILABLE_FOR_SESSION",
                    "tradingDate": trading_date,
                    "session": session_meta.get("session"),
                    "reason": str(exc),
                }

        # 5. Optional official POST /historical reconciliation
        reconciliation_summary: Optional[Dict[str, Any]] = None
        if include_history_date or history_date:
            target_date = history_date or trading_date
            try:
                hist_resp = adapter.get_historical_date(target_date)
                official_records = hist_resp.data if isinstance(hist_resp.data, list) else []
                hist_shard = _archive_and_verify_shard(
                    archive_mgr,
                    source="psx-dps",
                    endpoint=f"history_date_{target_date}",
                    trading_date=target_date,
                    data=hist_resp.data,
                    raw_bytes=hist_resp.raw_bytes,
                    semantic_sha256=hist_resp.semantic_sha256,
                    commit_message=f"data(history): official date bars {target_date}",
                )
                archived_shards.append(hist_shard)
                archived_files.append(hist_shard["path"])

                recon = reconciler.reconcile_trading_day(
                    target_date,
                    official_records,
                    preliminary_snapshots=stock_rows,
                    fetched_at_utc=now_utc_iso,
                )
                reconciliation_summary = {
                    "status": "RECONCILED",
                    "targetDate": target_date,
                    "totalSymbols": recon["totalSymbols"],
                    "revisionsCount": recon["revisionsCount"],
                    "quarantinedCount": recon["quarantinedCount"],
                    "discrepanciesCount": recon["discrepanciesCount"],
                    "payloadSha256": recon["payloadSha256"],
                    "archivePath": hist_shard["path"],
                }
            except (NoData, UnknownSymbol) as exc:
                reconciliation_summary = {
                    "status": "PENDING_SETTLEMENT_OR_NODATA",
                    "targetDate": target_date,
                    "reason": str(exc),
                }

        # 6. Cumulative daily manifest
        manifest_payload: Dict[str, Any] = {
            "manifestVersion": "1.1.0",
            "generatedAtUtc": now_utc_iso,
            "tradingDate": trading_date,
            "source": "psx-dps",
            "coverageNote": "Representative bounded verification only; not full historical backfill.",
            "sessionContext": session_meta,
            "totalBars": total_eod_bars,
            "totalSnapshots": len(stock_rows),
            "totalIndices": len(idx_list),
            "payloadSha256": snap_shard["rawSha256"] or snap_shard["semanticSha256"],
            "archivePath": snap_shard["path"],
            "verifiedArchiveFiles": archived_files,
            "archivedShards": archived_shards,
            "eodSummary": eod_summary,
            "intradaySummary": intraday_summary,
        }
        if reconciliation_summary is not None:
            manifest_payload["reconciliationSummary"] = reconciliation_summary

        manifest_rel = archive_mgr.commit_daily_manifest(trading_date, manifest_payload)
        manifest_bytes, _ = archive_mgr.read_remote_file(manifest_rel, retries=3, retry_delay=0.75)
        if manifest_bytes is None:
            raise ArchiveCommitError("Daily manifest readback failed!")
        manifest_data = json.loads(manifest_bytes.decode("utf-8"))
        for f in archived_files:
            if f not in manifest_data.get("verifiedArchiveFiles", []):
                raise ArchiveCommitError(f"Manifest missing archived file reference: {f}")

        # 7. Immutability protection check
        tampered_content = gzip.compress(b'{"tampered": true}', compresslevel=9, mtime=0)
        try:
            archive_mgr.commit_file_to_archive(
                rel_path=snap_shard["path"],
                content_bytes=tampered_content,
                commit_message="tampered overwrite attempt",
            )
            raise AssertionError("ArchiveManager must reject raw object overwrite with differing content!")
        except ArchiveCommitError as immutability_err:
            err_text = str(immutability_err)
            if "Immutability violation" not in err_text and "Exact raw SHA-256 mismatch" not in err_text:
                raise

        # 8. Idempotency check on repeated commit of identical bytes
        snap_readback, _ = archive_mgr.read_remote_file(snap_shard["path"], retries=1, retry_delay=0.25)
        if snap_readback is None:
            raise ArchiveCommitError("Snapshot shard unavailable for idempotency check")
        ok_repeat = archive_mgr.commit_file_to_archive(
            rel_path=snap_shard["path"],
            content_bytes=snap_readback,
            commit_message="idempotent write",
        )
        if not ok_repeat:
            raise AssertionError("Idempotent repeat commit failed")

        # 9. Persistent budget tracking check
        coordinator.sync_budget_to_remote()
        budget_after = coordinator.get_remaining_requests()
        spent = budget_before - budget_after
        if spent < 2:
            raise AssertionError(f"Expected at least 2 requests consumed, found {spent}")

        return {
            "status": "PASSED",
            "tradingDate": trading_date,
            "sessionContext": session_meta,
            "archivedFileCount": len(archived_files),
            "manifestPath": manifest_rel,
            "indicesSummary": {
                "totalIndices": len(idx_list),
                "validIndices": valid_indices,
                "archivePath": idx_shard["path"],
                "rawSha256": idx_shard["rawSha256"],
                "semanticSha256": idx_shard["semanticSha256"],
                "compressedSha256": idx_shard["compressedSha256"],
                "uncompressedBytes": idx_shard["uncompressedBytes"],
                "compressedBytes": idx_shard["compressedBytes"],
            },
            "snapshotSummary": {
                "totalRows": len(stock_rows),
                "validStocks": valid_stocks,
                "archivePath": snap_shard["path"],
                "rawSha256": snap_shard["rawSha256"],
                "semanticSha256": snap_shard["semanticSha256"],
                "compressedSha256": snap_shard["compressedSha256"],
                "uncompressedBytes": snap_shard["uncompressedBytes"],
                "compressedBytes": snap_shard["compressedBytes"],
            },
            "eodSummary": eod_summary,
            "intradaySummary": intraday_summary,
            "reconciliationSummary": reconciliation_summary,
            "budgetBefore": budget_before,
            "budgetSpent": spent,
            "budgetRemaining": budget_after,
        }

    finally:
        coordinator.release_lease()
        logger.info("Lease cleanly released.")


if __name__ == "__main__":
    result = run_verification()
    logger.info("Verification summary: %s", json.dumps(result, sort_keys=True))

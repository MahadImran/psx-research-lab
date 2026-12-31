"""
PSX Research Lab — Durable Collector Orchestration Pipeline.
Integrates MarketCalendar, Healthchecks, PersistentCoordinator,
PSXDPSAdapter, QuarantineAuditor, DurableArchiveManager, and IngestClient.
Fails closed: never swallows archive or persistence errors.
"""

from datetime import datetime, timezone
import hashlib
import json
import logging
import math
import os
import sys
import uuid
from typing import Any, Dict, List, Optional

from .adapters.psx_dps_adapter import PSXDPSAdapter
from .archive import DurableArchiveManager, ArchiveCommitError, ArchiveCredentialsError
from .calendar import MarketCalendar
from .healthchecks import HealthchecksNotifier
from .ingest_client import IngestClient
from .persistent_budget import (
    BACKFILL_CAPTURE_PENDING,
    PersistentCoordinator,
    BudgetExceededError,
    LeaseConflictError,
    RemoteStateError,
)
from .quarantine import (
    QuarantineAuditor,
    _first_present,
    _parse_index_float,
    _parse_index_int,
)
from .reconciliation import EODReconciler
from .session_token import PSXTokenProvider
from .storage import StorageManager
from .vendor.psx_dps.errors import NoData
from .vendor.psx_dps.parsing import table_records

logger = logging.getLogger(__name__)


def _extract_raw_bytes(resp: Any) -> Optional[bytes]:
    """Return exact raw upstream bytes if present and bytes-like; ignore mocks/None."""
    raw = getattr(resp, "raw_bytes", None)
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return None


def _compute_snapshot_semantic_sha256(observations: List[Dict[str, Any]]) -> str:
    """
    Canonical semantic digest for normalized snapshot observations.
    Independent of raw HTTP formatting, headers, row ordering, capture timestamps,
    and volatile metadata such as lastUpdated/fetchedAtUtc.
    """
    canonical: List[Dict[str, Any]] = []
    for obs in observations:
        entry: Dict[str, Any] = {
            "symbol": obs.get("symbol"),
            "current": obs.get("current"),
            "change": obs.get("change"),
            "changePercent": obs.get("changePercent"),
            "volume": obs.get("volume"),
            "high": obs.get("high"),
            "low": obs.get("low"),
        }
        if "open" in obs:
            entry["open"] = obs.get("open")
        canonical.append(entry)
    canonical.sort(key=lambda x: str(x.get("symbol") or ""))
    return StorageManager.hash_payload({"endpoint": "snapshot", "rows": canonical})


def _compute_indices_semantic_sha256(indices: List[Dict[str, Any]]) -> str:
    """
    Canonical semantic digest for normalized index rows.
    Excludes volatile fetchedAtUtc and raw formatting differences.
    """
    canonical: List[Dict[str, Any]] = []
    for item in indices:
        entry: Dict[str, Any] = {
            "code": item.get("code"),
            "current": item.get("current"),
            "change": item.get("change"),
            "changePercent": item.get("changePercent"),
            "volume": item.get("volume"),
        }
        if "high" in item:
            entry["high"] = item.get("high")
        if "low" in item:
            entry["low"] = item.get("low")
        canonical.append(entry)
    canonical.sort(key=lambda x: str(x.get("code") or ""))
    return StorageManager.hash_payload({"endpoint": "indices", "rows": canonical})


def _compute_eod_semantic_sha256(bars: List[Dict[str, Any]]) -> str:
    """
    Canonical semantic digest for normalized reconciled EOD daily bars.
    Excludes volatile fetchedAtUtc and raw formatting differences.
    """
    canonical: List[Dict[str, Any]] = []
    for bar in bars:
        canonical.append({
            "symbol": bar.get("symbol"),
            "tradingDate": bar.get("tradingDate"),
            "open": bar.get("open"),
            "high": bar.get("high"),
            "low": bar.get("low"),
            "close": bar.get("close"),
            "volume": bar.get("volume"),
        })
    canonical.sort(key=lambda x: (str(x.get("symbol") or ""), str(x.get("tradingDate") or "")))
    return StorageManager.hash_payload({"endpoint": "historical_date", "rows": canonical})


def _normalize_replayed_snapshot_row(row: Any, *, snapshot_source: Optional[str] = None) -> Any:
    """
    Normalize uppercase HTML table keys when replaying raw snapshot archives so
    parsed candidate fields match live PSXDPSAdapter.get_snapshot() output.
    - When snapshot_source == 'psx-dps-allshr' (or ALLSHR-shaped row without OHLC/LDCP),
      omit percentChange/high/low/open to match live PSXDPSAdapter ALLSHR fallback parity.
    - For full uppercase /market-watch tables, preserve open/high/low/change/percentChange/volume.
    """
    if not isinstance(row, dict):
        return row
    if "symbol" in row or "current" in row or "close" in row:
        return row
    if "SYMBOL" in row or "CURRENT" in row:
        is_allshr = snapshot_source == "psx-dps-allshr" or (
            snapshot_source is None
            and "SYMBOL" in row
            and "NAME" in row
            and not any(k in row for k in ("OPEN", "HIGH", "LOW", "LDCP"))
        )
        mapped: Dict[str, Any] = {
            "symbol": row.get("SYMBOL"),
            "current": row.get("CURRENT") if "CURRENT" in row else row.get("CLOSE"),
            "volume": row.get("VOLUME"),
        }
        if "CHANGE" in row:
            mapped["change"] = row.get("CHANGE")
        if is_allshr:
            return mapped
        if "OPEN" in row:
            mapped["open"] = row.get("OPEN")
        if "HIGH" in row:
            mapped["high"] = row.get("HIGH")
        if "LOW" in row:
            mapped["low"] = row.get("LOW")
        for pct_key in ("CHANGE (%)", "% CHANGE", "PERCENTCHANGE"):
            if pct_key in row:
                mapped["percentChange"] = row.get(pct_key)
                break
        return mapped
    return row


def _normalize_replayed_eod_row(row: Any) -> Any:
    """
    Normalize uppercase HTML table keys and comma-formatted numeric strings when
    replaying raw /historical archives into EODReconciler.
    """
    if not isinstance(row, dict):
        return row
    lower_map = {str(k).strip().lower(): v for k, v in row.items()}
    mapped: Dict[str, Any] = dict(row)
    if "symbol" not in mapped and "symbol" in lower_map:
        mapped["symbol"] = lower_map["symbol"]
    for field in ("open", "high", "low", "close", "current", "volume"):
        raw = mapped.get(field) if field in mapped else lower_map.get(field)
        if raw is None:
            continue
        if isinstance(raw, str):
            text = raw.replace(",", "").strip()
            if not text:
                mapped[field] = None
                continue
            try:
                mapped[field] = int(text) if field == "volume" else float(text)
            except ValueError:
                mapped[field] = raw
        else:
            mapped[field] = raw
    return mapped


def _infer_endpoint_from_path(rel_path: str) -> Optional[str]:
    """Infer collector endpoint name from archive path convention."""
    name = os.path.basename(rel_path)
    for endpoint in ("historical_date", "snapshot", "indices"):
        if f"_{endpoint}_" in name:
            return endpoint
    return None


def _parse_snapshot_float(value: Any, *, allow_percent: bool = False) -> Any:
    """
    Parse a raw snapshot numeric field without silently substituting 0.0.
    Preserves None/empty as None, preserves bool/NaN/Inf/unparseable strings
    so QuarantineAuditor rejects them explicitly.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if allow_percent and text.endswith("%"):
            text = text[:-1].strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return value
    return value


def _parse_snapshot_int(value: Any) -> Any:
    """
    Parse a raw snapshot integer field without silently substituting 0.
    Accepts exact whole-number finite floats (as emitted by psx_dps.client.snapshot's
    to_number() coercion), preserves None/empty as None, and preserves fractional/
    non-finite floats, bools, and unparseable strings so QuarantineAuditor rejects them.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return value
    return value


def _build_snapshot_candidate(row: Any) -> Dict[str, Any]:
    """Convert a raw snapshot row into a candidate dict for QuarantineAuditor."""
    if not isinstance(row, dict):
        return {"symbol": None}

    sym_raw = row.get("symbol")
    sym = sym_raw.strip().upper() if isinstance(sym_raw, str) else sym_raw

    raw_cur = row["current"] if "current" in row else row.get("close")
    cur = _parse_snapshot_float(raw_cur)

    has_chg = "change" in row or "Change" in row
    raw_chg = row["change"] if "change" in row else row.get("Change")
    chg = _parse_snapshot_float(raw_chg) if has_chg else 0.0

    has_pct = any(k in row for k in ("changePercent", "percentChange", "% Change"))
    _, raw_pct = _first_present(row, ("changePercent", "percentChange", "% Change"))
    pct = _parse_snapshot_float(raw_pct, allow_percent=True) if has_pct else 0.0

    vol = _parse_snapshot_int(row.get("volume"))
    high = _parse_snapshot_float(row.get("high"))
    low = _parse_snapshot_float(row.get("low"))

    candidate: Dict[str, Any] = {
        "symbol": sym,
        "current": cur,
        "change": chg,
        "changePercent": pct,
        "volume": vol,
        "high": high,
        "low": low,
    }
    if "open" in row:
        candidate["open"] = _parse_snapshot_float(row.get("open"))
    if isinstance(row.get("lastUpdated"), str) and row["lastUpdated"].strip():
        candidate["lastUpdated"] = row["lastUpdated"].strip()
    return candidate


def _normalize_valid_index(item: Dict[str, Any], trading_date: str, now_utc: str) -> Dict[str, Any]:
    """Normalize an already-audited index record into canonical IndexData shape."""
    _, raw_code = _first_present(item, ("code", "symbol", "Index", "index"))
    code = str(raw_code).strip().upper()

    _, raw_cur = _first_present(item, ("current", "Current", "value"))
    _, current = _parse_index_float(raw_cur)

    _, raw_chg = _first_present(item, ("change", "Change"))
    _, change = _parse_index_float(raw_chg)

    _, raw_pct = _first_present(item, ("changePercent", "percentChange", "% Change"))
    _, change_pct = _parse_index_float(raw_pct, allow_percent=True)

    _, raw_vol = _first_present(item, ("volume", "Volume"))
    _, volume = _parse_index_int(raw_vol)

    _, raw_high = _first_present(item, ("high", "High"))
    _, high = _parse_index_float(raw_high)

    _, raw_low = _first_present(item, ("low", "Low"))
    _, low = _parse_index_float(raw_low)

    normalized: Dict[str, Any] = {
        "code": code,
        "current": current,
        "change": change if change is not None else 0.0,
        "changePercent": change_pct if change_pct is not None else 0.0,
        "volume": volume if volume is not None else 0,
        "tradingDate": item.get("tradingDate") or trading_date,
        "fetchedAtUtc": item.get("fetchedAtUtc") or now_utc,
    }
    if high is not None:
        normalized["high"] = high
    if low is not None:
        normalized["low"] = low
    return normalized


class CollectorPipeline:
    def __init__(
        self,
        adapter: Optional[PSXDPSAdapter] = None,
        coordinator: Optional[PersistentCoordinator] = None,
        archive_manager: Optional[DurableArchiveManager] = None,
        healthchecks: Optional[HealthchecksNotifier] = None,
        ingest_client: Optional[IngestClient] = None,
        reconciler: Optional[EODReconciler] = None,
        token_provider: Optional[PSXTokenProvider] = None,
    ):
        self.coordinator = coordinator or PersistentCoordinator()
        self.token_provider = token_provider or PSXTokenProvider(budget_recorder=self.coordinator)
        self.adapter = adapter or PSXDPSAdapter(
            token_provider=self.token_provider,
            budget_manager=self.coordinator,
        )
        # Ensure transport uses persistent coordinator for all low-level calls
        if hasattr(self.adapter, "client") and hasattr(self.adapter.client, "transport"):
            self.adapter.client.transport.budget_recorder = self.coordinator

        self.archive_manager = archive_manager or DurableArchiveManager()
        self.healthchecks = healthchecks or HealthchecksNotifier()
        self.ingest_client = ingest_client or IngestClient()
        self.reconciler = reconciler or EODReconciler(source_name="psx-dps")

    def _stage_and_commit_endpoint(
        self,
        *,
        source: str,
        endpoint: str,
        trading_date: str,
        data: Any,
        resp: Any,
        semantic_sha256: str,
        commit_message: str,
    ) -> tuple[str, Optional[str], Optional[Dict[str, Optional[str]]]]:
        """
        Stage endpoint payload (preserving exact raw bytes when available) and commit
        to immutable durable archive. Returns (rel_path, compressed_sha256, file_metadata).
        """
        raw_bytes = _extract_raw_bytes(resp)
        stage_meta: Dict[str, Optional[str]] = {}
        rel_path, comp_bytes, _, _ = self.archive_manager.stage_locally(
            source=source,
            endpoint=endpoint,
            trading_date=trading_date,
            data=data,
            raw_bytes=raw_bytes,
            semantic_sha256=semantic_sha256,
            metadata=stage_meta,
        )
        self.archive_manager.commit_file_to_archive(
            rel_path=rel_path,
            content_bytes=comp_bytes,
            commit_message=commit_message,
        )

        compressed_sha256 = stage_meta.get("compressed_sha256")
        if not isinstance(compressed_sha256, str) and isinstance(comp_bytes, (bytes, bytearray)):
            compressed_sha256 = self.archive_manager.compute_sha256(bytes(comp_bytes))

        file_metadata: Optional[Dict[str, Optional[str]]] = None
        if isinstance(compressed_sha256, str) and compressed_sha256:
            raw_sha = stage_meta.get("raw_sha256")
            if raw_sha is None and raw_bytes is not None:
                raw_sha = self.archive_manager.compute_sha256(raw_bytes)
            file_metadata = {
                "raw_sha256": raw_sha,
                "semantic_sha256": stage_meta.get("semantic_sha256") or semantic_sha256,
                "compressed_sha256": compressed_sha256,
            }
        return rel_path, compressed_sha256 if isinstance(compressed_sha256, str) else None, file_metadata

    @staticmethod
    def _build_manifest_payload(
        *,
        cycle_id: str,
        generated_at_utc: str,
        trading_date: str,
        source: str,
        total_bars: int,
        total_snapshots: int,
        total_indices: int,
        payload_sha256: str,
        archived_files: List[str],
        file_hashes: Dict[str, str],
        file_metadata: Dict[str, Dict[str, Optional[str]]],
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "cycleId": cycle_id,
            "manifestVersion": "1.0.0",
            "generatedAtUtc": generated_at_utc,
            "tradingDate": trading_date,
            "source": source,
            "totalBars": total_bars,
            "totalSnapshots": total_snapshots,
            "totalIndices": total_indices,
            "payloadSha256": payload_sha256,
            "archivePath": archived_files[0] if archived_files else None,
            "verifiedArchiveFiles": list(archived_files),
        }
        if file_hashes:
            payload["fileHashes"] = {k: v for k, v in file_hashes.items() if k in archived_files}
        if file_metadata:
            payload["fileMetadata"] = {k: dict(v) for k, v in file_metadata.items() if k in archived_files}
        return payload

    def _safe_record_pending_cycle(self, cycle_id: str, entry: Dict[str, Any]) -> None:
        """Persist pending recovery metadata without masking a primary archive failure."""
        try:
            self.coordinator.record_pending_cycle(cycle_id, entry)
        except Exception as err:
            logger.warning("Failed to persist pending cycle metadata for %s: %s", cycle_id, err)

    def _ingest_is_configured(self) -> bool:
        return bool(self.ingest_client.api_url and self.ingest_client.api_url.startswith("http"))

    def _read_and_verify_archived_file(
        self,
        rel_path: str,
        expected_compressed_sha256: Optional[str] = None,
    ) -> tuple[bytes, Any]:
        """Read an archived gzip object, verify its compressed hash if known, and decode it."""
        comp_bytes, _ = self.archive_manager.read_remote_file(rel_path, retries=1)
        if comp_bytes is None:
            raise ArchiveCommitError(f"Archived file missing during recovery: {rel_path}")
        if expected_compressed_sha256:
            actual_hash = self.archive_manager.compute_sha256(comp_bytes)
            if actual_hash != expected_compressed_sha256:
                raise ArchiveCommitError(
                    f"Archived file hash mismatch during recovery for {rel_path}: "
                    f"expected {expected_compressed_sha256}, got {actual_hash}"
                )
        raw_or_json = StorageManager.decompress_bytes(comp_bytes)
        text = raw_or_json.decode("utf-8")
        if rel_path.endswith(".json.gz"):
            return raw_or_json, json.loads(text)
        try:
            return raw_or_json, json.loads(text)
        except ValueError:
            return raw_or_json, table_records(text)

    def _build_ingest_payload_from_archive(self, pending_entry: Dict[str, Any]) -> Dict[str, Any]:
        """
        Reconstruct an ingestion payload strictly from the durable archive without
        making any upstream PSX calls.
        """
        manifest_path = pending_entry.get("manifestPath")
        if not manifest_path:
            raise ArchiveCommitError(f"Pending cycle {pending_entry.get('cycleId')} missing manifestPath")
        manifest_bytes, _ = self.archive_manager.read_remote_file(manifest_path, retries=1)
        if manifest_bytes is None:
            raise ArchiveCommitError(f"Daily manifest missing during ingest replay: {manifest_path}")
        manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
        if not isinstance(manifest_obj, dict):
            raise ArchiveCommitError(f"Daily manifest malformed during ingest replay: {manifest_path}")

        archived_files = list(pending_entry.get("archivedFiles") or [])
        file_endpoints = dict(pending_entry.get("fileEndpoints") or {})
        file_hashes = dict(pending_entry.get("fileHashes") or {})
        trading_date = str(pending_entry.get("tradingDate") or manifest_obj.get("tradingDate") or "")
        source = str(pending_entry.get("source") or manifest_obj.get("source") or "psx-dps")
        session_name = str(pending_entry.get("session") or "UNKNOWN")
        cycle_id = str(pending_entry.get("cycleId") or "")
        now_utc = str(pending_entry.get("generatedAtUtc") or datetime.now(timezone.utc).isoformat())

        manifest_payload = pending_entry.get("manifestPayload")
        if not isinstance(manifest_payload, dict):
            raise ArchiveCommitError(f"Pending cycle {cycle_id} missing manifestPayload metadata")

        verified_files = set(manifest_obj.get("verifiedArchiveFiles") or [])
        for rel_path in archived_files:
            if rel_path not in verified_files:
                raise ArchiveCommitError(
                    f"Archive manifest {manifest_path} does not reference pending file {rel_path}"
                )

        observations: List[Dict[str, Any]] = []
        ingest_snapshot: Optional[Dict[str, Any]] = None
        ingest_indices: List[Dict[str, Any]] = []
        ingest_bars: List[Dict[str, Any]] = []
        eod_records_raw: Optional[List[Any]] = None

        for rel_path in archived_files:
            endpoint = file_endpoints.get(rel_path) or _infer_endpoint_from_path(rel_path)
            if endpoint is None:
                raise ArchiveCommitError(f"Cannot determine endpoint for archived file {rel_path}")
            expected_hash = file_hashes.get(rel_path) or (manifest_obj.get("fileHashes") or {}).get(rel_path)
            uncompressed, parsed = self._read_and_verify_archived_file(rel_path, expected_hash)

            if endpoint == "snapshot":
                if isinstance(parsed, dict):
                    raw_rows = parsed["rows"] if "rows" in parsed else parsed.get("observations", [])
                elif isinstance(parsed, list):
                    raw_rows = parsed
                else:
                    raise ArchiveCommitError(f"Archived snapshot payload malformed: {rel_path}")
                snapshot_source = pending_entry.get("snapshotSource")
                candidates = [
                    _build_snapshot_candidate(
                        _normalize_replayed_snapshot_row(r, snapshot_source=snapshot_source)
                    )
                    for r in raw_rows
                ]
                audited = QuarantineAuditor.deduplicate_and_quarantine(candidates, record_type="snapshot")
                observations = []
                for item in audited:
                    if item["is_quarantined"]:
                        continue
                    obs_entry: Dict[str, Any] = {
                        "symbol": item["symbol"],
                        "current": item["current"],
                        "change": item["change"] if item["change"] is not None else 0.0,
                        "changePercent": item["changePercent"] if item["changePercent"] is not None else 0.0,
                        "volume": item["volume"],
                        "high": item["high"],
                        "low": item["low"],
                    }
                    if item.get("lastUpdated"):
                        obs_entry["lastUpdated"] = item["lastUpdated"]
                    observations.append(obs_entry)
                if observations:
                    semantic_sha = _compute_snapshot_semantic_sha256(observations)
                    ingest_snapshot = {
                        "source": source,
                        "batchId": str(pending_entry.get("batchId") or cycle_id),
                        "tradingDate": trading_date,
                        "session": session_name,
                        "fetchedAtUtc": now_utc,
                        "totalSymbols": len(observations),
                        "observations": observations,
                        "rawSha256": self.archive_manager.compute_sha256(uncompressed),
                        "semanticSha256": semantic_sha,
                    }
            elif endpoint == "indices":
                if isinstance(parsed, list):
                    idx_list = parsed
                elif isinstance(parsed, dict):
                    idx_list = parsed.get("rows", [])
                else:
                    raise ArchiveCommitError(f"Archived indices payload malformed: {rel_path}")
                idx_candidates = [i if isinstance(i, dict) else {"code": None} for i in idx_list]
                audited_idx = QuarantineAuditor.deduplicate_and_quarantine(idx_candidates, record_type="index")
                ingest_indices = [
                    _normalize_valid_index(item, trading_date, now_utc)
                    for item in audited_idx
                    if not item["is_quarantined"]
                ]
            elif endpoint == "historical_date":
                if isinstance(parsed, list):
                    eod_records_raw = parsed
                elif isinstance(parsed, dict):
                    eod_records_raw = parsed.get("rows", [])
                else:
                    raise ArchiveCommitError(f"Archived EOD payload malformed: {rel_path}")

        if eod_records_raw is not None:
            normalized_eod_records = [_normalize_replayed_eod_row(r) for r in eod_records_raw]
            reconciled = self.reconciler.reconcile_trading_day(
                trading_date=trading_date,
                official_records=normalized_eod_records,
                preliminary_snapshots=observations,
            )
            ingest_bars = reconciled.get("bars", [])

        return {
            "manifest": manifest_payload,
            "bars": ingest_bars,
            "snapshot": ingest_snapshot,
            "indices": ingest_indices,
            "collectorRunId": cycle_id,
            "timestamp": int(datetime.now(timezone.utc).timestamp()),
            "nonce": uuid.uuid4().hex,
        }

    def _recover_pending_cycles_locked(self, *, dry_run: bool = False) -> Dict[str, Any]:
        """
        Recover pending MANIFEST_PENDING and INGEST_PENDING cycles strictly from the
        durable archive while the caller already holds the coordinator lease.
        Never makes upstream PSX requests.
        """
        pending_map = self.coordinator.get_pending_cycles()
        recovered_manifests: List[str] = []
        recovered_ingests: List[str] = []
        deferred_backfills: List[str] = []
        failed_cycles: Dict[str, str] = {}
        ingest_configured = self._ingest_is_configured()

        for cycle_id in sorted(pending_map.keys()):
            entry = pending_map[cycle_id]
            if not isinstance(entry, dict):
                failed_cycles[cycle_id] = "Malformed pending cycle entry"
                continue
            stage = entry.get("stage")
            if stage == BACKFILL_CAPTURE_PENDING:
                deferred_backfills.append(cycle_id)
                continue
            if dry_run:
                continue

            if stage == "MANIFEST_PENDING":
                try:
                    archived_files = list(entry.get("archivedFiles") or [])
                    if not archived_files:
                        raise ArchiveCommitError(f"Pending manifest cycle {cycle_id} has no archivedFiles")
                    file_hashes = dict(entry.get("fileHashes") or {})
                    for rel_path in archived_files:
                        self._read_and_verify_archived_file(rel_path, file_hashes.get(rel_path))
                    manifest_payload = entry.get("manifestPayload")
                    trading_date = str(entry.get("tradingDate") or "")
                    if not isinstance(manifest_payload, dict) or not trading_date:
                        raise ArchiveCommitError(f"Pending manifest cycle {cycle_id} missing manifest metadata")

                    manifest_path = self.archive_manager.commit_daily_manifest(trading_date, manifest_payload)
                    has_data = bool(
                        manifest_payload.get("totalBars")
                        or manifest_payload.get("totalSnapshots")
                        or manifest_payload.get("totalIndices")
                    )
                    next_entry: Optional[Dict[str, Any]] = None
                    if ingest_configured and has_data:
                        next_entry = {
                            **entry,
                            "stage": "INGEST_PENDING",
                            "manifestPath": manifest_path,
                            "lastError": None,
                        }
                    self.coordinator.complete_manifest_and_advance_dedup(
                        cycle_id,
                        dict(entry.get("semanticHashes") or {}),
                        next_pending_entry=next_entry,
                    )
                    recovered_manifests.append(cycle_id)
                    if next_entry is not None:
                        entry = next_entry
                        stage = "INGEST_PENDING"
                    else:
                        continue
                except Exception as err:
                    failed_cycles[cycle_id] = str(err)
                    self._safe_record_pending_cycle(cycle_id, {
                        **entry,
                        "attempts": int(entry.get("attempts", 0) or 0) + 1,
                        "lastError": str(err),
                    })
                    continue

            if stage == "INGEST_PENDING":
                if not ingest_configured:
                    continue
                try:
                    ingest_payload = self._build_ingest_payload_from_archive(entry)
                    ok, code, resp_data = self.ingest_client.send_ingestion(ingest_payload)
                    if ok:
                        self.coordinator.clear_pending_cycle(cycle_id)
                        recovered_ingests.append(cycle_id)
                    else:
                        err_msg = f"HTTP {code}: {resp_data.get('reason') or resp_data.get('error') or 'Failed'}"
                        failed_cycles[cycle_id] = err_msg
                        self._safe_record_pending_cycle(cycle_id, {
                            **entry,
                            "attempts": int(entry.get("attempts", 0) or 0) + 1,
                            "lastError": err_msg,
                        })
                except Exception as err:
                    failed_cycles[cycle_id] = str(err)
                    self._safe_record_pending_cycle(cycle_id, {
                        **entry,
                        "attempts": int(entry.get("attempts", 0) or 0) + 1,
                        "lastError": str(err),
                    })
            else:
                failed_cycles[cycle_id] = f"Unknown pending cycle stage: {stage!r}"

        return {
            "recoveredManifests": recovered_manifests,
            "recoveredIngests": recovered_ingests,
            "failedCycles": failed_cycles,
            "deferredBackfillCaptures": deferred_backfills,
        }

    def recover_pending_cycles(self, *, dry_run: bool = False) -> Dict[str, Any]:
        """
        Replay pending MANIFEST_PENDING and INGEST_PENDING cycles from the durable archive
        without making any PSX upstream calls. Acquires and releases the coordinator lease.
        """
        try:
            self.coordinator.acquire_lease_and_sync()
        except LeaseConflictError as e:
            return {
                "status": "SKIPPED_LEASE_CONFLICT",
                "reason": str(e),
                "recoveredManifests": [],
                "recoveredIngests": [],
                "failedCycles": {},
            }
        try:
            summary = self._recover_pending_cycles_locked(dry_run=dry_run)
            if summary["failedCycles"]:
                summary["status"] = "RECOVERY_FAILED"
                if not dry_run:
                    self.healthchecks.ping_fail("RECOVERY_FAILED")
            elif summary["recoveredManifests"] or summary["recoveredIngests"]:
                summary["status"] = "RECOVERY_SUCCEEDED"
            elif dry_run and self.coordinator.get_pending_cycles():
                summary["status"] = "DRY_RUN_PENDING"
                summary["pendingCycleIds"] = sorted(self.coordinator.get_pending_cycles().keys())
            elif summary["deferredBackfillCaptures"]:
                summary["status"] = BACKFILL_CAPTURE_PENDING
            else:
                summary["status"] = "NO_PENDING_CYCLES"
            return summary
        finally:
            try:
                self.coordinator.release_lease()
            except Exception as e:
                logger.warning("Failed to release lease cleanly after recovery: %s", e)

    def run(
        self,
        force: bool = False,
        force_eod: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Execute one cycle and persist sanitized operational receipts for live runs."""
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        now_utc = datetime.now(timezone.utc)
        started_at = now_utc.isoformat(timespec="milliseconds").replace("+00:00", "Z")

        if not dry_run:
            self.coordinator.record_health_heartbeat(run_id, started_at, "STARTED")
        outcome = "COLLECTOR_ERROR"
        try:
            result = self._run_cycle(run_id, now_utc.isoformat(), force, force_eod, dry_run)
            outcome = result["status"]
            if outcome == "DATA_UNCHANGED" and result["ingestStatus"] != "UNCHANGED":
                outcome = "ARCHIVE_COMMITTED_INGEST_PENDING"
            return result
        finally:
            if not dry_run:
                self.coordinator.record_health_heartbeat(run_id, started_at, outcome)

    def _run_cycle(
        self,
        run_id: str,
        now_utc: str,
        force: bool,
        force_eod: bool,
        dry_run: bool,
    ) -> Dict[str, Any]:
        now_pkt = MarketCalendar.now_pkt()
        trading_date = now_pkt.strftime("%Y-%m-%d")

        logger.info("Starting collector cycle %s for %s (%s PKT)", run_id, trading_date, now_pkt.strftime("%H:%M:%S"))

        # 1. Calendar validation
        should_run, reason = MarketCalendar.should_scheduled_collector_run()
        if not should_run and not force:
            logger.info("Collector skipped: %s", reason)
            if not dry_run:
                self.healthchecks.ping_skip(reason)
            return {
                "runId": run_id,
                "status": "MARKET_CLOSED",
                "reason": reason,
                "tradingDate": trading_date,
                "dryRun": dry_run,
            }
        session_name, _ = MarketCalendar.get_market_session(now_pkt)

        # 2. Distributed lease acquisition & persistent budget sync (fails closed on remote errors)
        try:
            self.coordinator.acquire_lease_and_sync()
        except LeaseConflictError as e:
            logger.warning("Lease conflict detected: %s", e)
            if not dry_run:
                self.healthchecks.ping_skip(f"Lease conflict: {e}")
            return {
                "runId": run_id,
                "status": "SKIPPED_LEASE_CONFLICT",
                "reason": str(e),
                "dryRun": dry_run,
            }
        except RemoteStateError as e:
            logger.error("Remote coordination state failed: %s", e)
            if not dry_run:
                self.healthchecks.ping_fail(f"Remote state error: {e}")
            raise

        try:
            # Check circuit breaker cooldown before attempting requests
            if self.coordinator.is_in_cooldown():
                rem = self.coordinator.get_remaining_cooldown_seconds()
                reason = f"Upstream source is in cooldown ({rem:.1f}s remaining until {self.coordinator.cooldown_until})"
                logger.warning(reason)
                if not dry_run:
                    self.healthchecks.ping_skip(reason)
                return {
                    "runId": run_id,
                    "status": "SOURCE_COOLDOWN",
                    "reason": reason,
                    "tradingDate": trading_date,
                    "dryRun": dry_run,
                }

            # Only the lease owner starting actual work should start the independent check.
            if not dry_run:
                self.healthchecks.ping_start()

            # 3b. Recover any durable pending cycles from archive before polling PSX
            recovery_summary: Optional[Dict[str, Any]] = None
            if not dry_run and self.coordinator.get_pending_cycles():
                recovery_summary = self._recover_pending_cycles_locked(dry_run=False)

            remaining_budget = self.coordinator.get_remaining_requests()
            if remaining_budget < 3:
                msg = f"Insufficient 24h budget fuse remaining: {remaining_budget}/{self.coordinator.daily_limit}"
                logger.error(msg)
                if not dry_run:
                    self.healthchecks.ping_fail(msg)
                return {
                    "runId": run_id,
                    "status": "BUDGET_EXHAUSTED",
                    "remainingBudget": remaining_budget,
                    "dryRun": dry_run,
                }

            # 4. Ingestion & Archive Data Structures
            source_name = "psx-dps"
            ingest_bars: List[Dict[str, Any]] = []
            ingest_snapshot: Optional[Dict[str, Any]] = None
            ingest_indices: List[Dict[str, Any]] = []
            indices_to_ingest: List[Dict[str, Any]] = []
            archived_files: List[str] = []
            file_endpoints: Dict[str, str] = {}
            file_hashes: Dict[str, str] = {}
            file_metadata: Dict[str, Dict[str, Optional[str]]] = {}
            pending_semantic_hashes: Dict[str, str] = {}
            snapshot_semantic_sha256: Optional[str] = None
            indices_semantic_sha256: Optional[str] = None
            eod_semantic_sha256: Optional[str] = None
            is_snapshot_duplicate = False
            is_indices_duplicate = False
            is_eod_duplicate = False
            primary_payload_sha256: Optional[str] = None

            # 5. Market-wide Snapshot Extraction
            logger.info("Fetching market-wide snapshot from PSX...")
            try:
                snapshot_resp = self.adapter.get_snapshot()
            except Exception as e:
                logger.error("PSX snapshot fetch failed: %s", e)
                if not dry_run:
                    self.healthchecks.ping_fail(f"PSX snapshot failure: {e}")
                return {
                    "runId": run_id,
                    "status": "SOURCE_UNAVAILABLE",
                    "error": str(e),
                    "dryRun": dry_run,
                }

            snapshot_data = snapshot_resp.data
            if not isinstance(snapshot_data, dict):
                msg = f"Snapshot payload is malformed (expected dict, got {type(snapshot_data).__name__})"
                logger.error(msg)
                if not dry_run:
                    self.healthchecks.ping_fail(msg)
                return {
                    "runId": run_id,
                    "status": "SOURCE_MALFORMED",
                    "error": msg,
                    "tradingDate": trading_date,
                    "dryRun": dry_run,
                }

            raw_rows = snapshot_data["rows"] if "rows" in snapshot_data else snapshot_data.get("observations", [])
            if not isinstance(raw_rows, list):
                msg = f"Snapshot rows malformed (expected list, got {type(raw_rows).__name__})"
                logger.error(msg)
                if not dry_run:
                    self.healthchecks.ping_fail(msg)
                return {
                    "runId": run_id,
                    "status": "SOURCE_MALFORMED",
                    "error": msg,
                    "tradingDate": trading_date,
                    "dryRun": dry_run,
                }

            snapshot_candidates = [_build_snapshot_candidate(row) for row in raw_rows]
            audited_snapshots = QuarantineAuditor.deduplicate_and_quarantine(
                snapshot_candidates, record_type="snapshot"
            )
            quarantined_snapshots = [item for item in audited_snapshots if item["is_quarantined"]]
            observations: List[Dict[str, Any]] = []
            for item in audited_snapshots:
                if item["is_quarantined"]:
                    continue
                obs_entry: Dict[str, Any] = {
                    "symbol": item["symbol"],
                    "current": item["current"],
                    "change": item["change"] if item["change"] is not None else 0.0,
                    "changePercent": item["changePercent"] if item["changePercent"] is not None else 0.0,
                    "volume": item["volume"],
                    "high": item["high"],
                    "low": item["low"],
                }
                if item.get("lastUpdated"):
                    obs_entry["lastUpdated"] = item["lastUpdated"]
                observations.append(obs_entry)

            if quarantined_snapshots:
                logger.warning(
                    "Quarantined %d/%d snapshot rows (sample: %s)",
                    len(quarantined_snapshots),
                    len(raw_rows),
                    [(q.get("symbol"), q.get("quarantine_reason")) for q in quarantined_snapshots[:5]],
                )

            if len(raw_rows) > 0 and len(observations) == 0:
                msg = f"All {len(raw_rows)} snapshot rows quarantined (0 valid observations)"
                logger.error(msg)
                if not dry_run:
                    self.healthchecks.ping_fail(msg)
                return {
                    "runId": run_id,
                    "status": "ALL_ROWS_QUARANTINED",
                    "tradingDate": trading_date,
                    "dryRun": dry_run,
                    "rawSnapshotRowsCount": len(raw_rows),
                    "snapshotSymbolsCount": 0,
                    "quarantinedSnapshotCount": len(quarantined_snapshots),
                    "quarantineReasons": [
                        {"symbol": q.get("symbol"), "reason": q.get("quarantine_reason")}
                        for q in quarantined_snapshots[:10]
                    ],
                }

            snapshot_raw_sha256 = snapshot_resp.raw_sha256
            snapshot_source = snapshot_data.get("source") if isinstance(snapshot_data.get("source"), str) else None
            batch_id = str(uuid.uuid4())

            # 6. Per-source/endpoint/date/session SEMANTIC deduplication (distinct from raw hash)
            if observations:
                snapshot_semantic_sha256 = _compute_snapshot_semantic_sha256(observations)
                snapshot_dedup_key = self.coordinator.build_semantic_dedup_key(
                    source_name, "snapshot", trading_date, session_name
                )
                last_snapshot_semantic = self.coordinator.get_last_semantic_hash(
                    source_name, "snapshot", trading_date, session_name
                )
                is_snapshot_duplicate = (last_snapshot_semantic == snapshot_semantic_sha256) and not force
                if is_snapshot_duplicate:
                    logger.info(
                        "Snapshot semantically unchanged for %s/%s on %s [%s].",
                        source_name, "snapshot", trading_date, session_name,
                    )
                else:
                    ingest_snapshot = {
                        "source": source_name,
                        "batchId": batch_id,
                        "tradingDate": trading_date,
                        "session": session_name,
                        "fetchedAtUtc": now_utc,
                        "totalSymbols": len(observations),
                        "observations": observations,
                        "rawSha256": snapshot_raw_sha256,
                        "semanticSha256": snapshot_semantic_sha256,
                    }

                    # Stage locally and commit to private archive (do NOT advance dedup before manifest!)
                    if not dry_run:
                        try:
                            rel_path, comp_sha, meta = self._stage_and_commit_endpoint(
                                source=source_name,
                                endpoint="snapshot",
                                trading_date=trading_date,
                                data=snapshot_data,
                                resp=snapshot_resp,
                                semantic_sha256=snapshot_semantic_sha256,
                                commit_message=f"data(snapshot): {trading_date} batch {batch_id[:8]}",
                            )
                            archived_files.append(rel_path)
                            file_endpoints[rel_path] = "snapshot"
                            if comp_sha:
                                file_hashes[rel_path] = comp_sha
                            if meta is not None:
                                file_metadata[rel_path] = meta
                            pending_semantic_hashes[snapshot_dedup_key] = snapshot_semantic_sha256
                            primary_payload_sha256 = snapshot_semantic_sha256
                        except (ArchiveCommitError, ArchiveCredentialsError) as e:
                            logger.error("Durable archive failure while saving snapshot: %s", e)
                            self.healthchecks.ping_fail(f"Archive failure for snapshot: {e}")
                            return {
                                "runId": run_id,
                                "status": "ARCHIVE_FAILED",
                                "error": str(e),
                                "archivedFiles": archived_files,
                                "tradingDate": trading_date,
                            }

            # 7. Active Indices Extraction (INDEPENDENT of snapshot deduplication!)
            indices_resp = None
            indices_data = None
            if self.coordinator.get_remaining_requests() > 2:
                logger.info("Fetching active market indices...")
                try:
                    indices_resp = self.adapter.get_indices()
                    indices_data = indices_resp.data
                except Exception as e:
                    logger.warning("Optional indices fetch failed (non-fatal): %s", e)
                    indices_resp = None
                    indices_data = None

            quarantined_indices: List[Dict[str, Any]] = []
            if indices_data is not None:
                if isinstance(indices_data, list):
                    idx_list = indices_data
                elif isinstance(indices_data, dict):
                    idx_list = indices_data.get("rows", [])
                else:
                    idx_list = None

                if not isinstance(idx_list, list):
                    msg = "Indices payload is malformed (expected list or dict with rows)"
                    logger.error(msg)
                    if not dry_run and archived_files:
                        partial_manifest = self._build_manifest_payload(
                            cycle_id=run_id,
                            generated_at_utc=now_utc,
                            trading_date=trading_date,
                            source=source_name,
                            total_bars=0,
                            total_snapshots=len(ingest_snapshot["observations"]) if ingest_snapshot else 0,
                            total_indices=0,
                            payload_sha256=primary_payload_sha256 or snapshot_raw_sha256,
                            archived_files=archived_files,
                            file_hashes=file_hashes,
                            file_metadata=file_metadata,
                        )
                        self._safe_record_pending_cycle(run_id, {
                            "cycleId": run_id,
                            "batchId": batch_id,
                            "tradingDate": trading_date,
                            "session": session_name,
                            "source": source_name,
                            "snapshotSource": snapshot_source,
                            "generatedAtUtc": now_utc,
                            "stage": "MANIFEST_PENDING",
                            "archivedFiles": list(archived_files),
                            "fileEndpoints": dict(file_endpoints),
                            "fileHashes": dict(file_hashes),
                            "semanticHashes": dict(pending_semantic_hashes),
                            "manifestPayload": partial_manifest,
                            "attempts": 0,
                            "lastError": msg,
                        })
                    if not dry_run:
                        self.healthchecks.ping_fail(msg)
                    return {
                        "runId": run_id,
                        "status": "SOURCE_MALFORMED",
                        "error": msg,
                        "archivedFiles": archived_files,
                        "tradingDate": trading_date,
                        "dryRun": dry_run,
                    }

                idx_candidates = [idx if isinstance(idx, dict) else {"code": None} for idx in idx_list]
                audited_indices = QuarantineAuditor.deduplicate_and_quarantine(
                    idx_candidates, record_type="index"
                )
                quarantined_indices = [item for item in audited_indices if item["is_quarantined"]]
                if quarantined_indices:
                    logger.warning(
                        "Quarantined %d/%d index rows (sample: %s)",
                        len(quarantined_indices),
                        len(idx_list),
                        [
                            (q.get("code") or q.get("symbol") or q.get("Index"), q.get("quarantine_reason"))
                            for q in quarantined_indices[:5]
                        ],
                    )

                for item in audited_indices:
                    if not item["is_quarantined"]:
                        ingest_indices.append(_normalize_valid_index(item, trading_date, now_utc))

                if len(idx_list) > 0 and len(ingest_indices) == 0:
                    msg = f"All {len(idx_list)} index rows quarantined (0 valid indices)"
                    logger.error(msg)
                    if not dry_run:
                        self.healthchecks.ping_fail(msg)
                    if not dry_run and archived_files:
                        partial_manifest = self._build_manifest_payload(
                            cycle_id=run_id,
                            generated_at_utc=now_utc,
                            trading_date=trading_date,
                            source=source_name,
                            total_bars=0,
                            total_snapshots=len(ingest_snapshot["observations"]) if ingest_snapshot else 0,
                            total_indices=0,
                            payload_sha256=primary_payload_sha256 or snapshot_raw_sha256,
                            archived_files=archived_files,
                            file_hashes=file_hashes,
                            file_metadata=file_metadata,
                        )
                        self._safe_record_pending_cycle(run_id, {
                            "cycleId": run_id,
                            "batchId": batch_id,
                            "tradingDate": trading_date,
                            "session": session_name,
                            "source": source_name,
                            "snapshotSource": snapshot_source,
                            "generatedAtUtc": now_utc,
                            "stage": "MANIFEST_PENDING",
                            "archivedFiles": list(archived_files),
                            "fileEndpoints": dict(file_endpoints),
                            "fileHashes": dict(file_hashes),
                            "semanticHashes": dict(pending_semantic_hashes),
                            "manifestPayload": partial_manifest,
                            "attempts": 0,
                            "lastError": msg,
                        })
                    return {
                        "runId": run_id,
                        "status": "ALL_ROWS_QUARANTINED",
                        "tradingDate": trading_date,
                        "snapshotSymbolsCount": len(observations),
                        "quarantinedSnapshotCount": len(quarantined_snapshots),
                        "indicesCount": 0,
                        "quarantinedIndicesCount": len(quarantined_indices),
                        "archivedFiles": archived_files,
                        "quarantineReasons": [
                            {
                                "code": q.get("code") or q.get("symbol") or q.get("Index"),
                                "reason": q.get("quarantine_reason"),
                            }
                            for q in quarantined_indices[:10]
                        ],
                    }

                if ingest_indices:
                    indices_semantic_sha256 = _compute_indices_semantic_sha256(ingest_indices)
                    indices_dedup_key = self.coordinator.build_semantic_dedup_key(
                        source_name, "indices", trading_date, session_name
                    )
                    last_indices_semantic = self.coordinator.get_last_semantic_hash(
                        source_name, "indices", trading_date, session_name
                    )
                    is_indices_duplicate = (last_indices_semantic == indices_semantic_sha256) and not force
                    if is_indices_duplicate:
                        logger.info(
                            "Indices semantically unchanged for %s/%s on %s [%s].",
                            source_name, "indices", trading_date, session_name,
                        )
                    else:
                        indices_to_ingest = list(ingest_indices)
                        if not dry_run:
                            try:
                                rel_path, comp_sha, meta = self._stage_and_commit_endpoint(
                                    source=source_name,
                                    endpoint="indices",
                                    trading_date=trading_date,
                                    data=indices_data,
                                    resp=indices_resp,
                                    semantic_sha256=indices_semantic_sha256,
                                    commit_message=f"data(indices): {trading_date}",
                                )
                                archived_files.append(rel_path)
                                file_endpoints[rel_path] = "indices"
                                if comp_sha:
                                    file_hashes[rel_path] = comp_sha
                                if meta is not None:
                                    file_metadata[rel_path] = meta
                                pending_semantic_hashes[indices_dedup_key] = indices_semantic_sha256
                                if primary_payload_sha256 is None:
                                    primary_payload_sha256 = indices_semantic_sha256
                            except (ArchiveCommitError, ArchiveCredentialsError) as e:
                                logger.error("Durable archive failure while saving indices: %s", e)
                                msg = f"Archive failure for indices: {e}"
                                if archived_files:
                                    partial_manifest = self._build_manifest_payload(
                                        cycle_id=run_id,
                                        generated_at_utc=now_utc,
                                        trading_date=trading_date,
                                        source=source_name,
                                        total_bars=0,
                                        total_snapshots=len(ingest_snapshot["observations"]) if ingest_snapshot else 0,
                                        total_indices=0,
                                        payload_sha256=primary_payload_sha256 or snapshot_raw_sha256,
                                        archived_files=archived_files,
                                        file_hashes=file_hashes,
                                        file_metadata=file_metadata,
                                    )
                                    self._safe_record_pending_cycle(run_id, {
                                        "cycleId": run_id,
                                        "batchId": batch_id,
                                        "tradingDate": trading_date,
                                        "session": session_name,
                                        "source": source_name,
                                        "snapshotSource": snapshot_source,
                                        "generatedAtUtc": now_utc,
                                        "stage": "MANIFEST_PENDING",
                                        "archivedFiles": list(archived_files),
                                        "fileEndpoints": dict(file_endpoints),
                                        "fileHashes": dict(file_hashes),
                                        "semanticHashes": dict(pending_semantic_hashes),
                                        "manifestPayload": partial_manifest,
                                        "attempts": 0,
                                        "lastError": str(e),
                                    })
                                self.healthchecks.ping_fail(msg)
                                return {
                                    "runId": run_id,
                                    "status": "PARTIAL_ARCHIVE_FAILED",
                                    "error": str(e),
                                    "archivedFiles": archived_files,
                                    "tradingDate": trading_date,
                                }

            # 8. EOD Settlement Reconciliation (independent semantic dedup)
            reconciliation_summary: Optional[Dict[str, Any]] = None
            is_post_close = (
                "post_close" in reason.lower()
                or session_name == "POST_CLOSE_RECONCILIATION"
                or force_eod
            )
            if is_post_close and self.coordinator.get_remaining_requests() > 2:
                logger.info("Running EOD Settlement Reconciliation for %s...", trading_date)
                try:
                    eod_resp = self.adapter.get_historical_date(trading_date)
                    eod_records = eod_resp.data if isinstance(eod_resp.data, list) else eod_resp.data.get("rows", [])
                    reconciliation_summary = self.reconciler.reconcile_trading_day(
                        trading_date=trading_date,
                        official_records=eod_records,
                        preliminary_snapshots=observations,
                    )
                    reconciled_bars = reconciliation_summary.get("bars", [])

                    if eod_records and reconciled_bars:
                        eod_semantic_sha256 = _compute_eod_semantic_sha256(reconciled_bars)
                        eod_dedup_key = self.coordinator.build_semantic_dedup_key(
                            source_name, "historical_date", trading_date, session_name
                        )
                        last_eod_semantic = self.coordinator.get_last_semantic_hash(
                            source_name, "historical_date", trading_date, session_name
                        )
                        is_eod_duplicate = (
                            last_eod_semantic == eod_semantic_sha256
                            and not force
                            and not force_eod
                        )
                        if is_eod_duplicate:
                            logger.info(
                                "EOD settlement semantically unchanged for %s/%s on %s [%s].",
                                source_name, "historical_date", trading_date, session_name,
                            )
                        else:
                            ingest_bars = reconciled_bars
                            if not dry_run:
                                rel_path, comp_sha, meta = self._stage_and_commit_endpoint(
                                    source=source_name,
                                    endpoint="historical_date",
                                    trading_date=trading_date,
                                    data=eod_resp.data,
                                    resp=eod_resp,
                                    semantic_sha256=eod_semantic_sha256,
                                    commit_message=f"data(eod): {trading_date} official settlement",
                                )
                                archived_files.append(rel_path)
                                file_endpoints[rel_path] = "historical_date"
                                if comp_sha:
                                    file_hashes[rel_path] = comp_sha
                                if meta is not None:
                                    file_metadata[rel_path] = meta
                                pending_semantic_hashes[eod_dedup_key] = eod_semantic_sha256
                                if primary_payload_sha256 is None:
                                    primary_payload_sha256 = eod_semantic_sha256
                except NoData as e:
                    logger.warning("EOD settlement table not yet published by PSX DPS for %s: %s", trading_date, e)
                except (ArchiveCommitError, ArchiveCredentialsError) as e:
                    logger.error("Durable archive failure while saving EOD settlement: %s", e)
                    if archived_files:
                        partial_manifest = self._build_manifest_payload(
                            cycle_id=run_id,
                            generated_at_utc=now_utc,
                            trading_date=trading_date,
                            source=source_name,
                            total_bars=0,
                            total_snapshots=len(ingest_snapshot["observations"]) if ingest_snapshot else 0,
                            total_indices=len(indices_to_ingest),
                            payload_sha256=primary_payload_sha256 or snapshot_raw_sha256,
                            archived_files=archived_files,
                            file_hashes=file_hashes,
                            file_metadata=file_metadata,
                        )
                        self._safe_record_pending_cycle(run_id, {
                            "cycleId": run_id,
                            "batchId": batch_id,
                            "tradingDate": trading_date,
                            "session": session_name,
                            "source": source_name,
                            "snapshotSource": snapshot_source,
                            "generatedAtUtc": now_utc,
                            "stage": "MANIFEST_PENDING",
                            "archivedFiles": list(archived_files),
                            "fileEndpoints": dict(file_endpoints),
                            "fileHashes": dict(file_hashes),
                            "semanticHashes": dict(pending_semantic_hashes),
                            "manifestPayload": partial_manifest,
                            "attempts": 0,
                            "lastError": str(e),
                        })
                    self.healthchecks.ping_fail(f"Archive failure for EOD settlement: {e}")
                    return {
                        "runId": run_id,
                        "status": "PARTIAL_ARCHIVE_FAILED" if archived_files else "ARCHIVE_FAILED",
                        "error": str(e),
                        "archivedFiles": archived_files,
                        "tradingDate": trading_date,
                    }
                except Exception as e:
                    logger.error("EOD reconciliation failed: %s", e)
                    if not dry_run:
                        self.healthchecks.ping_fail(f"EOD reconciliation error: {e}")
                    raise

            # 9. Create and Commit Daily Manifest (ONLY referencing successfully verified files)
            manifest_payload = self._build_manifest_payload(
                cycle_id=run_id,
                generated_at_utc=now_utc,
                trading_date=trading_date,
                source=source_name,
                total_bars=len(ingest_bars),
                total_snapshots=len(ingest_snapshot["observations"]) if ingest_snapshot else 0,
                total_indices=len(indices_to_ingest),
                payload_sha256=primary_payload_sha256 or snapshot_semantic_sha256 or snapshot_raw_sha256,
                archived_files=archived_files,
                file_hashes=file_hashes,
                file_metadata=file_metadata,
            )

            has_new_data = bool(ingest_bars or ingest_snapshot or indices_to_ingest)
            ingest_configured = self._ingest_is_configured()
            manifest_path: Optional[str] = None
            pending_entry: Optional[Dict[str, Any]] = None

            if not dry_run and archived_files:
                pending_entry = {
                    "cycleId": run_id,
                    "batchId": batch_id,
                    "tradingDate": trading_date,
                    "session": session_name,
                    "source": source_name,
                    "snapshotSource": snapshot_source,
                    "generatedAtUtc": now_utc,
                    "stage": "MANIFEST_PENDING",
                    "archivedFiles": list(archived_files),
                    "fileEndpoints": dict(file_endpoints),
                    "fileHashes": dict(file_hashes),
                    "semanticHashes": dict(pending_semantic_hashes),
                    "manifestPayload": manifest_payload,
                    "attempts": 0,
                    "lastError": None,
                }
                # Persist recovery metadata BEFORE manifest commit; dedup is NOT advanced yet!
                self.coordinator.record_pending_cycle(run_id, pending_entry)

                try:
                    manifest_path = self.archive_manager.commit_daily_manifest(trading_date, manifest_payload)
                except (ArchiveCommitError, ArchiveCredentialsError) as e:
                    logger.error("Durable daily manifest commit failed: %s", e)
                    self._safe_record_pending_cycle(run_id, {
                        **pending_entry,
                        "attempts": 1,
                        "lastError": str(e),
                    })
                    self.healthchecks.ping_fail(f"Daily manifest commit failure: {e}")
                    return {
                        "runId": run_id,
                        "status": "ARCHIVE_FAILED",
                        "error": str(e),
                        "archivedFiles": archived_files,
                        "tradingDate": trading_date,
                        "cycleId": run_id,
                        "retryFromArchive": True,
                    }

                # ONLY NOW atomically advance semantic dedup and transition/clear pending entry
                next_pending: Optional[Dict[str, Any]] = None
                if has_new_data and ingest_configured:
                    next_pending = {
                        **pending_entry,
                        "stage": "INGEST_PENDING",
                        "manifestPath": manifest_path,
                        "lastError": None,
                    }
                    pending_entry = next_pending
                self.coordinator.complete_manifest_and_advance_dedup(
                    run_id,
                    pending_semantic_hashes,
                    next_pending_entry=next_pending,
                )

            # 10. Ingest to Cloudflare API (if API configured and reachable)
            ingest_payload = {
                "manifest": manifest_payload,
                "bars": ingest_bars,
                "snapshot": ingest_snapshot,
                "indices": indices_to_ingest,
                "collectorRunId": run_id,
                "timestamp": int(datetime.now(timezone.utc).timestamp()),
                "nonce": uuid.uuid4().hex,
            }

            ingest_status = "PENDING"
            if not dry_run and has_new_data:
                if ingest_configured:
                    ok, code, resp_data = self.ingest_client.send_ingestion(ingest_payload)
                    if ok:
                        ingest_status = "ACCEPTED"
                        self.coordinator.clear_pending_cycle(run_id)
                    else:
                        ingest_status = "FAILED"
                        err_msg = f"Cloudflare Ingest HTTP {code}: {resp_data.get('reason', 'Failed')}"
                        if pending_entry is not None:
                            self._safe_record_pending_cycle(run_id, {
                                **pending_entry,
                                "stage": "INGEST_PENDING",
                                "manifestPath": manifest_path,
                                "attempts": 1,
                                "lastError": err_msg,
                            })
                        logger.error("Cloudflare Ingestion API failed (HTTP %d): %s", code, resp_data)
                        self.healthchecks.ping_fail(err_msg)
                        return {
                            "runId": run_id,
                            "status": "INGEST_FAILED",
                            "httpStatus": code,
                            "archivedFiles": archived_files,
                            "manifestPath": manifest_path,
                            "cycleId": run_id,
                            "retryFromArchive": True,
                            "remainingBudget": self.coordinator.get_remaining_requests(),
                        }
                else:
                    ingest_status = "NOT_CONFIGURED"

            # 11. Final Status Determination & Healthchecks Notification
            if recovery_summary and recovery_summary.get("failedCycles"):
                final_status = "PARTIAL_RECOVERY_FAILED"
                remaining_after = self.coordinator.get_remaining_requests()
                err_msg = f"Pending cycle recovery failed: {recovery_summary['failedCycles']}"
                if not dry_run:
                    self.healthchecks.ping_fail(err_msg)
                return {
                    "runId": run_id,
                    "status": final_status,
                    "tradingDate": trading_date,
                    "session": session_name,
                    "dryRun": dry_run,
                    "snapshotSymbolsCount": len(observations),
                    "quarantinedSnapshotCount": len(quarantined_snapshots),
                    "indicesCount": len(ingest_indices),
                    "quarantinedIndicesCount": len(quarantined_indices),
                    "reconciledBarsCount": len(ingest_bars),
                    "reconciliation": reconciliation_summary,
                    "archivedFiles": archived_files,
                    "manifestPath": manifest_path,
                    "dedupKeys": sorted(pending_semantic_hashes.keys()),
                    "pendingRecovery": recovery_summary,
                    "remainingBudget": remaining_after,
                    "ingestStatus": ingest_status,
                }

            any_duplicate = is_snapshot_duplicate or is_indices_duplicate or is_eod_duplicate
            remaining_after = self.coordinator.get_remaining_requests()

            if dry_run:
                ingest_status = "DRY_RUN"
                if not has_new_data and not any_duplicate:
                    final_status = "NO_DATA"
                elif not has_new_data and any_duplicate:
                    final_status = "DRY_RUN_UNCHANGED"
                else:
                    final_status = "DRY_RUN"
                logger.info(
                    "Dry run finished with status %s for %s [%s]: symbols=%d, indices=%d, bars=%d (no archive/ingest/heartbeat emitted)",
                    final_status, trading_date, run_id,
                    len(observations), len(ingest_indices), len(ingest_bars),
                )
            elif not has_new_data and not any_duplicate:
                final_status = "NO_DATA"
                summary_msg = (
                    f"{final_status} {trading_date} [{run_id}]: "
                    f"symbols={len(observations)}, "
                    f"indices={len(ingest_indices)}, "
                    f"bars={len(ingest_bars)}, "
                    f"archived={len(archived_files)}, "
                    f"budget_remaining={remaining_after}/{self.coordinator.daily_limit}"
                )
                logger.error("Collector cycle returned no usable data: %s", summary_msg)
                self.healthchecks.ping_fail(summary_msg)
            elif not has_new_data and any_duplicate:
                final_status = "DATA_UNCHANGED"
                live_publication_pending = any(
                    entry.get("stage") in ("MANIFEST_PENDING", "INGEST_PENDING")
                    for entry in self.coordinator.get_pending_cycles().values()
                    if isinstance(entry, dict)
                )
                if not ingest_configured:
                    ingest_status = "NOT_CONFIGURED"
                elif not live_publication_pending:
                    ingest_status = "UNCHANGED"
                summary_msg = (
                    f"{final_status} {trading_date} [{run_id}]: "
                    f"symbols={len(observations)}, "
                    f"indices={len(ingest_indices)}, "
                    f"bars={len(ingest_bars)}, "
                    f"archived={len(archived_files)}, "
                    f"ingest={ingest_status}, "
                    f"budget_remaining={remaining_after}/{self.coordinator.daily_limit}"
                )
                if ingest_status == "UNCHANGED":
                    self.healthchecks.ping_success(summary_msg)
                else:
                    self.healthchecks.ping_fail(summary_msg)
            elif not archived_files:
                final_status = "ARCHIVE_FAILED"
                summary_msg = (
                    f"{final_status} {trading_date} [{run_id}]: "
                    f"new data present but no files archived, "
                    f"budget_remaining={remaining_after}/{self.coordinator.daily_limit}"
                )
                logger.error(summary_msg)
                self.healthchecks.ping_fail(summary_msg)
            elif ingest_status in ("NOT_CONFIGURED", "PENDING"):
                final_status = "ARCHIVE_COMMITTED_INGEST_PENDING"
                summary_msg = (
                    f"{final_status} {trading_date} [{run_id}]: "
                    f"symbols={len(observations)}, "
                    f"quarantined={len(quarantined_snapshots)}, "
                    f"indices={len(ingest_indices)}, "
                    f"bars={len(ingest_bars)}, "
                    f"archived={len(archived_files)}, "
                    f"ingest={ingest_status}, "
                    f"budget_remaining={remaining_after}/{self.coordinator.daily_limit}"
                )
                self.healthchecks.ping_fail(summary_msg)
            else:
                final_status = "FULLY_SUCCESSFUL_CYCLE"
                summary_msg = (
                    f"{final_status} {trading_date} [{run_id}]: "
                    f"symbols={len(observations)}, "
                    f"quarantined={len(quarantined_snapshots)}, "
                    f"indices={len(ingest_indices)}, "
                    f"bars={len(ingest_bars)}, "
                    f"archived={len(archived_files)}, "
                    f"ingest={ingest_status}, "
                    f"budget_remaining={remaining_after}/{self.coordinator.daily_limit}"
                )
                self.healthchecks.ping_success(summary_msg)

            result: Dict[str, Any] = {
                "runId": run_id,
                "status": final_status,
                "tradingDate": trading_date,
                "session": session_name,
                "dryRun": dry_run,
                "snapshotSymbolsCount": len(observations),
                "quarantinedSnapshotCount": len(quarantined_snapshots),
                "indicesCount": len(ingest_indices),
                "quarantinedIndicesCount": len(quarantined_indices),
                "reconciledBarsCount": len(ingest_bars),
                "reconciliation": reconciliation_summary,
                "archivedFiles": archived_files,
                "manifestPath": manifest_path,
                "dedupKeys": sorted(pending_semantic_hashes.keys()),
                "snapshotSemanticSha256": snapshot_semantic_sha256,
                "indicesSemanticSha256": indices_semantic_sha256,
                "eodSemanticSha256": eod_semantic_sha256,
                "remainingBudget": remaining_after,
                "ingestStatus": ingest_status,
            }
            if recovery_summary is not None:
                result["pendingRecovery"] = recovery_summary
            return result

        except (ArchiveCommitError, ArchiveCredentialsError) as e:
            logger.error("Durable archive failure: %s", e)
            if not dry_run:
                self.healthchecks.ping_fail(f"Archive failure [{run_id}]: {e}")
            return {
                "runId": run_id,
                "status": "ARCHIVE_FAILED",
                "error": str(e),
                "remainingBudget": self.coordinator.get_remaining_requests(),
            }
        except Exception as e:
            logger.exception("Collector execution failed: %s", e)
            if not dry_run:
                self.healthchecks.ping_fail(f"Collector error [{run_id}]: {e}")
            raise
        finally:
            # Sync persistent budget and release lease
            try:
                self.coordinator.release_lease()
            except Exception as e:
                logger.warning("Failed to release lease cleanly: %s", e)

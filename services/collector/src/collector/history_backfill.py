"""Audit and, with verified authorization, migrate official settlement archives."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import os
import re
import sys
from tempfile import TemporaryDirectory
import uuid
from typing import Any

from .adapters.psx_dps_adapter import PSXDPSAdapter
from .archive import ArchiveCommitError, ArchiveCredentialsError, DurableArchiveManager
from .calendar import MarketCalendar, PKT_ZONE
from .ingest_client import IngestClient
from .persistent_budget import BACKFILL_CAPTURE_PENDING, BudgetExceededError, PersistentCoordinator
from .pipeline import CollectorPipeline, _compute_eod_semantic_sha256, _normalize_replayed_eod_row
from .reconciliation import EODReconciler
from .storage import StorageManager
from .vendor.psx_dps.errors import NoData
from .vendor.psx_dps.parsing import table_records

SOURCE = "psx-dps"
MAX_DAYS = 7
MAX_ROWS_PER_DATE = 1_000
MAX_VERSIONS_PER_DATE = 3
MAX_ARCHIVE_BYTES = 1024 * 1024
MAX_RAW_BYTES = 4 * MAX_ARCHIVE_BYTES
SHA256 = re.compile(r"[0-9a-f]{64}")
MAX_CAPTURE_RESERVATIONS = 12
LIVE_REQUEST_RESERVE = 50
ARCHIVE_PAUSE_AT_BYTES = 600 * 1024 * 1024
CAPTURE_ARCHIVE_RESERVATION_BYTES = 2 * 1024 * 1024


class BackfillError(Exception):
    """Failure with a public-safe reason."""


@dataclass
class Coverage:
    day: date
    status: str
    archives: int = 0
    exact_versions: int = 0
    rows: int = 0
    quarantined: int = 0
    duplicate_rows: int = 0
    conflicting_symbols: int = 0
    grade_a: int = 0
    grade_b: int = 0
    compressed_bytes: int = 0

    def summary(self) -> dict[str, Any]:
        return {**vars(self), "day": self.day.isoformat()}


def parse_date(text: str) -> date:
    day = date.fromisoformat(text)
    if text != day.isoformat() or day.year < 1900:
        raise ValueError("Expected a YYYY-MM-DD trading date (year 1900 or later)")
    return day


def date_window(start: date, end: date, now: datetime) -> list[date]:
    length = (end - start).days + 1
    if not 1 <= length <= MAX_DAYS or end >= now.astimezone(PKT_ZONE).date():
        raise BackfillError("Choose 1–7 completed Karachi calendar dates")
    return [start + timedelta(days=offset) for offset in range(length)]


def capture_time(value: Any, day: date, now: datetime) -> str:
    if not isinstance(value, str):
        raise ValueError("Absent source capture time")
    captured = datetime.fromisoformat(value)
    if (
        captured.utcoffset() != timedelta(0)
        or captured > now
        or captured.astimezone(PKT_ZONE).date() < day
    ):
        raise ValueError("Invalid source capture time")
    return captured.isoformat()


def report_rows(raw: bytes, coverage: Coverage, captured: str) -> list[dict[str, Any]]:
    records = table_records(raw.decode("utf-8", errors="strict"))
    if len(records) > MAX_ROWS_PER_DATE:
        raise BackfillError("Settlement row cap exceeded")
    unique: dict[str, dict[str, Any]] = {}
    invalid_symbols = set()
    conflicts = set()
    reconciler = EODReconciler(source_name=SOURCE)
    rows = []
    for record in records:
        normalized = _normalize_replayed_eod_row(record)
        symbol = str(normalized.get("symbol") or "").strip().upper()
        content_date = next(
            (value for key, value in record.items() if key.strip().lower().rstrip("*") == "date"),
            None,
        )
        if content_date is not None and content_date.strip() not in {
            coverage.day.isoformat(), coverage.day.strftime("%d-%m-%Y")
        }:
            coverage.quarantined += 1
            invalid_symbols.add(symbol)
            continue
        rows.append(normalized)
    audited = reconciler.reconcile_trading_day(
        coverage.day.isoformat(), rows, fetched_at_utc=captured,
    )["bars"]
    coverage.quarantined += len(rows) - len(audited)
    for bar in audited:
        symbol = bar["symbol"]
        if bar["isQuarantined"] or bar["volume"] > 2**53 - 1:
            coverage.quarantined += 1
            invalid_symbols.add(symbol)
            continue
        existing = unique.get(symbol)
        if existing is None:
            unique[symbol] = bar
        elif existing["hash"] == bar["hash"]:
            coverage.duplicate_rows += 1
        else:
            conflicts.add(symbol)
    coverage.conflicting_symbols = len(conflicts | (invalid_symbols & unique.keys()))
    usable = [unique[symbol] for symbol in sorted(unique.keys() - conflicts - invalid_symbols)]
    coverage.rows = len(usable)
    coverage.grade_a = sum(bar["dataGrade"] == "GRADE_A" for bar in usable)
    coverage.grade_b = sum(bar["dataGrade"] == "GRADE_B" for bar in usable)
    return usable


def audit_day(
    archive: DurableArchiveManager, day: date, now: datetime,
) -> tuple[Coverage, dict[str, Any] | None]:
    coverage = Coverage(day, "ARCHIVE_GAP")
    iso_day = day.isoformat()
    manifest_bytes, _ = archive.read_remote_file(
        f"manifests/{iso_day}.json", max_bytes=MAX_ARCHIVE_BYTES,
    )
    if manifest_bytes is None:
        if MarketCalendar.is_weekend(day) or MarketCalendar.is_holiday(day):
            coverage.status = "CALENDAR_CLOSED"
        return coverage, None

    manifest = archive._validate_existing_manifest(manifest_bytes)
    if manifest.get("tradingDate") != iso_day:
        raise BackfillError("Archive manifest trading date mismatch")
    root = f"raw/{iso_day.replace('-', '/')}/"
    settlement = re.compile(
        re.escape(f"{root}{SOURCE}_")
        + rf"(?:historical_date|history_date_{re.escape(iso_day)})_.+\.(?:raw|json)\.gz"
    )
    exact = re.compile(
        re.escape(f"{root}{SOURCE}_")
        + rf"(?:historical_date|history_date_{re.escape(iso_day)})_([0-9a-f]{{64}})\.raw\.gz"
    )
    paths = {path for path in manifest["verifiedArchiveFiles"] if settlement.fullmatch(path)}
    coverage.archives = len(paths)
    if not paths:
        coverage.status = "NO_SETTLEMENT_ARCHIVED"
        return coverage, None
    if len(paths) > MAX_VERSIONS_PER_DATE:
        raise BackfillError("Settlement archive version cap exceeded")

    versions = {}
    for cycle in manifest.get("cycles", []):
        if cycle.get("source") != SOURCE:
            continue
        for path in paths.intersection(cycle.get("files", [])):
            if path in versions:
                continue
            match = exact.fullmatch(path)
            compress_hash = cycle.get("fileHashes", {}).get(path)
            metadata = cycle.get("fileMetadata", {}).get(path, {})
            if (
                match is None
                or not isinstance(compress_hash, str)
                or not SHA256.fullmatch(compress_hash)
                or metadata.get("raw_sha256") != match[1]
                or metadata.get("compressed_sha256") != compress_hash
            ):
                continue
            computed_cycle = archive._build_new_cycle(cycle, cycle["files"])
            if (
                computed_cycle["cycleSha256"] != cycle.get("cycleSha256")
                or manifest.get("fileHashes", {}).get(path) != compress_hash
                or manifest.get("fileMetadata", {}).get(path) != metadata
            ):
                raise BackfillError("Settlement archive cycle or cumulative digest mismatch")
            versions[path] = (capture_time(cycle.get("generatedAtUtc"), day, now), compress_hash, metadata)
    coverage.exact_versions = len(versions)
    if len(versions) != len(paths):
        coverage.status = "UNVERIFIED_SETTLEMENT"
        return coverage, None

    selected = None
    selected_digest = None
    totals = (0, 0, 0)
    for path, (captured, compress_hash, metadata) in versions.items():
        compressed, _ = archive.read_remote_file(
            path, max_bytes=MAX_ARCHIVE_BYTES, max_raw_bytes=MAX_RAW_BYTES,
        )
        if compressed is None or archive.compute_sha256(compressed) != compress_hash:
            raise BackfillError("Settlement archive missing or compressed digest mismatch")
        coverage.compressed_bytes += len(compressed)
        sample = Coverage(day, "VERIFIED")
        bars = report_rows(StorageManager.decompress_bytes(compressed), sample, captured)
        totals = (
            totals[0] + sample.quarantined, totals[1] + sample.duplicate_rows,
            totals[2] + sample.conflicting_symbols,
        )
        if not bars:
            coverage.status = "NO_USABLE_SETTLEMENT"
            coverage.quarantined, coverage.duplicate_rows, coverage.conflicting_symbols = totals
            return coverage, None
        digest = _compute_eod_semantic_sha256(bars)
        if selected_digest is not None and digest != selected_digest:
            coverage.status = "UNRESOLVED_ARCHIVE_REVISION"
            coverage.quarantined, coverage.duplicate_rows, coverage.conflicting_symbols = totals
            return coverage, None
        if selected is None:
            selected = (path, captured, compress_hash, metadata, bars, sample)
            selected_digest = digest

    path, captured, compress_hash, metadata, bars, sample = selected
    coverage.rows, coverage.grade_a, coverage.grade_b = sample.rows, sample.grade_a, sample.grade_b
    coverage.quarantined, coverage.duplicate_rows, coverage.conflicting_symbols = totals
    if coverage.conflicting_symbols:
        coverage.status = "UNRESOLVED_ROW_CONFLICT"
        return coverage, None
    coverage.status = "VERIFIED_PARTIAL" if coverage.quarantined else "VERIFIED_SETTLEMENT"
    # The stored capture time and the selected immutable object make retries content-identical.
    manifest_metadata = {key: metadata[key] for key in ("raw_sha256", "compressed_sha256")}
    if isinstance(metadata.get("semantic_sha256"), str) and SHA256.fullmatch(metadata["semantic_sha256"]):
        manifest_metadata["semantic_sha256"] = metadata["semantic_sha256"]
    batch_id = "history-v1-" + StorageManager.hash_payload({
        "tradingDate": iso_day, "capturedAtUtc": captured, "archivePath": path,
        "archiveMetadata": manifest_metadata, "bars": bars,
    })
    data_manifest = CollectorPipeline._build_manifest_payload(
        cycle_id=batch_id, generated_at_utc=captured, trading_date=iso_day, source=SOURCE,
        total_bars=len(bars), total_snapshots=0, total_indices=0, payload_sha256=selected_digest,
        archived_files=[path], file_hashes={path: compress_hash}, file_metadata={path: manifest_metadata},
    )
    return coverage, {
        "manifest": data_manifest, "bars": bars, "snapshot": None, "indices": [],
        "collectorRunId": batch_id,
    }


def projection(coverage: list[Coverage]) -> dict[str, int]:
    rows = sum(item.rows for item in coverage if item.status.startswith("VERIFIED_"))
    dates = sum(item.status.startswith("VERIFIED_") for item in coverage)
    return {
        "candidateRows": rows,
        "estimatedD1Bytes": 2048 * rows + 8192 * dates,
        "estimatedD1Writes": 16 * rows + 100 * dates,
        "archiveBytesRead": sum(item.compressed_bytes for item in coverage),
        "archiveBytesWritten": 0,
        "marketRequests": 0,
    }


def verify_rights(start: date, end: date) -> None:
    reference = os.environ.get("PSX_BACKFILL_RIGHTS_REF", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", reference):
        raise BackfillError("Verified private settlement rights reference is required")
    authorized_start = parse_date(os.environ.get("PSX_BACKFILL_AUTHORIZED_FROM", ""))
    authorized_end = parse_date(os.environ.get("PSX_BACKFILL_AUTHORIZED_TO", ""))
    if not authorized_start <= start <= end <= authorized_end:
        raise BackfillError("Date window exceeds verified private settlement rights")


def verify_capacity(estimated: dict[str, int], batch_id: str, now: datetime) -> None:
    if batch_id != os.environ.get("PSX_BACKFILL_APPROVED_BATCH_ID"):
        raise BackfillError("D1 capacity approval does not match the immutable candidate batch")
    measured_at = datetime.fromisoformat(os.environ.get("PSX_BACKFILL_CAPACITY_OBSERVED_AT", ""))
    if measured_at.utcoffset() != timedelta(0) or not timedelta(0) <= now - measured_at <= timedelta(minutes=30):
        raise BackfillError("A recent UTC D1 Free capacity observation is required")
    if measured_at.date() != now.date():
        raise BackfillError("D1 daily capacity observation predates the UTC quota reset")
    write_room = int(os.environ.get("PSX_BACKFILL_D1_WRITE_HEADROOM", ""))
    byte_room = int(os.environ.get("PSX_BACKFILL_D1_BYTE_HEADROOM", ""))
    if not estimated["estimatedD1Writes"] <= write_room <= 75_000:
        raise BackfillError("Insufficient verified D1 daily write headroom")
    if not estimated["estimatedD1Bytes"] <= byte_room <= 300_000_000:
        raise BackfillError("Insufficient verified D1 database storage headroom")


def publish_one(
    coordinator: PersistentCoordinator, client: IngestClient, payload: dict[str, Any],
) -> dict[str, Any]:
    coordinator.acquire_lease_and_sync()
    try:
        if coordinator.get_pending_cycles():
            raise BackfillError("Collector has unresolved pending publication")
        if not coordinator.is_lease_active():
            raise BackfillError("Shared collector lease is unavailable")
        ok, status, receipt = client.send_ingestion(
            payload,
            timestamp=int(datetime.now(timezone.utc).timestamp()),
            nonce=uuid.uuid4().hex,
            log_error_body=False,
        )
        if not ok:
            raise BackfillError(f"D1 migration request failed (HTTP {status})")
        if (
            not isinstance(receipt, dict)
            or receipt.get("status") != "ACCEPTED"
            or receipt.get("batchId") != payload["collectorRunId"]
            or receipt.get("processedBars") != len(payload["bars"])
            or type(receipt.get("publishVersion")) is not int
            or receipt["publishVersion"] < 1
        ):
            raise BackfillError("D1 migration did not return a matching accepted receipt")
        result = {"publishVersion": receipt["publishVersion"], "idempotent": receipt.get("idempotent") is True}
    finally:
        if not coordinator.release_lease():
            # Avoid masking an original failure; the fenced lease expires server-side.
            print("D1 lease release was not verified", file=sys.stderr)
    return result


class BackfillCaptureCoordinator(PersistentCoordinator):
    """Reserve optional work inside the existing shared D1 request ceiling."""

    def __init__(self):
        super().__init__(backend="d1")
        self.capture_reservations = 0

    def reserve_request(self, endpoint: str) -> None:
        if self.capture_reservations >= MAX_CAPTURE_RESERVATIONS:
            raise BudgetExceededError("Backfill capture reservation cap reached")
        if self.get_remaining_requests() <= LIVE_REQUEST_RESERVE:
            raise BudgetExceededError("Backfill stopped at the ongoing collector reserve")
        super().reserve_request(endpoint)
        self.capture_reservations += 1


def verify_capture_budget(day: date, now: datetime) -> None:
    if os.environ.get("PSX_BACKFILL_APPROVED_CAPTURE_DATE") != day.isoformat():
        raise BackfillError("Fresh source capture requires a date-specific authorization")
    collection_ref = os.environ.get("PSX_BACKFILL_COLLECTION_RIGHTS_REF", "")
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,96}", collection_ref):
        raise BackfillError("Verified automated PSX collection and storage rights are required")
    measured_at = datetime.fromisoformat(os.environ.get("PSX_BACKFILL_ARCHIVE_OBSERVED_AT", ""))
    if measured_at.utcoffset() != timedelta(0) or not timedelta(0) <= now - measured_at <= timedelta(minutes=30):
        raise BackfillError("A recent UTC archive capacity observation is required")
    archive_size = int(os.environ.get("PSX_BACKFILL_ARCHIVE_PACK_BYTES", ""))
    if archive_size < 0 or archive_size + CAPTURE_ARCHIVE_RESERVATION_BYTES >= ARCHIVE_PAUSE_AT_BYTES:
        raise BackfillError("Insufficient private archive headroom for a fresh capture")


def pending_capture_object(
    archive: DurableArchiveManager, day: date, entry: dict[str, Any],
) -> tuple[str, bytes | None, str]:
    path = entry.get("archivePath")
    expected = entry.get("compressedSha256")
    root = f"raw/{day.isoformat().replace('-', '/')}/{SOURCE}_historical_date_"
    if (
        entry.get("stage") != BACKFILL_CAPTURE_PENDING
        or not isinstance(path, str)
        or not re.fullmatch(re.escape(root) + r"[0-9a-f]{64}\.raw\.gz", path)
        or not isinstance(expected, str)
        or not SHA256.fullmatch(expected)
    ):
        raise BackfillError("Pending settlement capture has invalid source bindings")
    compressed, _ = archive.read_remote_file(
        path, retries=1, max_bytes=MAX_ARCHIVE_BYTES, max_raw_bytes=MAX_RAW_BYTES,
    )
    if compressed is not None and archive.compute_sha256(compressed) != expected:
        raise BackfillError("Pending settlement capture checksum mismatch")
    return path, compressed, capture_time(entry.get("capturedAtUtc"), day, datetime.now(timezone.utc))


def capture_one(
    archive: DurableArchiveManager, coordinator: BackfillCaptureCoordinator, day: date,
) -> dict[str, Any]:
    """Fetch one archive gap or finalize its verified object after an interrupted run."""
    iso_day = day.isoformat()
    journal_id = f"backfill-capture-{iso_day}"
    coordinator.acquire_lease_and_sync()
    try:
        pending = coordinator.get_pending_cycles()
        if pending.keys() - {journal_id}:
            raise BackfillError("Other publication work is pending in the collector")
        entry = pending.get(journal_id)
        if entry is not None and not isinstance(entry, dict):
            raise BackfillError("Invalid pending settlement capture")
        if entry is not None:
            path, compressed, captured = pending_capture_object(archive, day, entry)
        else:
            compressed = None

        resumed = compressed is not None
        if not resumed:
            coverage, _ = audit_day(archive, day, datetime.now(timezone.utc))
            if coverage.status == "CALENDAR_CLOSED":
                return {"status": "CALENDAR_CLOSED", "budgetReservations": 0}
            if coverage.status not in {"ARCHIVE_GAP", "NO_SETTLEMENT_ARCHIVED"}:
                return {"status": coverage.status, "budgetReservations": 0}
            if MarketCalendar.is_weekend(day) or MarketCalendar.is_holiday(day):
                return {"status": "CALENDAR_CLOSED", "budgetReservations": 0}
            if coordinator.is_in_cooldown() or coordinator.get_remaining_requests() < (
                LIVE_REQUEST_RESERVE + MAX_CAPTURE_RESERVATIONS
            ):
                raise BackfillError("Shared cooldown or request reserve blocks backfill")
            with TemporaryDirectory(prefix="psx-settlement-") as cache:
                adapter = PSXDPSAdapter(
                    cache_dir=cache, budget_manager=coordinator, timeout_seconds=8,
                    single_response_limit=MAX_RAW_BYTES,
                )
                try:
                    response = adapter.get_historical_date(iso_day)
                except NoData:
                    return {"status": "NO_SOURCE_DATA", "budgetReservations": coordinator.capture_reservations}

            raw = response.raw_bytes
            if response.is_cached or not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_RAW_BYTES:
                raise BackfillError("Official settlement capture lacks a bounded exact response")
            if response.source != SOURCE or response.status_code != 200:
                raise BackfillError("Official settlement response identity was not verified")
            captured = datetime.now(timezone.utc).isoformat()
            path, compressed, _, _ = archive.stage_locally(
                SOURCE, "historical_date", iso_day, response.data, raw_bytes=raw,
            )
            if len(compressed) > MAX_ARCHIVE_BYTES:
                raise BackfillError("Compressed settlement capture exceeds the archive cap")
            coordinator.renew_lease(extension_seconds=300)
            coordinator.record_pending_cycle(journal_id, {
                "stage": BACKFILL_CAPTURE_PENDING,
                "archivePath": path,
                "compressedSha256": archive.compute_sha256(compressed),
                "capturedAtUtc": captured,
            })
            archive.commit_file_to_archive(path, compressed, "data(history): bounded official settlement")
        else:
            raw = StorageManager.decompress_bytes(compressed)

        compressed_hash = archive.compute_sha256(compressed)
        raw_hash = archive.compute_sha256(raw)
        archived = CollectorPipeline._build_manifest_payload(
            cycle_id=f"settlement-{iso_day}-{raw_hash}", generated_at_utc=captured, trading_date=iso_day,
            source=SOURCE, total_bars=0, total_snapshots=0, total_indices=0, payload_sha256=raw_hash,
            archived_files=[path], file_hashes={path: compressed_hash}, file_metadata={
                path: {"raw_sha256": raw_hash, "compressed_sha256": compressed_hash}
            },
        )
        # The capture records bytes and provenance. Row acceptance is a separate audit.
        coordinator.renew_lease(extension_seconds=300)
        archive.commit_daily_manifest(iso_day, archived, max_retries=2)
        coordinator.clear_pending_cycle(journal_id)
        return {"status": "RESUMED_FROM_ARCHIVE" if resumed else "ARCHIVED",
                "budgetReservations": coordinator.capture_reservations,
                "compressedBytes": len(compressed)}
    finally:
        if not coordinator.release_lease():
            print("D1 lease release was not verified", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=parse_date, required=True)
    parser.add_argument("--end", type=parse_date, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--publish", action="store_true", help="Migrate one authorized date to private D1")
    mode.add_argument("--collect", action="store_true", help="Capture or resume one authorized archive gap")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    try:
        days = date_window(args.start, args.end, now)
        verify_rights(args.start, args.end)
        if (args.publish or args.collect) and len(days) != 1:
            raise BackfillError("Capture and publication each accept one trading date per dispatch")
        if args.collect:
            verify_capture_budget(days[0], now)
        with TemporaryDirectory(prefix="psx-history-archive-") as directory:
            archive = DurableArchiveManager(require_remote=True, local_archive_dir=directory)
            archive.verify_private_repo_access()
            if args.collect:
                result = capture_one(archive, BackfillCaptureCoordinator(), days[0])
                print(json.dumps(result), flush=True)
                return 0
            audited = [audit_day(archive, day, now) for day in days]
        coverage = [item for item, _ in audited]
        estimated = projection(coverage)
        print(json.dumps({
            "source": SOURCE, "scope": "archived official daily settlement",
            "coverage": [
                {**item.summary(), "candidateBatchId": payload["collectorRunId"] if payload else None}
                for item, payload in audited
            ],
            "projection": estimated,
            "indexHistory": "UNVERIFIED", "pointInTimeMembership": "UNAVAILABLE",
            "corporateActions": "UNAVAILABLE",
        }), flush=True)
        if args.publish:
            _, payload = audited[0]
            if payload is None:
                raise BackfillError("No verified, conflict-free settlement to publish")
            verify_capacity(estimated, payload["collectorRunId"], datetime.now(timezone.utc))
            coordinator = PersistentCoordinator(backend="d1")
            client = IngestClient()
            if not client.api_url.startswith("https://") or coordinator.api_url != client.api_url:
                raise BackfillError("Publication requires matching HTTPS coordination and ingest endpoints")
            receipt = publish_one(coordinator, client, payload)
            print(json.dumps({"status": "ACCEPTED", **receipt}))
    except BackfillError as err:
        print(str(err), file=sys.stderr)
        return 1
    except (ArchiveCommitError, ArchiveCredentialsError, ValueError) as err:
        print(f"Backfill stopped during archive or configuration validation ({type(err).__name__})", file=sys.stderr)
        return 1
    except Exception as err:
        print(f"Backfill stopped ({type(err).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

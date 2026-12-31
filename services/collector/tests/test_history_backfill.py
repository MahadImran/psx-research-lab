"""Synthetic archive and protected publication contract regressions."""

from datetime import date, datetime, timezone
import json
from unittest.mock import Mock

import pytest

from collector.archive import ArchiveCommitError, ArchiveCredentialsError, DurableArchiveManager
from collector.history_backfill import (
    BackfillError,
    audit_day,
    date_window,
    main,
    projection,
    publish_one,
    verify_capacity,
)

DAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 31, 6, tzinfo=timezone.utc)
CAPTURED = "2026-12-28T12:00:00+00:00"
FULL_ROW = ("SYNTH", "7.00", "8.00", "6.00", "7.50", "1,001", "28-12-2026")
PARTIAL_ROW = ("TEST.B", "4.00", "", "", "3.00", "20", "28-12-2026")


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.delenv("DATA_REPO_TOKEN", raising=False)
    return DurableArchiveManager(local_archive_dir=str(tmp_path), require_remote=False)


def write_archive(archive, rows, cycle_id="run-first", *, endpoint="historical_date", exact=True):
    headers = ("SYMBOL", "OPEN", "HIGH", "LOW", "CLOSE", "VOLUME", "DATE")
    head = "".join(f"<th>{header}</th>" for header in headers)
    body = "".join("<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>" for row in rows)
    raw = f"<table><tr>{head}</tr>{body}</table>".encode()
    metadata = {}
    path, compressed, _, _ = archive.stage_locally(
        "psx-dps", endpoint, DAY.isoformat(), list(rows),
        raw_bytes=raw if exact else None, metadata=metadata,
    )
    archive.commit_file_to_archive(path, compressed, "test synthetic settlement")
    archive.commit_daily_manifest(DAY.isoformat(), {
        "cycleId": cycle_id,
        "source": "psx-dps",
        "tradingDate": DAY.isoformat(),
        "generatedAtUtc": CAPTURED,
        "verifiedArchiveFiles": [path],
        "fileHashes": {path: metadata["compressed_sha256"]},
        "fileMetadata": {path: metadata},
    })
    return path


def test_verified_archive_yields_stable_ingestion_and_quality_counts(archive):
    path = write_archive(archive, [FULL_ROW, FULL_ROW, PARTIAL_ROW])
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "VERIFIED_SETTLEMENT"
    assert (coverage.grade_a, coverage.grade_b, coverage.duplicate_rows) == (1, 1, 1)
    assert coverage.exact_versions == 1
    assert payload["manifest"]["archivePath"] == path
    assert payload["manifest"]["generatedAtUtc"] == CAPTURED
    assert payload["bars"][0]["volume"] == 1001
    assert payload["bars"][1]["high"] is None
    assert {bar["revision"] for bar in payload["bars"]} == {0}
    assert audit_day(archive, DAY, NOW)[1] == payload
    assert projection([coverage])["marketRequests"] == 0


def test_report_keeps_calendar_closure_distinct_from_archive_gap(archive):
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "ARCHIVE_GAP"
    assert payload is None
    sunday, _ = audit_day(archive, date(2026, 12, 27), NOW)
    assert sunday.status == "CALENDAR_CLOSED"


def test_archive_with_other_endpoint_is_not_settlement_coverage(archive):
    write_archive(archive, [FULL_ROW], endpoint="snapshot")
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "NO_SETTLEMENT_ARCHIVED"
    assert payload is None


def test_parsed_only_archive_is_unverified(archive):
    write_archive(archive, [FULL_ROW], exact=False)
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "UNVERIFIED_SETTLEMENT"
    assert payload is None


def test_archival_revisions_are_never_silently_overwritten(archive):
    write_archive(archive, [FULL_ROW])
    revised = (*FULL_ROW[:4], "7.90", *FULL_ROW[5:])
    write_archive(archive, [revised], cycle_id="run-second")
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "UNRESOLVED_ARCHIVE_REVISION"
    assert coverage.exact_versions == 2
    assert payload is None


def test_equivalent_archives_preserve_original_import_identity(archive):
    write_archive(archive, [FULL_ROW, PARTIAL_ROW])
    _, original = audit_day(archive, DAY, NOW)
    write_archive(archive, [PARTIAL_ROW, FULL_ROW], cycle_id="run-second")
    coverage, again = audit_day(archive, DAY, NOW)
    assert coverage.exact_versions == 2
    assert original == again


def test_conflicts_within_archive_block_publication(archive):
    revised = (*FULL_ROW[:4], "7.90", *FULL_ROW[5:])
    write_archive(archive, [FULL_ROW, revised, PARTIAL_ROW])
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "UNRESOLVED_ROW_CONFLICT"
    assert coverage.conflicting_symbols == 1
    assert payload is None


def test_corrupt_or_wrong_date_rows_are_quarantined(archive):
    bad_date = (*FULL_ROW[:-1], "27-12-2026")
    giant_volume = ("BAD", *FULL_ROW[1:5], str(2**53), FULL_ROW[-1])
    write_archive(archive, [bad_date, giant_volume, PARTIAL_ROW])
    coverage, payload = audit_day(archive, DAY, NOW)
    assert coverage.status == "VERIFIED_PARTIAL"
    assert coverage.quarantined == 2
    assert len(payload["bars"]) == 1


def test_tampered_cycle_metadata_cannot_be_replayed(archive, tmp_path):
    write_archive(archive, [FULL_ROW])
    manifest_path = tmp_path / f"manifests/{DAY}.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["cycles"][0]["generatedAtUtc"] = "2026-12-28T13:00:00+00:00"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(BackfillError, match="cycle or cumulative digest mismatch"):
        audit_day(archive, DAY, NOW)


def test_bounded_archive_reader_rejects_large_stored_and_expanded_objects(archive):
    path = write_archive(archive, [FULL_ROW])
    with pytest.raises(ArchiveCommitError, match="stored size cap"):
        archive.read_remote_file(path, max_bytes=1)
    with pytest.raises(ArchiveCommitError, match="uncompressed size cap"):
        archive.read_remote_file(path, max_raw_bytes=1)


@pytest.mark.parametrize("start,end", [(DAY, DAY.replace(day=27)), (DAY.replace(day=20), DAY), (DAY, NOW.date())])
def test_worker_rejects_invalid_or_unbounded_dates(start, end):
    with pytest.raises(BackfillError, match="completed Karachi"):
        date_window(start, end, NOW)


def test_missing_rights_fail_before_archive_access(monkeypatch, capsys):
    monkeypatch.delenv("PSX_BACKFILL_RIGHTS_REF", raising=False)
    monkeypatch.setattr("sys.argv", ["history-backfill", "--start", "2026-10-28", "--end", "2026-10-28"])
    verifier = Mock(side_effect=AssertionError("archive must not be queried"))
    monkeypatch.setattr(DurableArchiveManager, "verify_private_repo_access", verifier)
    assert main() == 1
    verifier.assert_not_called()
    assert "rights reference" in capsys.readouterr().err


def test_public_archive_refused(monkeypatch):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = b'{"full_name":"MahadImran/psx-research-data","private":false}'
    open_url = Mock(return_value=response)
    monkeypatch.setattr("urllib.request.urlopen", open_url)
    with pytest.raises(ArchiveCredentialsError, match="identity was not verified"):
        DurableArchiveManager(token="test-token", require_remote=True).verify_private_repo_access()


def test_capacity_requires_matching_batch_fresh_window_and_both_budgets(monkeypatch):
    estimates = {"estimatedD1Writes": 120, "estimatedD1Bytes": 10240}
    monkeypatch.setenv("PSX_BACKFILL_APPROVED_BATCH_ID", "batch")
    monkeypatch.setenv("PSX_BACKFILL_CAPACITY_OBSERVED_AT", "2026-12-31T05:45:00+00:00")
    monkeypatch.setenv("PSX_BACKFILL_D1_WRITE_HEADROOM", "200")
    monkeypatch.setenv("PSX_BACKFILL_D1_BYTE_HEADROOM", "12000")
    verify_capacity(estimates, "batch", NOW)
    with pytest.raises(BackfillError, match="immutable candidate batch"):
        verify_capacity(estimates, "other", NOW)
    monkeypatch.setenv("PSX_BACKFILL_D1_BYTE_HEADROOM", "10000")
    with pytest.raises(BackfillError, match="storage headroom"):
        verify_capacity(estimates, "batch", NOW)
    monkeypatch.setenv("PSX_BACKFILL_CAPACITY_OBSERVED_AT", "2026-12-31T05:29:00+00:00")
    with pytest.raises(BackfillError, match="recent UTC"):
        verify_capacity(estimates, "batch", NOW)


def test_replay_reuses_immutable_batch_after_lost_response(archive):
    write_archive(archive, [FULL_ROW])
    _, payload = audit_day(archive, DAY, NOW)
    coord = Mock()
    coord.get_pending_cycles.return_value = {}
    client = Mock()
    client.send_ingestion.side_effect = [
        (False, 0, {}),
        (True, 200, {
            "status": "ACCEPTED",
            "batchId": payload["collectorRunId"],
            "processedBars": 1,
            "publishVersion": 42,
            "idempotent": True,
        }),
    ]
    with pytest.raises(BackfillError, match="HTTP 0"):
        publish_one(coord, client, payload)
    result = publish_one(coord, client, payload)
    assert result == {"publishVersion": 42, "idempotent": True}
    first, second = client.send_ingestion.call_args_list
    assert first.args == second.args
    assert first.kwargs["nonce"] != second.kwargs["nonce"]
    assert first.kwargs["log_error_body"] is False
    assert coord.release_lease.call_count == 2
    coord.reserve_request.assert_not_called()


def test_publish_stops_on_unresolved_pending_or_unverified_receipt(archive):
    write_archive(archive, [FULL_ROW])
    _, payload = audit_day(archive, DAY, NOW)
    coord = Mock()
    coord.get_pending_cycles.return_value = {"pending": {}}
    client = Mock()
    with pytest.raises(BackfillError, match="unresolved pending"):
        publish_one(coord, client, payload)
    client.send_ingestion.assert_not_called()
    coord.get_pending_cycles.return_value = {}
    client.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})
    with pytest.raises(BackfillError, match="matching accepted receipt"):
        publish_one(coord, client, payload)
    assert coord.release_lease.call_count == 2


def test_capture_retries_from_verified_archive_after_manifest_failure(archive, monkeypatch):
    from collector.adapters.base import UpstreamResponse
    from collector.history_backfill import capture_one

    raw = (
        b"<table><tr><th>SYMBOL</th><th>OPEN</th><th>CLOSE</th><th>VOLUME</th></tr>"
        b"<tr><td>SYNTH</td><td>7</td><td>8</td><td>101</td></tr></table>"
    )
    adapter = Mock()
    adapter.get_historical_date.return_value = UpstreamResponse(
        "psx-dps", "history_date/2026-12-28", [], archive.compute_sha256(raw), 1, 0,
        raw_bytes=raw,
    )
    make_adapter = Mock(return_value=adapter)
    monkeypatch.setattr("collector.history_backfill.PSXDPSAdapter", make_adapter)
    journal = {}
    coord = Mock()
    coord.get_pending_cycles.side_effect = lambda: dict(journal)
    coord.record_pending_cycle.side_effect = journal.__setitem__
    coord.clear_pending_cycle.side_effect = journal.__delitem__
    coord.get_remaining_requests.return_value = 250
    coord.is_in_cooldown.return_value = False
    coord.capture_reservations = 3
    real_commit = archive.commit_daily_manifest
    monkeypatch.setattr(archive, "commit_daily_manifest", Mock(side_effect=ArchiveCommitError("simulated outage")))
    with pytest.raises(ArchiveCommitError, match="simulated outage"):
        capture_one(archive, coord, DAY)
    assert len(journal) == 1
    entry = next(iter(journal.values()))
    assert entry["stage"] == "BACKFILL_CAPTURE_PENDING"
    assert archive.read_remote_file(entry["archivePath"])[0] is not None
    monkeypatch.setattr(archive, "commit_daily_manifest", real_commit)

    coord.capture_reservations = 0
    assert capture_one(archive, coord, DAY)["status"] == "RESUMED_FROM_ARCHIVE"
    assert not journal
    make_adapter.assert_called_once()
    adapter.get_historical_date.assert_called_once_with(DAY.isoformat())
    coverage, _ = audit_day(archive, DAY, datetime.now(timezone.utc))
    assert coverage.status == "VERIFIED_SETTLEMENT"
    assert coverage.rows == 1


def test_capture_does_not_refetch_a_verified_or_closed_date(archive, monkeypatch):
    from collector.history_backfill import capture_one

    mock_adapter = Mock(side_effect=AssertionError("must not contact the source"))
    monkeypatch.setattr("collector.history_backfill.PSXDPSAdapter", mock_adapter)
    coord = Mock()
    coord.get_pending_cycles.return_value = {}
    assert capture_one(archive, coord, date(2026, 12, 27))["status"] == "CALENDAR_CLOSED"
    write_archive(archive, [FULL_ROW])
    assert capture_one(archive, coord, DAY)["status"] == "VERIFIED_SETTLEMENT"
    mock_adapter.assert_not_called()


def test_capture_reservations_respect_live_reserve_and_hard_cap(monkeypatch):
    from collector.history_backfill import (
        LIVE_REQUEST_RESERVE,
        MAX_CAPTURE_RESERVATIONS,
        BackfillCaptureCoordinator,
    )
    from collector.persistent_budget import BudgetExceededError, PersistentCoordinator

    budget = BackfillCaptureCoordinator()
    remaining = Mock(return_value=LIVE_REQUEST_RESERVE + 50)
    monkeypatch.setattr(budget, "get_remaining_requests", remaining)
    reserve_shared = Mock()
    monkeypatch.setattr(PersistentCoordinator, "reserve_request", reserve_shared)
    for _ in range(MAX_CAPTURE_RESERVATIONS):
        budget.reserve_request("POST /historical")
    with pytest.raises(BudgetExceededError, match="reservation cap"):
        budget.reserve_request("POST /historical")
    assert reserve_shared.call_count == MAX_CAPTURE_RESERVATIONS

    budget.capture_reservations = 0
    remaining.return_value = LIVE_REQUEST_RESERVE
    with pytest.raises(BudgetExceededError, match="ongoing collector reserve"):
        budget.reserve_request("POST /historical")
    assert reserve_shared.call_count == MAX_CAPTURE_RESERVATIONS


def test_capture_requires_date_specific_rights_and_current_archive_budget(monkeypatch):
    from collector.history_backfill import verify_capture_budget

    monkeypatch.setenv("PSX_BACKFILL_APPROVED_CAPTURE_DATE", DAY.isoformat())
    monkeypatch.setenv("PSX_BACKFILL_COLLECTION_RIGHTS_REF", "verified-record-id")
    monkeypatch.setenv("PSX_BACKFILL_ARCHIVE_OBSERVED_AT", NOW.isoformat())
    monkeypatch.setenv("PSX_BACKFILL_ARCHIVE_PACK_BYTES", "200000")
    verify_capture_budget(DAY, NOW)
    with pytest.raises(BackfillError, match="date-specific authorization"):
        verify_capture_budget(date(2026, 12, 29), NOW)
    monkeypatch.setenv("PSX_BACKFILL_ARCHIVE_PACK_BYTES", str(600 * 1024**2))
    with pytest.raises(BackfillError, match="archive headroom"):
        verify_capture_budget(DAY, NOW)


def test_scheduled_pipeline_leaves_backfill_capture_for_its_own_resume():
    from collector.pipeline import CollectorPipeline

    coord = Mock()
    coord.get_pending_cycles.return_value = {
        "backfill-capture-2026-12-28": {"stage": "BACKFILL_CAPTURE_PENDING"},
    }
    pipeline = CollectorPipeline(
        coordinator=coord, adapter=Mock(), archive_manager=Mock(), ingest_client=Mock(),
    )
    summary = pipeline.recover_pending_cycles()
    assert summary["status"] == "BACKFILL_CAPTURE_PENDING"
    assert summary["failedCycles"] == {}
    pipeline.archive_manager.read_remote_file.assert_not_called()
    pipeline.ingest_client.send_ingestion.assert_not_called()


def test_bounded_transport_does_not_probe_retry_or_decode_unbounded_response(tmp_path, monkeypatch):
    from collector.vendor.psx_dps import transport
    from collector.vendor.psx_dps.errors import UpstreamError

    instance = transport.Transport(state_dir=str(tmp_path), throttle=Mock(), breaker=Mock())
    instance.single_response_limit = 4
    monkeypatch.setattr(instance, "select_node", Mock(side_effect=AssertionError("no origin failover")))
    response = Mock(status=200)
    response.getheader.return_value = None
    response.read.return_value = b"12345"
    connection = Mock()
    connection.getresponse.return_value = response
    open_connection = Mock(return_value=connection)
    monkeypatch.setattr(instance, "_open", open_connection)
    instance.budget_recorder = Mock()
    with pytest.raises(UpstreamError, match="byte limit"):
        instance.request("/historical", body={"date": str(DAY)})
    response.read.assert_called_once_with(5)
    connection.close.assert_called_once()
    open_connection.assert_called_once_with(transport.HOST, instance.timeout)
    instance.budget_recorder.record_request.assert_called_once_with("POST /historical")

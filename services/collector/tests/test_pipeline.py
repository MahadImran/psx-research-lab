import pytest
from unittest.mock import patch, MagicMock
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.adapters.base import UpstreamResponse
from collector.archive import DurableArchiveManager, ArchiveCommitError
from collector.healthchecks import HealthchecksNotifier
from collector.ingest_client import IngestClient
from collector.persistent_budget import PersistentCoordinator, LeaseConflictError
from collector.pipeline import CollectorPipeline
from collector.reconciliation import EODReconciler


def test_pipeline_skips_when_market_closed():
    pipeline = CollectorPipeline()
    # Mock should_scheduled_collector_run to return False
    with patch("collector.calendar.MarketCalendar.should_scheduled_collector_run", return_value=(False, "Market closed (WEEKEND)")):
        with patch.object(pipeline.healthchecks, "ping_skip") as mock_skip:
            res = pipeline.run(force=False)
            assert res["status"] == "MARKET_CLOSED"
            assert "WEEKEND" in res["reason"]
            mock_skip.assert_called_once()


def test_pipeline_skips_on_lease_conflict():
    pipeline = CollectorPipeline()
    with patch("collector.calendar.MarketCalendar.should_scheduled_collector_run", return_value=(True, "Market active")):
        with patch.object(pipeline.coordinator, "acquire_lease_and_sync", side_effect=LeaseConflictError("Lease held by other runner")):
            with patch.object(pipeline.healthchecks, "ping_skip") as mock_skip:
                res = pipeline.run(force=True)
                assert res["status"] == "SKIPPED_LEASE_CONFLICT"
                mock_skip.assert_called_once()


def test_pipeline_full_run_with_fixtures(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    # Mock adapter responses
    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={
            "rows": [
                {"symbol": "OGDC", "current": 136.5, "change": 1.2, "percentChange": 0.88, "volume": 50000},
                {"symbol": "ENGROH", "current": 285.0, "change": -2.0, "percentChange": -0.7, "volume": 12000},
            ]
        },
        raw_sha256="e" * 64,
        record_count=2,
        duration_ms=45.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[
            {"code": "KSE100", "current": 85500.0, "change": 350.0, "percentChange": 0.41, "volume": 120000000}
        ],
        raw_sha256="f" * 64,
        record_count=1,
        duration_ms=30.0,
        status_code=200,
    )

    mock_ingest = MagicMock()
    mock_ingest.api_url = "https://api.psxresearchlab.com"
    mock_ingest.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
        ingest_client=mock_ingest,
    )

    with patch.object(mock_hc, "ping_start") as mock_start, \
         patch.object(mock_hc, "ping_success") as mock_success:

        res = pipeline.run(force=True, dry_run=False)

        assert res["status"] == "FULLY_SUCCESSFUL_CYCLE"
        assert res["snapshotSymbolsCount"] == 2
        assert res["indicesCount"] == 1
        assert res["ingestStatus"] == "ACCEPTED"
        assert len(res["archivedFiles"]) in (2, 3)

        mock_start.assert_called_once()
        mock_success.assert_called_once()
        mock_ingest.send_ingestion.assert_called_once()

        # Check lease was released in finally
        state = mock_coordinator.load_remote_state()
        assert state.get("lease") is None


def test_pipeline_fails_closed_on_archive_failure(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = MagicMock()
    mock_archive.stage_locally.return_value = ("raw/2026/11/02/file.json.gz", b"fake", "hash", 100)
    mock_archive.commit_file_to_archive.side_effect = ArchiveCommitError("Remote git commit failed (HTTP 500)")

    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=20.0,
        status_code=200,
    )

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
    )

    with patch.object(mock_hc, "ping_fail") as mock_fail:
        res = pipeline.run(force=True, dry_run=False)
        assert res["status"] == "ARCHIVE_FAILED"
        assert "Remote git commit failed" in res["error"]
        mock_fail.assert_called_once()


def test_pipeline_reports_ingest_failure(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=20.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[],
        raw_sha256="b" * 64,
        record_count=0,
        duration_ms=10.0,
        status_code=200,
    )

    mock_ingest = MagicMock()
    mock_ingest.api_url = "https://api.psxresearchlab.com"
    mock_ingest.send_ingestion.return_value = (False, 401, {"reason": "HMAC signature failed"})

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
        ingest_client=mock_ingest,
    )

    with patch.object(mock_hc, "ping_fail") as mock_fail:
        res = pipeline.run(force=True, dry_run=False)
        assert res["status"] == "INGEST_FAILED"
        assert res["httpStatus"] == 401
        mock_fail.assert_called_once()


def test_snapshot_archive_success_followed_by_index_archive_failure_reports_partial_failure(tmp_path):
    """
    Proves Item 3: When snapshot archives successfully, but index archiving fails,
    the pipeline MUST return PARTIAL_ARCHIVE_FAILED and emit ping_fail, never
    misrepresenting the run as complete.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="s" * 64,
        record_count=1,
        duration_ms=20.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="i" * 64,
        record_count=1,
        duration_ms=20.0,
        status_code=200,
    )

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
    )

    # Let snapshot archive succeed, but mock index commit to fail
    orig_commit = mock_archive.commit_file_to_archive
    def commit_side_effect(rel_path, content_bytes, commit_message):
        if "indices" in rel_path:
            raise ArchiveCommitError("Remote GitHub API timed out committing indices shard")
        return orig_commit(rel_path, content_bytes, commit_message)

    with patch.object(mock_archive, "commit_file_to_archive", side_effect=commit_side_effect), \
         patch.object(mock_hc, "ping_fail") as mock_fail:

        res = pipeline.run(force=True, dry_run=False)

        assert res["status"] == "PARTIAL_ARCHIVE_FAILED"
        assert len(res["archivedFiles"]) == 1  # Snapshot was archived
        assert "snapshot" in res["archivedFiles"][0]
        assert "Remote GitHub API timed out" in res["error"]
        mock_fail.assert_called_once()


def test_durable_snapshot_deduplication_skips_duplicate_archive(tmp_path):
    """
    When semantically identical observations arrive for the same source/endpoint/date/session
    (even if raw_sha256 differs), the pipeline skips re-archiving and reports DATA_UNCHANGED.
    When a distinct observation arrives, it archives the new object and updates semantic dedup
    ONLY after durable manifest verification. Legacy snapshot_hashes is not conflated.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url=None)

    mock_adapter = MagicMock()
    # Cycle 1: raw hash '1111...'
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "SYS", "current": 450.0, "volume": 5000}]},
        raw_sha256="1" * 64,
        record_count=1,
        duration_ms=20.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[],
        raw_sha256="0" * 64,
        record_count=0,
        duration_ms=10.0,
        status_code=200,
    )

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
    )

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        # Run 1: Distinct snapshot -> archived, manifest committed, semantic hash recorded
        res1 = pipeline.run(force=False, dry_run=False)
        assert any("snapshot" in f for f in res1["archivedFiles"])
        assert res1["manifestPath"] is not None
        sem1 = mock_coordinator.get_last_semantic_hash("psx-dps", "snapshot", res1["tradingDate"], "REGULAR_SESSION")
        assert sem1 == res1["snapshotSemanticSha256"]
        assert sem1 != "1" * 64
        # Legacy raw-hash table is NOT advanced by pipeline
        assert mock_coordinator.get_last_snapshot_hash("psx-dps", res1["tradingDate"]) is None

        # Run 2: DIFFERENT raw_sha256, IDENTICAL semantic data -> skipped as DATA_UNCHANGED!
        mock_adapter.get_snapshot.return_value = UpstreamResponse(
            source="psx-dps",
            endpoint="snapshot",
            data={"rows": [{"symbol": "SYS", "current": "450.00", "volume": "5,000"}]},
            raw_sha256="9" * 64,
            record_count=1,
            duration_ms=20.0,
            status_code=200,
        )
        res2 = pipeline.run(force=False, dry_run=False)
        assert res2["status"] == "DATA_UNCHANGED"
        assert len(res2["archivedFiles"]) == 0

        # Run 3: Distinct new price -> archives new snapshot object and updates semantic hash
        mock_adapter.get_snapshot.return_value = UpstreamResponse(
            source="psx-dps",
            endpoint="snapshot",
            data={"rows": [{"symbol": "SYS", "current": 455.0, "volume": 6000}]},
            raw_sha256="2" * 64,
            record_count=1,
            duration_ms=20.0,
            status_code=200,
        )
        res3 = pipeline.run(force=False, dry_run=False)
        assert any("snapshot" in f for f in res3["archivedFiles"])
        sem3 = mock_coordinator.get_last_semantic_hash("psx-dps", "snapshot", res3["tradingDate"], "REGULAR_SESSION")
        assert sem3 == res3["snapshotSemanticSha256"]
        assert sem3 != sem1


def test_pipeline_skips_on_source_cooldown():
    pipeline = CollectorPipeline()
    with patch("collector.calendar.MarketCalendar.should_scheduled_collector_run", return_value=(True, "Market active")):
        with patch.object(pipeline.coordinator, "acquire_lease_and_sync"):
            with patch.object(pipeline.coordinator, "is_in_cooldown", return_value=True):
                with patch.object(pipeline.coordinator, "get_remaining_cooldown_seconds", return_value=95.5):
                    pipeline.coordinator.cooldown_until = "2026-11-03T19:00:00Z"
                    with patch.object(pipeline.healthchecks, "ping_skip") as mock_skip:
                        res = pipeline.run(force=True)
                        assert res["status"] == "SOURCE_COOLDOWN"
                        assert "cooldown" in res["reason"]
                        mock_skip.assert_called_once()


def test_pipeline_handles_nodata_in_eod_reconciliation(tmp_path):
    from collector.vendor.psx_dps.errors import NoData

    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.5, "change": 1.2, "percentChange": 0.88, "volume": 50000}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=45.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[],
        raw_sha256="b" * 64,
        record_count=0,
        duration_ms=10.0,
        status_code=200,
    )
    # EOD raises NoData because market just closed and DPS date table is pending
    mock_adapter.get_eod.side_effect = NoData("no rows (settlement pending)")

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
    )

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("CLOSED", True)):
        res = pipeline.run(force=True, force_eod=True, dry_run=False)
        # Should gracefully finish and commit the snapshot manifest rather than crashing
        assert res["status"] in ("FULLY_SUCCESSFUL_CYCLE", "ARCHIVE_COMMITTED_INGEST_PENDING")
        assert any("snapshot" in f for f in res["archivedFiles"])


def test_pipeline_quarantines_malformed_and_duplicate_snapshot_and_parses_psx_dps_indices(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={
            "rows": [
                {"symbol": "OGDC", "current": "136.50", "change": "1.20", "percentChange": "0.88%", "high": "137.00", "low": "135.00", "volume": "50,000"},
                {"symbol": "OGDC", "current": 137.0, "change": 1.7, "percentChange": 1.25, "volume": 51000},  # duplicate symbol
                {"symbol": "NAN_SYM", "current": float("nan"), "change": 0.0, "percentChange": 0.0, "volume": 100},
                {"symbol": "INF_SYM", "current": float("inf"), "change": 0.0, "percentChange": 0.0, "volume": 100},
                {"symbol": "BOOL_SYM", "current": True, "change": 0.0, "percentChange": 0.0, "volume": 100},
                {"symbol": "NA_SYM", "current": "N/A", "change": "--", "volume": ""},
                {"symbol": "BAD_GEOM", "current": 150.0, "high": 145.0, "low": 140.0, "volume": 100},
                {"symbol": "NEG_VOL", "current": 150.0, "volume": -10},
            ]
        },
        raw_sha256="c" * 64,
        record_count=8,
        duration_ms=25.0,
        status_code=200,
    )
    mock_adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[
            {"Index": "KSE100", "Current": "166,409.25", "High": "167,100.50", "Low": "165,800.00", "Change": "350.25", "% Change": "0.21%"},
            {"Index": "KMIALLSHR", "Current": "82,150.10", "High": None, "Low": None, "Change": "-120.00", "% Change": "-0.15%"},
            {"Index": "KSE100", "Current": "166,410.00", "Change": "351.00", "% Change": "0.21%"},  # duplicate code
            {"Index": "BADIDX", "Current": "N/A", "Change": "0.0", "% Change": "0.0%"},
        ],
        raw_sha256="d" * 64,
        record_count=4,
        duration_ms=20.0,
        status_code=200,
    )

    mock_ingest = MagicMock()
    mock_ingest.api_url = "https://api.psxresearchlab.com"
    mock_ingest.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
        ingest_client=mock_ingest,
    )

    with patch.object(mock_hc, "ping_success") as mock_success:
        res = pipeline.run(force=True, dry_run=False)

    assert res["status"] == "FULLY_SUCCESSFUL_CYCLE"
    assert res["snapshotSymbolsCount"] == 1
    assert res["quarantinedSnapshotCount"] == 7
    assert res["indicesCount"] == 2
    assert res["quarantinedIndicesCount"] == 2
    mock_success.assert_called_once()

    sent_payload = mock_ingest.send_ingestion.call_args[0][0]
    assert len(sent_payload["snapshot"]["observations"]) == 1
    assert sent_payload["snapshot"]["observations"][0]["symbol"] == "OGDC"
    assert sent_payload["snapshot"]["observations"][0]["current"] == 136.5
    assert sent_payload["snapshot"]["observations"][0]["volume"] == 50000

    assert len(sent_payload["indices"]) == 2
    assert sent_payload["indices"][0]["code"] == "KSE100"
    assert sent_payload["indices"][0]["current"] == 166409.25
    assert sent_payload["indices"][0]["changePercent"] == 0.21
    assert sent_payload["indices"][1]["code"] == "KMIALLSHR"
    assert sent_payload["indices"][1]["current"] == 82150.10


def test_pipeline_fails_closed_when_all_snapshot_rows_quarantined(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_archive = MagicMock()
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")
    mock_ingest = MagicMock()
    mock_ingest.api_url = "https://api.psxresearchlab.com"

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={
            "rows": [
                {"symbol": "BAD1", "current": "N/A", "volume": ""},
                {"symbol": "BAD2", "current": -5.0, "volume": 100},
                {"symbol": "BAD3", "current": float("nan"), "volume": 100},
            ]
        },
        raw_sha256="e" * 64,
        record_count=3,
        duration_ms=15.0,
        status_code=200,
    )

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        archive_manager=mock_archive,
        healthchecks=mock_hc,
        ingest_client=mock_ingest,
    )

    with patch.object(mock_hc, "ping_fail") as mock_fail, \
         patch.object(mock_hc, "ping_success") as mock_success:
        res = pipeline.run(force=True, dry_run=False)

    assert res["status"] == "ALL_ROWS_QUARANTINED"
    assert res["snapshotSymbolsCount"] == 0
    assert res["quarantinedSnapshotCount"] == 3
    mock_fail.assert_called_once()
    mock_success.assert_not_called()
    mock_archive.commit_file_to_archive.assert_not_called()
    mock_ingest.send_ingestion.assert_not_called()


def test_pipeline_fails_closed_when_snapshot_payload_is_malformed_structure(tmp_path):
    state_file = str(tmp_path / "state.json")
    mock_coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    mock_hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    mock_adapter = MagicMock()
    mock_adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": "not-a-list"},
        raw_sha256="f" * 64,
        record_count=0,
        duration_ms=10.0,
        status_code=200,
    )

    pipeline = CollectorPipeline(
        adapter=mock_adapter,
        coordinator=mock_coordinator,
        healthchecks=mock_hc,
    )

    with patch.object(mock_hc, "ping_fail") as mock_fail, \
         patch.object(mock_hc, "ping_success") as mock_success:
        res_dry = pipeline.run(force=True, dry_run=True)

    assert res_dry["status"] == "SOURCE_MALFORMED"
    mock_fail.assert_not_called()
    mock_success.assert_not_called()

    with patch.object(mock_hc, "ping_fail") as mock_fail, \
         patch.object(mock_hc, "ping_success") as mock_success:
        res = pipeline.run(force=True, dry_run=False)

    assert res["status"] == "SOURCE_MALFORMED"
    mock_fail.assert_called_once()
    mock_success.assert_not_called()


def test_unchanged_snapshot_with_changed_indices_archives_indices(tmp_path):
    """
    When stock snapshot is semantically unchanged but indices change, the pipeline
    must skip re-archiving snapshot, MUST still archive and ingest indices, commit
    the daily manifest, advance ONLY the indices dedup hash, and report success
    (never DATA_UNCHANGED).
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")
    ingest = MagicMock()
    ingest.api_url = "https://api.psxresearchlab.com"
    ingest.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})

    adapter = MagicMock()
    snap_resp = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.5, "volume": 50000}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_snapshot.return_value = snap_resp
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="b" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc, ingest_client=ingest)

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)), \
         patch.object(hc, "ping_success"):
        res1 = pipeline.run(force=False, dry_run=False)
        assert res1["status"] == "FULLY_SUCCESSFUL_CYCLE"
        snap_sem = coord.get_last_semantic_hash("psx-dps", "snapshot", res1["tradingDate"], "REGULAR_SESSION")
        idx_sem_1 = coord.get_last_semantic_hash("psx-dps", "indices", res1["tradingDate"], "REGULAR_SESSION")
        assert snap_sem is not None and idx_sem_1 is not None

        # Cycle 2: identical snapshot, CHANGED indices
        adapter.get_indices.return_value = UpstreamResponse(
            source="psx-dps",
            endpoint="indices",
            data=[{"code": "KSE100", "current": 85555.0, "volume": 1500}],
            raw_sha256="c" * 64,
            record_count=1,
            duration_ms=10.0,
        )
        ingest.send_ingestion.reset_mock()
        res2 = pipeline.run(force=False, dry_run=False)

        assert res2["status"] == "FULLY_SUCCESSFUL_CYCLE"
        assert len(res2["archivedFiles"]) == 1
        assert "indices" in res2["archivedFiles"][0]
        assert not any("snapshot" in f for f in res2["archivedFiles"])

        sent = ingest.send_ingestion.call_args[0][0]
        assert sent["snapshot"] is None
        assert len(sent["indices"]) == 1
        assert sent["indices"][0]["current"] == 85555.0

        assert coord.get_last_semantic_hash("psx-dps", "snapshot", res1["tradingDate"], "REGULAR_SESSION") == snap_sem
        idx_sem_2 = coord.get_last_semantic_hash("psx-dps", "indices", res1["tradingDate"], "REGULAR_SESSION")
        assert idx_sem_2 is not None and idx_sem_2 != idx_sem_1


def test_dedup_scoped_by_session_and_eod_independence(tmp_path):
    """
    Semantic dedup keys include session so identical payloads in distinct sessions
    are independent, and unchanged snapshot+indices with new EOD still archives EOD.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url=None)
    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.5, "volume": 50000}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="b" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_historical_date.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="historical_date",
        data=[{"symbol": "OGDC", "open": 135.0, "high": 137.0, "low": 134.5, "close": 136.5, "volume": 50000}],
        raw_sha256="d" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("FRIDAY_SESSION_1", True)):
        r1 = pipeline.run(force=False, dry_run=False)
        assert len(r1["archivedFiles"]) == 2

    # Same data in FRIDAY_SESSION_2 is a separate session key -> archived again
    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("FRIDAY_SESSION_2", True)):
        r2 = pipeline.run(force=False, dry_run=False)
        assert len(r2["archivedFiles"]) == 2

    # POST_CLOSE_RECONCILIATION: first run archives snapshot + indices + EOD
    with patch("collector.pipeline.MarketCalendar.should_scheduled_collector_run", return_value=(True, "post_close")), \
         patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("POST_CLOSE_RECONCILIATION", True)):
        r3 = pipeline.run(force=False, dry_run=False)
        assert any("historical_date" in f for f in r3["archivedFiles"])

        # Same snapshot & indices, CHANGED EOD -> ONLY EOD archived
        adapter.get_historical_date.return_value = UpstreamResponse(
            source="psx-dps",
            endpoint="historical_date",
            data=[{"symbol": "OGDC", "open": 135.0, "high": 137.5, "low": 134.5, "close": 136.8, "volume": 52000}],
            raw_sha256="e" * 64,
            record_count=1,
            duration_ms=10.0,
        )
        r4 = pipeline.run(force=False, dry_run=False)
        assert r4["status"] != "DATA_UNCHANGED"
        assert len(r4["archivedFiles"]) == 1
        assert "historical_date" in r4["archivedFiles"][0]

        # All 3 unchanged -> DATA_UNCHANGED
        r5 = pipeline.run(force=False, dry_run=False)
        assert r5["status"] == "DATA_UNCHANGED"
        assert r5["archivedFiles"] == []


def test_dedup_not_advanced_when_manifest_commit_fails_and_recovers_without_refetch(tmp_path):
    """
    If commit_daily_manifest fails, semantic dedup MUST NOT advance, ping_fail must be
    sent, and recover_pending_cycles must commit the manifest purely from archive with
    zero PSX adapter calls, then advance semantic dedup.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.5, "volume": 50000}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="b" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)

    with patch.object(archive, "commit_daily_manifest", side_effect=ArchiveCommitError("manifest write failed")), \
         patch.object(hc, "ping_fail") as mock_fail, \
         patch.object(hc, "ping_success") as mock_success, \
         patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        res = pipeline.run(force=False, dry_run=False)

    assert res["status"] == "ARCHIVE_FAILED"
    assert res["retryFromArchive"] is True
    mock_fail.assert_called_once()
    mock_success.assert_not_called()
    assert coord.semantic_hashes == {}
    pending = coord.get_pending_cycles()
    assert res["cycleId"] in pending
    assert pending[res["cycleId"]]["stage"] == "MANIFEST_PENDING"

    # Recovery runs with ZERO upstream PSX calls
    adapter.reset_mock()
    adapter.get_snapshot.side_effect = AssertionError("must not refetch PSX snapshot")
    adapter.get_indices.side_effect = AssertionError("must not refetch PSX indices")

    rec = pipeline.recover_pending_cycles()
    assert rec["status"] == "RECOVERY_SUCCEEDED"
    assert res["cycleId"] in rec["recoveredManifests"]
    assert coord.get_pending_cycles() == {}
    assert coord.get_last_semantic_hash("psx-dps", "snapshot", res["tradingDate"], "REGULAR_SESSION") is not None
    assert coord.get_last_semantic_hash("psx-dps", "indices", res["tradingDate"], "REGULAR_SESSION") is not None


def test_ingest_failure_retries_from_raw_archive_without_refetch(tmp_path):
    """
    When ingestion fails after durable manifest commit, the cycle stays INGEST_PENDING.
    A subsequent recover_pending_cycles() replays exact .raw.gz objects (JSON snapshot +
    HTML indices) from archive, verifies compressed SHA-256, and retries API ingestion
    with zero PSX upstream calls.
    """
    import json
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    snap_raw_dict = {"rows": [{"symbol": "OGDC", "current": 136.5, "volume": 50000}]}
    snap_raw_bytes = json.dumps(snap_raw_dict, indent=2).encode("utf-8")
    idx_html_bytes = (
        b"<table><thead><tr><th>Index</th><th>Current</th><th>Change</th><th>% Change</th></tr></thead>"
        b"<tbody><tr><td>KSE100</td><td>85,500.25</td><td>350.00</td><td>0.41%</td></tr></tbody></table>"
    )

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data=snap_raw_dict,
        raw_sha256=archive.compute_sha256(snap_raw_bytes),
        record_count=1,
        duration_ms=10.0,
        raw_bytes=snap_raw_bytes,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"Index": "KSE100", "Current": "85,500.25", "Change": "350.00", "% Change": "0.41%"}],
        raw_sha256=archive.compute_sha256(idx_html_bytes),
        record_count=1,
        duration_ms=10.0,
        raw_bytes=idx_html_bytes,
    )

    ingest = MagicMock()
    ingest.api_url = "https://api.psxresearchlab.com"
    ingest.send_ingestion.return_value = (False, 503, {"reason": "Service unavailable"})

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc, ingest_client=ingest)

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)), \
         patch.object(hc, "ping_fail") as mock_fail:
        res = pipeline.run(force=False, dry_run=False)

    assert res["status"] == "INGEST_FAILED"
    assert res["retryFromArchive"] is True
    assert all(p.endswith(".raw.gz") for p in res["archivedFiles"])
    mock_fail.assert_called_once()
    pending = coord.get_pending_cycles()
    assert pending[res["cycleId"]]["stage"] == "INGEST_PENDING"

    # Verify manifest recorded distinct raw_sha256, semantic_sha256, compressed_sha256
    manifest_bytes, _ = archive.read_remote_file(res["manifestPath"])
    manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
    for p in res["archivedFiles"]:
        meta = manifest_obj["fileMetadata"][p]
        assert meta["raw_sha256"] != meta["compressed_sha256"]
        assert meta["raw_sha256"] != meta["semantic_sha256"]
        assert manifest_obj["fileHashes"][p] == meta["compressed_sha256"]

    # Retry ingestion strictly from archive with ZERO PSX calls
    adapter.get_snapshot.side_effect = AssertionError("must not refetch PSX snapshot")
    adapter.get_indices.side_effect = AssertionError("must not refetch PSX indices")
    ingest.send_ingestion.reset_mock()
    ingest.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})

    rec = pipeline.recover_pending_cycles()
    assert rec["status"] == "RECOVERY_SUCCEEDED"
    assert res["cycleId"] in rec["recoveredIngests"]
    assert coord.get_pending_cycles() == {}

    replayed = ingest.send_ingestion.call_args[0][0]
    assert replayed["snapshot"]["observations"][0]["symbol"] == "OGDC"
    assert replayed["snapshot"]["observations"][0]["current"] == 136.5
    assert replayed["indices"][0]["code"] == "KSE100"
    assert replayed["indices"][0]["current"] == 85500.25


def test_partial_indices_failure_leaves_dedup_unadvanced_and_recovers_snapshot_only(tmp_path):
    """
    When snapshot archives cleanly but indices archive fails, dedup MUST NOT advance.
    Recovery commits the snapshot-only manifest and advances ONLY the snapshot dedup key.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="s" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="i" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    orig_commit = archive.commit_file_to_archive

    def fail_indices(rel_path, content_bytes, commit_message):
        if "indices" in rel_path:
            raise ArchiveCommitError("indices commit failed")
        return orig_commit(rel_path, content_bytes, commit_message)

    with patch.object(archive, "commit_file_to_archive", side_effect=fail_indices), \
         patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)), \
         patch.object(hc, "ping_fail") as mock_fail:
        res = pipeline.run(force=False, dry_run=False)

    assert res["status"] == "PARTIAL_ARCHIVE_FAILED"
    mock_fail.assert_called_once()
    assert coord.semantic_hashes == {}
    assert len(coord.get_pending_cycles()) == 1

    adapter.get_snapshot.side_effect = AssertionError("must not refetch")
    adapter.get_indices.side_effect = AssertionError("must not refetch")
    rec = pipeline.recover_pending_cycles()
    assert rec["status"] == "RECOVERY_SUCCEEDED"
    assert coord.get_last_semantic_hash("psx-dps", "snapshot", res["tradingDate"], "REGULAR_SESSION") is not None
    assert coord.get_last_semantic_hash("psx-dps", "indices", res["tradingDate"], "REGULAR_SESSION") is None


def test_pending_ingest_corrupt_archive_fails_closed(tmp_path):
    """If an archived file is corrupted before ingest replay, recovery fails closed without calling ingest API."""
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[],
        raw_sha256="b" * 64,
        record_count=0,
        duration_ms=10.0,
    )
    ingest = MagicMock()
    ingest.api_url = "https://api.psxresearchlab.com"
    ingest.send_ingestion.return_value = (False, 500, {"error": "down"})

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc, ingest_client=ingest)
    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        res = pipeline.run(force=False, dry_run=False)
    assert res["status"] == "INGEST_FAILED"

    # Tamper with archived file bytes
    tampered_path = os.path.join(archive_dir, res["archivedFiles"][0])
    with open(tampered_path, "wb") as f:
        f.write(b"corrupted-bytes")

    ingest.send_ingestion.reset_mock()
    with patch.object(hc, "ping_fail") as mock_fail:
        rec = pipeline.recover_pending_cycles()
    assert rec["status"] == "RECOVERY_FAILED"
    assert res["cycleId"] in rec["failedCycles"]
    assert "hash mismatch" in rec["failedCycles"][res["cycleId"]].lower()
    ingest.send_ingestion.assert_not_called()
    mock_fail.assert_called_once()
    assert res["cycleId"] in coord.get_pending_cycles()


def test_dedup_state_commit_failure_does_not_emit_ping_success(tmp_path):
    """If advancing semantic dedup fails after manifest commit, pipeline must fail closed."""
    from collector.persistent_budget import RemoteStateError

    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[],
        raw_sha256="b" * 64,
        record_count=0,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    with patch.object(coord, "complete_manifest_and_advance_dedup", side_effect=RemoteStateError("state write failed")), \
         patch.object(hc, "ping_fail") as mock_fail, \
         patch.object(hc, "ping_success") as mock_success:
        with pytest.raises(RemoteStateError):
            pipeline.run(force=True, dry_run=False)

    mock_fail.assert_called_once()
    mock_success.assert_not_called()


def test_dry_run_does_not_advance_dedup_or_record_pending(tmp_path):
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    hc = HealthchecksNotifier(ping_url=None)

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="b" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    pipeline = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    res = pipeline.run(force=True, dry_run=True)
    assert res["archivedFiles"] == []
    assert coord.semantic_hashes == {}
    assert coord.get_pending_cycles() == {}


def test_raw_html_replay_parity_market_watch_allshr_and_eod(tmp_path):
    """
    Verifies real HTML .raw.gz replay parity with live pipeline parsing:
    1) Uppercase /market-watch HTML preserves OPEN/HIGH/LOW/CHANGE (%) fields.
    2) ALLSHR fallback HTML omits percentChange (matches PSXDPSAdapter.get_snapshot() parity).
    3) historical_date .raw.gz HTML replays reconciled EOD bars without PSX calls.
    """
    # Case 1: Uppercase /market-watch HTML snapshot + EOD HTML
    mw_html = (
        b"<table><thead><tr>"
        b"<th>SYMBOL</th><th>LDCP</th><th>OPEN</th><th>HIGH</th><th>LOW</th>"
        b"<th>CURRENT</th><th>CHANGE</th><th>CHANGE (%)</th><th>VOLUME</th>"
        b"</tr></thead><tbody><tr>"
        b"<td>OGDC</td><td>135.00</td><td>135.50</td><td>137.00</td><td>134.50</td>"
        b"<td>136.50</td><td>1.50</td><td>1.11%</td><td>50,000</td>"
        b"</tr></tbody></table>"
    )
    mw_data = {
        "source": "psx-dps",
        "rows": [{
            "symbol": "OGDC", "open": 135.5, "high": 137.0, "low": 134.5,
            "current": 136.5, "change": 1.5, "percentChange": 1.11, "volume": 50000,
        }],
    }
    eod_html = (
        b"<table><thead><tr>"
        b"<th>SYMBOL</th><th>OPEN</th><th>HIGH</th><th>LOW</th><th>CLOSE</th><th>VOLUME</th>"
        b"</tr></thead><tbody><tr>"
        b"<td>OGDC</td><td>135.50</td><td>137.00</td><td>134.50</td><td>136.50</td><td>50000</td>"
        b"</tr></tbody></table>"
    )
    eod_data = [{"symbol": "OGDC", "open": 135.5, "high": 137.0, "low": 134.5, "close": 136.5, "volume": 50000}]

    coord1 = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s1.json"), daily_limit=250, require_remote=False)
    archive1 = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a1"), require_remote=False)
    ingest1 = MagicMock()
    ingest1.api_url = "https://api.psxresearchlab.com"
    ingest1.send_ingestion.return_value = (False, 503, {"reason": "down"})

    adapter1 = MagicMock()
    adapter1.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot", data=mw_data,
        raw_sha256=archive1.compute_sha256(mw_html), record_count=1, duration_ms=10.0, raw_bytes=mw_html,
    )
    adapter1.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices", data=[], raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )
    adapter1.get_historical_date.return_value = UpstreamResponse(
        source="psx-dps", endpoint="historical_date", data=eod_data,
        raw_sha256=archive1.compute_sha256(eod_html), record_count=1, duration_ms=10.0, raw_bytes=eod_html,
    )
    p1 = CollectorPipeline(adapter=adapter1, coordinator=coord1, archive_manager=archive1, healthchecks=HealthchecksNotifier(ping_url=None), ingest_client=ingest1)

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("POST_CLOSE_RECONCILIATION", True)):
        r1 = p1.run(force=False, force_eod=True, dry_run=False)
    assert r1["status"] == "INGEST_FAILED"
    live_snap_semantic = ingest1.send_ingestion.call_args[0][0]["snapshot"]["semanticSha256"]

    adapter1.get_snapshot.side_effect = AssertionError("must not refetch")
    adapter1.get_historical_date.side_effect = AssertionError("must not refetch")
    ingest1.send_ingestion.reset_mock()
    ingest1.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})

    # dry_run recovery reports DRY_RUN_PENDING when pending cycles exist
    dry_rec = p1.recover_pending_cycles(dry_run=True)
    assert dry_rec["status"] == "DRY_RUN_PENDING"
    assert r1["cycleId"] in dry_rec["pendingCycleIds"]

    rec1 = p1.recover_pending_cycles()
    assert rec1["status"] == "RECOVERY_SUCCEEDED"
    replayed1 = ingest1.send_ingestion.call_args[0][0]
    snap_obs = replayed1["snapshot"]["observations"][0]
    assert snap_obs["high"] == 137.0
    assert snap_obs["low"] == 134.5
    assert snap_obs["changePercent"] == 1.11
    assert replayed1["snapshot"]["semanticSha256"] == live_snap_semantic
    assert len(replayed1["bars"]) == 1
    assert replayed1["bars"][0]["symbol"] == "OGDC"
    assert replayed1["bars"][0]["close"] == 136.5

    # Case 2: ALLSHR fallback HTML omits percentChange on live adapter -> replay MUST match!
    allshr_html = (
        b"<table><thead><tr>"
        b"<th>SYMBOL</th><th>NAME</th><th>CURRENT</th><th>CHANGE</th><th>% CHANGE</th><th>VOLUME</th>"
        b"</tr></thead><tbody><tr>"
        b"<td>OGDC</td><td>Oil & Gas</td><td>136.50</td><td>1.50</td><td>1.11%</td><td>50,000</td>"
        b"</tr></tbody></table>"
    )
    allshr_live_data = {
        "source": "psx-dps-allshr",
        "rows": [{"symbol": "OGDC", "name": "Oil & Gas", "current": 136.5, "change": 1.5, "volume": 50000}],
    }
    coord2 = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s2.json"), daily_limit=250, require_remote=False)
    archive2 = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a2"), require_remote=False)
    ingest2 = MagicMock()
    ingest2.api_url = "https://api.psxresearchlab.com"
    ingest2.send_ingestion.return_value = (False, 503, {"reason": "down"})

    adapter2 = MagicMock()
    adapter2.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot", data=allshr_live_data,
        raw_sha256=archive2.compute_sha256(allshr_html), record_count=1, duration_ms=10.0, raw_bytes=allshr_html,
    )
    adapter2.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices", data=[], raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )
    p2 = CollectorPipeline(adapter=adapter2, coordinator=coord2, archive_manager=archive2, healthchecks=HealthchecksNotifier(ping_url=None), ingest_client=ingest2)

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        r2 = p2.run(force=False, dry_run=False)
    assert r2["status"] == "INGEST_FAILED"
    live_allshr_sem = ingest2.send_ingestion.call_args[0][0]["snapshot"]["semanticSha256"]

    adapter2.get_snapshot.side_effect = AssertionError("must not refetch")
    ingest2.send_ingestion.reset_mock()
    ingest2.send_ingestion.return_value = (True, 200, {"status": "ACCEPTED"})
    rec2 = p2.recover_pending_cycles()
    assert rec2["status"] == "RECOVERY_SUCCEEDED"
    replayed2 = ingest2.send_ingestion.call_args[0][0]
    assert replayed2["snapshot"]["observations"][0]["changePercent"] == 0.0
    assert replayed2["snapshot"]["semanticSha256"] == live_allshr_sem


def test_malformed_indices_after_snapshot_archive_records_pending_manifest(tmp_path):
    """Malformed indices after snapshot commit must not drop the snapshot or advance dedup."""
    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a"), require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/test-uuid")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64, record_count=1, duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices",
        data="not-a-list-or-dict",
        raw_sha256="b" * 64, record_count=0, duration_ms=10.0,
    )
    p = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)), \
         patch.object(hc, "ping_fail") as mock_fail:
        res = p.run(force=False, dry_run=False)
    assert res["status"] == "SOURCE_MALFORMED"
    mock_fail.assert_called_once()
    assert coord.semantic_hashes == {}
    assert len(coord.get_pending_cycles()) == 1


# ---------------------------------------------------------------------------
# M2-06: Status semantics, Healthchecks truthfulness, CLI exit codes & creds
# ---------------------------------------------------------------------------

def test_dry_run_status_and_no_healthchecks_heartbeat(tmp_path):
    """Dry run with valid data must return DRY_RUN, never ARCHIVE_COMMITTED_INGEST_PENDING, and emit no pings."""
    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a"), require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345678-1234-1234-1234-123456789012")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64,
        record_count=1,
        duration_ms=10.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps",
        endpoint="indices",
        data=[{"code": "KSE100", "current": 85000.0, "volume": 1000}],
        raw_sha256="b" * 64,
        record_count=1,
        duration_ms=10.0,
    )

    p = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    with patch.object(hc, "ping_start") as m_start, \
         patch.object(hc, "ping_success") as m_ok, \
         patch.object(hc, "ping_fail") as m_fail, \
         patch.object(hc, "ping_skip") as m_skip:
        res = p.run(force=True, dry_run=True)

    assert res["status"] == "DRY_RUN"
    assert res["dryRun"] is True
    assert res["ingestStatus"] == "DRY_RUN"
    assert res["archivedFiles"] == []
    m_start.assert_not_called()
    m_ok.assert_not_called()
    m_fail.assert_not_called()
    m_skip.assert_not_called()


def test_dry_run_unchanged_and_no_data_statuses(tmp_path):
    """Dry run distinguishes DRY_RUN_UNCHANGED and NO_DATA without emitting Healthchecks pings."""
    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a"), require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345678-1234-1234-1234-123456789012")
    adapter = MagicMock()
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices", data=[], raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )

    # First: empty snapshot -> NO_DATA in dry run
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot", data={"rows": []}, raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )
    p = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    with patch.object(hc, "ping_success") as m_ok, patch.object(hc, "ping_fail") as m_fail:
        res_empty = p.run(force=True, dry_run=True)
    assert res_empty["status"] == "NO_DATA"
    m_ok.assert_not_called()
    m_fail.assert_not_called()

    # Second: seed a real archive, then dry run with same data -> DRY_RUN_UNCHANGED
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64, record_count=1, duration_ms=5.0,
    )
    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        p.run(force=False, dry_run=False)
        with patch.object(hc, "ping_start") as m_start, patch.object(hc, "ping_success") as m_ok:
            res_unchanged = p.run(force=False, dry_run=True)
    assert res_unchanged["status"] == "DRY_RUN_UNCHANGED"
    m_start.assert_not_called()
    m_ok.assert_not_called()


def test_empty_payload_returns_no_data_and_pings_fail(tmp_path):
    """Non-dry-run empty snapshot + empty indices must return NO_DATA and ping_fail, never ping_success."""
    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=250, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a"), require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345678-1234-1234-1234-123456789012")

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot", data={"rows": []}, raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices", data=[], raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )

    p = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc)
    with patch.object(hc, "ping_fail") as m_fail, patch.object(hc, "ping_success") as m_ok:
        res = p.run(force=True, dry_run=False)

    assert res["status"] == "NO_DATA"
    assert res["archivedFiles"] == []
    m_fail.assert_called_once()
    m_ok.assert_not_called()


def test_archive_committed_ingest_pending_uses_configured_budget_limit(tmp_path):
    """When ingest is not configured and archive succeeds, status is ARCHIVE_COMMITTED_INGEST_PENDING with truthful summary."""
    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=120, require_remote=False)
    archive = DurableArchiveManager(token=None, local_archive_dir=str(tmp_path / "a"), require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345678-1234-1234-1234-123456789012")
    ingest = MagicMock()
    ingest.api_url = ""

    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64, record_count=1, duration_ms=5.0,
    )
    adapter.get_indices.return_value = UpstreamResponse(
        source="psx-dps", endpoint="indices", data=[], raw_sha256="0" * 64, record_count=0, duration_ms=5.0,
    )

    p = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=archive, healthchecks=hc, ingest_client=ingest)
    with patch.object(hc, "ping_success") as m_ok, patch.object(hc, "ping_fail") as m_fail:
        res = p.run(force=True, dry_run=False)

    assert res["status"] == "ARCHIVE_COMMITTED_INGEST_PENDING"
    assert res["ingestStatus"] == "NOT_CONFIGURED"
    m_ok.assert_not_called()
    m_fail.assert_called_once()
    summary = m_fail.call_args[0][0]
    assert "ARCHIVE_COMMITTED_INGEST_PENDING" in summary
    assert "ingest=NOT_CONFIGURED" in summary
    assert "/120" in summary


def test_bad_repository_credentials_archive_and_remote_state(tmp_path):
    """ArchiveCredentialsError returns ARCHIVE_FAILED with ping_fail; RemoteStateError pings fail and re-raises."""
    from collector.archive import ArchiveCredentialsError
    from collector.persistent_budget import RemoteStateError

    coord = PersistentCoordinator(token=None, local_state_file=str(tmp_path / "s.json"), daily_limit=250, require_remote=False)
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345678-1234-1234-1234-123456789012")

    # 1. RemoteStateError during lease acquisition
    p_remote = CollectorPipeline(coordinator=coord, healthchecks=hc)
    with patch("collector.calendar.MarketCalendar.should_scheduled_collector_run", return_value=(True, "active")), \
         patch.object(coord, "acquire_lease_and_sync", side_effect=RemoteStateError("401 Bad credentials")), \
         patch.object(hc, "ping_fail") as m_fail, \
         patch.object(hc, "ping_success") as m_ok:
        with pytest.raises(RemoteStateError):
            p_remote.run(force=False, dry_run=False)
    m_fail.assert_called_once()
    m_ok.assert_not_called()

    # 2. ArchiveCredentialsError during snapshot commit
    mock_archive = MagicMock()
    mock_archive.stage_locally.return_value = ("raw/2026/12/30/file.json.gz", b"x", "h", 1)
    mock_archive.commit_file_to_archive.side_effect = ArchiveCredentialsError("DATA_REPO_TOKEN rejected (HTTP 403)")
    adapter = MagicMock()
    adapter.get_snapshot.return_value = UpstreamResponse(
        source="psx-dps", endpoint="snapshot",
        data={"rows": [{"symbol": "OGDC", "current": 136.0, "volume": 100}]},
        raw_sha256="a" * 64, record_count=1, duration_ms=5.0,
    )
    p_cred = CollectorPipeline(adapter=adapter, coordinator=coord, archive_manager=mock_archive, healthchecks=hc)
    with patch.object(hc, "ping_fail") as m_fail, patch.object(hc, "ping_success") as m_ok:
        res = p_cred.run(force=True, dry_run=False)
    assert res["status"] == "ARCHIVE_FAILED"
    assert "DATA_REPO_TOKEN" in res["error"]
    m_fail.assert_called_once()
    m_ok.assert_not_called()


def test_cli_exit_codes_and_redacted_credential_errors(capsys, monkeypatch):
    """CLI cmd_run maps statuses to accurate exit codes and redacts secret env values on fatal errors."""
    import argparse
    import json
    from collector import cli
    from collector.persistent_budget import RemoteStateError

    args = argparse.Namespace(force=False, force_eod=False, dry_run=False)

    for ok_status in (
        "FULLY_SUCCESSFUL_CYCLE",
        "DATA_UNCHANGED",
        "ARCHIVE_COMMITTED_INGEST_PENDING",
        "DRY_RUN",
        "DRY_RUN_UNCHANGED",
        "MARKET_CLOSED",
        "SKIPPED_LEASE_CONFLICT",
        "SOURCE_COOLDOWN",
    ):
        with patch.object(cli, "CollectorPipeline") as mock_cls:
            mock_cls.return_value.run.return_value = {"status": ok_status}
            with pytest.raises(SystemExit) as exc:
                cli.cmd_run(args)
            assert exc.value.code == 0, f"Expected exit 0 for {ok_status}"
        capsys.readouterr()

    for fail_status in (
        "NO_DATA",
        "ALL_ROWS_QUARANTINED",
        "SOURCE_MALFORMED",
        "SOURCE_UNAVAILABLE",
        "ARCHIVE_FAILED",
        "PARTIAL_ARCHIVE_FAILED",
        "PARTIAL_RECOVERY_FAILED",
        "INGEST_FAILED",
        "BUDGET_EXHAUSTED",
    ):
        with patch.object(cli, "CollectorPipeline") as mock_cls:
            mock_cls.return_value.run.return_value = {"status": fail_status}
            with pytest.raises(SystemExit) as exc:
                cli.cmd_run(args)
            assert exc.value.code == 1, f"Expected exit 1 for {fail_status}"
        capsys.readouterr()

    secret_token = "ghp_SUPER_SECRET_REPO_TOKEN_12345"
    monkeypatch.setenv("DATA_REPO_TOKEN", secret_token)
    with patch.object(cli, "CollectorPipeline") as mock_cls:
        mock_cls.return_value.run.side_effect = RemoteStateError(f"Auth failed with token {secret_token}")
        with pytest.raises(SystemExit) as exc:
            cli.cmd_run(args)
        assert exc.value.code == 1
    out = capsys.readouterr().out
    assert secret_token not in out
    parsed = json.loads(out)
    assert parsed["status"] == "REMOTE_STATE_ERROR"
    assert "[REDACTED]" in parsed["error"]

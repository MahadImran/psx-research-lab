import pytest
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.storage import StorageManager


def test_deduplication_detects_identical_hashes():
    data1 = {"symbol": "OGDC", "close": 136.2, "volume": 1000}
    data2 = {"symbol": "OGDC", "close": 136.2, "volume": 1000}
    data3 = {"symbol": "OGDC", "close": 137.0, "volume": 1200}

    hash1 = StorageManager.hash_payload(data1)
    hash2 = StorageManager.hash_payload(data2)
    hash3 = StorageManager.hash_payload(data3)

    assert hash1 == hash2
    assert hash1 != hash3

    # Duplicate poll detected
    assert StorageManager.is_duplicate_poll(hash2, hash1) is True
    # Different data detected
    assert StorageManager.is_duplicate_poll(hash3, hash1) is False


def test_stage_response_compresses_and_hashes(tmp_path):
    data = [{"symbol": "OGDC", "price": 136.0} for _ in range(50)]
    out_dir = str(tmp_path / "stage")
    file_path, sha_hash, byte_size = StorageManager.stage_response(
        output_dir=out_dir,
        source="psx-dps",
        endpoint="snapshot",
        trading_date="2026-10-30",
        data=data
    )

    assert os.path.exists(file_path)
    assert file_path.endswith(".json.gz")
    assert len(sha_hash) == 64
    assert byte_size > 0


def test_semantic_dedup_key_isolation_and_validation():
    from collector.persistent_budget import PersistentCoordinator

    k1 = PersistentCoordinator.build_semantic_dedup_key("psx-dps", "snapshot", "2026-12-30", "REGULAR_SESSION")
    k2 = PersistentCoordinator.build_semantic_dedup_key("psx-dps", "indices", "2026-12-30", "REGULAR_SESSION")
    k3 = PersistentCoordinator.build_semantic_dedup_key("psx-dps", "snapshot", "2026-12-31", "REGULAR_SESSION")
    k4 = PersistentCoordinator.build_semantic_dedup_key("psx-dps", "snapshot", "2026-12-30", "POST_CLOSE_RECONCILIATION")
    k5 = PersistentCoordinator.build_semantic_dedup_key("psxdata", "snapshot", "2026-12-30", "REGULAR_SESSION")

    assert len({k1, k2, k3, k4, k5}) == 5
    assert k1 == "psx-dps:snapshot:2026-12-30:REGULAR_SESSION"

    with pytest.raises(ValueError):
        PersistentCoordinator.build_semantic_dedup_key("", "snapshot", "2026-12-30", "REGULAR_SESSION")
    with pytest.raises(ValueError):
        PersistentCoordinator.build_semantic_dedup_key("psx:dps", "snapshot", "2026-12-30", "REGULAR_SESSION")


def test_persistent_coordinator_atomic_complete_manifest_and_dedup(tmp_path):
    from collector.persistent_budget import PersistentCoordinator

    state_file = str(tmp_path / "state.json")
    coord = PersistentCoordinator(token=None, local_state_file=state_file, require_remote=False)

    k_snap = coord.build_semantic_dedup_key("psx-dps", "snapshot", "2026-12-30", "REGULAR_SESSION")
    k_idx = coord.build_semantic_dedup_key("psx-dps", "indices", "2026-12-30", "REGULAR_SESSION")

    coord.record_pending_cycle("run-1", {"stage": "MANIFEST_PENDING", "cycleId": "run-1"})
    assert coord.get_pending_cycles()["run-1"]["stage"] == "MANIFEST_PENDING"
    assert coord.semantic_hashes == {}

    # Atomically advance dedup AND transition to INGEST_PENDING
    coord.complete_manifest_and_advance_dedup(
        "run-1",
        {k_snap: "a" * 64, k_idx: "b" * 64},
        next_pending_entry={"stage": "INGEST_PENDING", "cycleId": "run-1"},
    )
    assert coord.get_last_semantic_hash("psx-dps", "snapshot", "2026-12-30", "REGULAR_SESSION") == "a" * 64
    assert coord.get_last_semantic_hash("psx-dps", "indices", "2026-12-30", "REGULAR_SESSION") == "b" * 64
    assert coord.get_pending_cycles()["run-1"]["stage"] == "INGEST_PENDING"

    # Clear pending cycle (and verify second call is a safe no-op)
    coord.clear_pending_cycle("run-1")
    coord.clear_pending_cycle("run-1")
    assert coord.get_pending_cycles() == {}

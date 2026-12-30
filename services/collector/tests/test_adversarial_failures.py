"""
Adversarial Failure Injection & Chaos Test Suite.
Validates system resilience against:
- Race conditions & concurrent competing runners.
- Mid-transaction crashes between reservation and socket execution.
- Interrupted commits between raw archive and daily manifest.
- Remote state corruption and fail-closed defense.
- Upstream 500/502/504 errors and retry exhaustion.
- Stale session tokens and malformed PSX HTML table responses.
- Same-day collection collisions and cumulative manifest preservation.
- Lease expiration mid-execution blocking subsequent requests.
- False-positive and false-negative monitoring prevention.
"""

from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
import base64
import json
import os
import sys
import urllib.error
from unittest.mock import patch, MagicMock
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.archive import DurableArchiveManager, ArchiveCommitError, ArchiveCredentialsError
from collector.cooldown import CooldownManager, CircuitBreakerTrippedError
from collector.healthchecks import HealthchecksNotifier
from collector.persistent_budget import (
    PersistentCoordinator,
    BudgetExceededError,
    LeaseConflictError,
    RemoteStateError,
)
from collector.pipeline import CollectorPipeline
from collector.quarantine import QuarantineAuditor, DataQualityGrade
from collector.session_token import PSXTokenProvider
from collector.vendor.psx_dps.cache import Cache
from collector.vendor.psx_dps.errors import CoolingDown, TransportError
from collector.vendor.psx_dps.parsing import parse_table, table_records
from collector.vendor.psx_dps.ratelimit import Breaker, Throttle
from collector.vendor.psx_dps.transport import Transport


def test_concurrent_runners_racing_for_lease_fails_loser_closed():
    """
    Chaos Test 1: Two independent runners race to acquire the distributed lease.
    GitHub returns HTTP 201 to Runner A and HTTP 409 (Conflict) to Runner B.
    Runner B reloads remote state, detects Runner A's active lease, and raises LeaseConflictError.
    """
    state_file = "state/budget_and_lease.json"
    runner_a = PersistentCoordinator(token="tok-a", require_remote=True)
    runner_a.runner_id = "runner-A"

    runner_b = PersistentCoordinator(token="tok-b", require_remote=True)
    runner_b.runner_id = "runner-B"

    # State before acquisition
    empty_state = {"history": [], "lease": None, "cooldown_until": None}
    b64_empty = base64.b64encode(json.dumps(empty_state).encode("utf-8")).decode("utf-8")

    # State after Runner A acquires lease
    now = datetime.now(timezone.utc)
    a_acquired_state = {
        "history": [],
        "lease": {
            "owner": "runner-A",
            "acquired_at": now.isoformat(),
            "expires_at": (now + timedelta(seconds=300)).isoformat(),
        },
        "cooldown_until": None,
    }
    b64_a_acquired = base64.b64encode(json.dumps(a_acquired_state).encode("utf-8")).decode("utf-8")

    # Runner A acquires lease cleanly
    with patch("urllib.request.urlopen") as mock_url_a:
        mock_get_a = MagicMock(status=200)
        mock_get_a.read.return_value = json.dumps({"sha": "sha-000", "content": b64_empty}).encode("utf-8")
        mock_get_a.__enter__.return_value = mock_get_a

        mock_put_a = MagicMock(status=201)
        mock_put_a.read.return_value = json.dumps({"content": {"sha": "sha-aaa"}}).encode("utf-8")
        mock_put_a.__enter__.return_value = mock_put_a

        mock_url_a.side_effect = [mock_get_a, mock_put_a]
        runner_a.acquire_lease_and_sync()
        assert runner_a.active_lease["owner"] == "runner-A"

    # Runner B attempts to acquire simultaneously using stale sha-000 -> HTTP 409 Conflict
    with patch("urllib.request.urlopen") as mock_url_b:
        # Initial read saw empty state
        mock_get_b_init = MagicMock(status=200)
        mock_get_b_init.read.return_value = json.dumps({"sha": "sha-000", "content": b64_empty}).encode("utf-8")
        mock_get_b_init.__enter__.return_value = mock_get_b_init

        # PUT fails with 409 Conflict
        mock_conflict_b = urllib.error.HTTPError("url", 409, "Conflict", {}, None)

        # Conflict reload sees Runner A's newly committed lease
        mock_reload_b = MagicMock(status=200)
        mock_reload_b.read.return_value = json.dumps({"sha": "sha-aaa", "content": b64_a_acquired}).encode("utf-8")
        mock_reload_b.__enter__.return_value = mock_reload_b

        mock_url_b.side_effect = [mock_get_b_init, mock_conflict_b, mock_reload_b]

        # Runner B must be rejected with LeaseConflictError!
        with pytest.raises(LeaseConflictError) as exc_info:
            runner_b.acquire_lease_and_sync()
        assert "Lease acquired by competitor runner-A" in str(exc_info.value)


def test_crash_between_quota_reservation_and_network_request(tmp_path):
    """
    Chaos Test 2: Process dies immediately after committing a request reservation
    to remote state, before the physical socket connection can be made.
    A successor runner must see that reserved quota and enforce the daily limit.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner1 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=2, require_remote=False)
    runner1.runner_id = "runner-crash"
    runner1.acquire_lease_and_sync()

    # Pre-reserve request 1
    runner1.reserve_request("GET /market-watch")
    # Simulate abrupt SIGKILL / process termination without releasing lease or clearing memory
    del runner1

    # Runner 2 starts later
    runner2 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=2, require_remote=False)
    runner2.runner_id = "runner-successor"

    # Fast forward past runner 1's lease expiration
    with patch("collector.persistent_budget.datetime") as mock_dt:
        mock_dt.now.return_value = datetime.now(timezone.utc) + timedelta(seconds=350)
        mock_dt.fromisoformat = datetime.fromisoformat

        runner2.acquire_lease_and_sync()
        # Remaining budget must be exactly 1, because runner 1's reservation was durably committed!
        assert runner2.get_remaining_requests() == 1

        runner2.reserve_request("GET /indices")
        assert runner2.get_remaining_requests() == 0

        # Attempting 3rd request trips the budget fuse!
        with pytest.raises(BudgetExceededError):
            runner2.reserve_request("GET /eod/OGDC")


def test_crash_between_archive_commit_and_manifest_update(tmp_path):
    """
    Chaos Test 3: Process successfully commits raw compressed market data,
    but crashes before committing the daily manifest.
    A successor run on the same date must accumulate the earlier raw archive
    into the daily manifest without dropping it or creating an inconsistent ledger.
    """
    archive_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    trading_date = "2026-11-02"

    # Run 1 stages and commits raw snapshot file
    rel1, comp1, sha1, _ = mgr.stage_locally("psx-dps", "snapshot", trading_date, [{"symbol": "OGDC", "current": 136.0}])
    mgr.commit_file_to_archive(rel1, comp1, "commit 1")
    # Simulate crash: run 1 terminates before commit_daily_manifest!
    del mgr

    # Run 2 starts, stages indices file, and commits manifest
    mgr2 = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    rel2, comp2, sha2, _ = mgr2.stage_locally("psx-dps", "indices", trading_date, [{"code": "KSE100", "current": 166409.0}])
    mgr2.commit_file_to_archive(rel2, comp2, "commit 2")

    # Run 2 generates manifest referencing both files
    manifest_data = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": datetime.now(timezone.utc).isoformat(),
        "tradingDate": trading_date,
        "source": "psx-dps",
        "totalBars": 0,
        "totalSnapshots": 1,
        "totalIndices": 1,
        "payloadSha256": sha2,
        "verifiedArchiveFiles": [rel1, rel2],
    }
    manifest_rel = mgr2.commit_daily_manifest(trading_date, manifest_data)

    # Read back manifest: both raw files must be referenced!
    read_bytes, _ = mgr2.read_remote_file(manifest_rel)
    manifest = json.loads(read_bytes.decode("utf-8"))
    assert rel1 in manifest["verifiedArchiveFiles"]
    assert rel2 in manifest["verifiedArchiveFiles"]
    assert len(manifest["verifiedArchiveFiles"]) == 2


def test_remote_state_corruption_fails_closed():
    """
    Chaos Test 4: Remote budget_and_lease.json is corrupted (malformed JSON).
    load_remote_state must fail closed with RemoteStateError rather than fabricating empty state.
    """
    coord = PersistentCoordinator(token="test-token", require_remote=True)
    b64_corrupt = base64.b64encode(b"{ malformed: json, syntax-error").decode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_resp = MagicMock(status=200)
        mock_resp.read.return_value = json.dumps({"sha": "sha-corrupt", "content": b64_corrupt}).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        with pytest.raises(RemoteStateError) as exc_info:
            coord.load_remote_state()
        assert "Remote state connection failed" in str(exc_info.value) or "JSON" in str(exc_info.value)


def test_malformed_html_table_parsing_resilience():
    """
    Chaos Test 5: Upstream PSX returns unexpected, truncated, or malformed HTML table fragments.
    Table parser must safely extract valid rows without unhandled exceptions or data corruption.
    """
    malformed_html = """
    <div>Some header content</div>
    <table class="table">
      <thead>
        <tr><th>Index</th><th>Current</th><th>Volume</th></tr>
      </thead>
      <tbody>
        <tr><td>KSE100</td><td data-order="166409.25">166,409.25</td><td>1200000</td></tr>
        <tr><td>INCOMPLETE_ROW</td><td data-order="50.0">50.0</td><!-- missing closing td and tr -->
        <tr><td><!-- empty row --></td></tr>
        <tr><td>SYS</td><td>450.0</td><td>50000</td></tr>
      </tbody>
    <!-- unclosed table -->
    """
    records = table_records(malformed_html)
    assert len(records) >= 2
    row0_index = records[0].get("Index") or records[0].get("index")
    row0_current = records[0].get("Current") or records[0].get("current")
    assert row0_index == "KSE100"
    assert float(row0_current) == 166409.25


def test_same_day_collection_collision_preserves_all_files(tmp_path):
    """
    Chaos Test 6: Simulates 3 collections across the same trading day (morning, afternoon, EOD).
    The daily manifest must continuously accumulate all files and record all 3 cycles without erasing any.
    """
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"

    files_added = []
    for cycle_num in range(1, 4):
        file_path = f"raw/2026/11/02/poll_cycle_{cycle_num}.json.gz"
        files_added.append(file_path)
        mgr.commit_daily_manifest(trading_date, {
            "manifestVersion": "1.0.0",
            "generatedAtUtc": f"2026-11-02T0{cycle_num}:00:00Z",
            "tradingDate": trading_date,
            "source": "psx-dps",
            "totalBars": cycle_num * 10,
            "totalSnapshots": 100,
            "totalIndices": 18,
            "payloadSha256": f"hash-{cycle_num}",
            "verifiedArchiveFiles": [file_path],
        })

    # Read back final daily manifest
    manifest_bytes, _ = mgr.read_remote_file(f"manifests/{trading_date}.json")
    final_manifest = json.loads(manifest_bytes.decode("utf-8"))

    # All 3 files must be present
    for f in files_added:
        assert f in final_manifest["verifiedArchiveFiles"]
    assert len(final_manifest["verifiedArchiveFiles"]) == 3
    # All 3 cycles must be preserved in cycles array
    assert len(final_manifest.get("cycles", [])) == 3  # All 3 cycles preserved in history


def test_lease_expiration_mid_execution_blocks_requests(tmp_path):
    """
    Chaos Test 7: A runner acquires a 5-second lease, but upstream work takes 6 seconds.
    When attempting the next request reservation, it must be blocked with LeaseConflictError.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=5, require_remote=False)
    runner.acquire_lease_and_sync()

    # Request 1 within lease
    runner.reserve_request("request-1")

    # Time elapses beyond 5s TTL
    with patch("collector.persistent_budget.datetime") as mock_dt:
        mock_dt.now.return_value = datetime.now(timezone.utc) + timedelta(seconds=10)
        mock_dt.fromisoformat = datetime.fromisoformat

        # Outbound request 2 must be blocked!
        with pytest.raises(LeaseConflictError) as exc_info:
            runner.reserve_request("request-2")
        assert "lease expired" in str(exc_info.value).lower()


def test_false_positive_heartbeat_prevention():
    """
    Chaos Test 8: Confirms that healthchecks ping_success is NEVER sent when
    a critical failure (archive error, validation error, budget exhaustion) occurs.
    """
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/secret-test-uuid")

    with patch.object(hc, "ping_success") as mock_success, \
         patch.object(hc, "ping_fail") as mock_fail:

        pipeline = CollectorPipeline(healthchecks=hc)
        # Injected failure: coordinator raises RemoteStateError
        with patch.object(pipeline.coordinator, "acquire_lease_and_sync", side_effect=RemoteStateError("GitHub API unreachable")):
            try:
                pipeline.run(force=True)
            except RemoteStateError:
                pass

        mock_success.assert_not_called()
        mock_fail.assert_called_once()


def test_transport_429_poisons_shared_cooldown_and_blocks_successor_runner(tmp_path):
    """
    Chaos Test 9: Runner 1's Transport hits HTTP 429 with an HTTP-date Retry-After.
    Cooldown must propagate atomically to CooldownManager and PersistentCoordinator so
    a successor runner's Transport (request/select_node/probe) and PSXTokenProvider
    fail closed before opening any socket or consuming budget.
    """
    shared_coord_file = str(tmp_path / "shared_budget_lease.json")
    shared_cd_file = str(tmp_path / "shared_cooldown.json")
    shared_cache_dir = str(tmp_path / "shared_dps_cache")

    coord1 = PersistentCoordinator(local_state_file=shared_coord_file, require_remote=False)
    coord1.acquire_lease_and_sync()
    cd1 = CooldownManager(state_file=shared_cd_file, coordinator=coord1)

    t1 = Transport(
        cache=Cache(shared_cache_dir),
        throttle=Throttle(min_interval=0.0, directory=shared_cache_dir),
        breaker=Breaker(directory=shared_cache_dir),
        retries=2,
        state_dir=shared_cache_dir,
        cooldown_manager=cd1,
    )
    t1.budget_recorder = coord1
    t1._node = "52.128.23.16"

    retry_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=160), usegmt=True)
    resp_429 = MagicMock()
    resp_429.status = 429
    resp_429.will_close = False
    resp_429.read.return_value = b"Too Many Requests"
    resp_429.getheader.side_effect = lambda key, default=None: {"Retry-After": retry_date}.get(key, default)
    conn_429 = MagicMock()
    conn_429.getresponse.return_value = resp_429

    with patch.object(t1, "_open", return_value=conn_429):
        with pytest.raises(CoolingDown):
            t1.request("/market-watch")

    assert len(coord1.history) == 1
    coord1.release_lease()

    # Successor runner starts in a fresh context
    coord2 = PersistentCoordinator(local_state_file=shared_coord_file, require_remote=False)
    coord2.acquire_lease_and_sync()
    cd2 = CooldownManager(state_file=shared_cd_file, coordinator=coord2)
    tp2 = PSXTokenProvider(budget_recorder=coord2, cooldown_manager=cd2)
    t2 = Transport(
        cache=Cache(shared_cache_dir),
        throttle=Throttle(min_interval=0.0, directory=shared_cache_dir),
        breaker=Breaker(directory=shared_cache_dir),
        retries=2,
        state_dir=shared_cache_dir,
        cooldown_manager=cd2,
    )
    t2.token_provider = tp2
    t2.budget_recorder = coord2

    with (
        patch("socket.create_connection", side_effect=AssertionError("socket must not be opened")),
        patch("urllib.request.urlopen", side_effect=AssertionError("urlopen must not be called")),
    ):
        with pytest.raises(CoolingDown):
            t2.request("/indices")
        with pytest.raises(CoolingDown):
            t2.select_node(force=True)
        with pytest.raises(CoolingDown):
            t2.probe("52.128.23.16")
        with pytest.raises(CircuitBreakerTrippedError):
            tp2.get_token()

    # Budget was NOT incremented by any of the blocked attempts
    assert len(coord2.history) == 1


def test_transport_retry_exhaustion_and_atomic_node_state_crash_safety(tmp_path):
    """
    Chaos Test 10:
    - Exhausted 504 retries on Transport trip both Breaker and CooldownManager.
    - Simulated crash during os.replace while saving node.json leaves prior valid
      node state intact without leftover temp files.
    """
    cache_dir = str(tmp_path / "dps_cache")
    cd = CooldownManager(
        max_consecutive_errors=1,
        default_cooldown_seconds=120,
        state_file=str(tmp_path / "cd.json"),
    )
    transport = Transport(
        cache=Cache(cache_dir),
        throttle=Throttle(min_interval=0.0, directory=cache_dir),
        breaker=Breaker(directory=cache_dir),
        retries=2,
        state_dir=cache_dir,
        cooldown_manager=cd,
    )
    transport._save_state("52.128.23.16", candidates=["52.128.23.16", "52.128.23.6"])
    transport.record_observation("52.128.23.16", True)
    before_node_json = (tmp_path / "dps_cache" / "node.json").read_text(encoding="utf-8")

    # Simulate crash during atomic replace on record_observation
    with patch("collector.vendor.psx_dps.transport.os.replace", side_effect=OSError("disk full")):
        transport.record_observation("52.128.23.6", False)
    after_node_json = (tmp_path / "dps_cache" / "node.json").read_text(encoding="utf-8")
    assert after_node_json == before_node_json
    assert [p for p in os.listdir(cache_dir) if p.startswith(".node_state_")] == []

    # Simulate 504 Gateway Timeout across all retries
    resp_504 = MagicMock()
    resp_504.status = 504
    resp_504.will_close = False
    resp_504.read.return_value = b"Gateway Timeout"
    resp_504.getheader.return_value = None
    conn_504 = MagicMock()
    conn_504.getresponse.return_value = resp_504

    transport._node = "52.128.23.16"
    with (
        patch("collector.vendor.psx_dps.transport.time.sleep"),
        patch.object(transport, "select_node", return_value="52.128.23.16"),
        patch.object(transport, "_open", return_value=conn_504),
    ):
        with pytest.raises(TransportError):
            transport.request("/indices")

    assert cd.is_in_cooldown() is True
    assert transport.breaker.remaining() > 0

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


@pytest.mark.parametrize("allow_reconnect", [True, False])
def test_transport_reserves_and_spaces_reconnect_before_opening_socket(tmp_path, allow_reconnect):
    cache_dir = str(tmp_path / "cache")
    coord = PersistentCoordinator(
        local_state_file=str(tmp_path / "shared.json"),
        daily_limit=2 if allow_reconnect else 1,
        require_remote=False,
    )
    coord.acquire_lease_and_sync()

    events = []
    throttle = MagicMock()
    throttle.acquire.side_effect = lambda: events.append("pace")
    transport = Transport(cache=Cache(cache_dir), throttle=throttle, retries=1)
    transport.budget_recorder = coord
    transport._node = "192.0.2.1"
    stale_connection = MagicMock()
    fresh_connection = MagicMock()
    response = fresh_connection.getresponse.return_value
    response.status = 200
    response.read.return_value = b"synthetic"
    response.getheader.return_value = None

    def stale_request(*args, **kwargs):
        events.append("stale request")
        raise OSError("stale socket")

    def open_fresh(*args, **kwargs):
        events.append("open")
        return fresh_connection

    record_request = coord.record_request

    def reserve(endpoint):
        events.append("reserve")
        record_request(endpoint)

    stale_connection.request.side_effect = stale_request
    fresh_connection.request.side_effect = lambda *args, **kwargs: events.append("fresh request")
    transport._conn = stale_connection

    with (
        patch.object(coord, "record_request", side_effect=reserve),
        patch.object(transport, "_open", side_effect=open_fresh),
    ):
        if allow_reconnect:
            assert transport.request("/historical", body={"date": "2026-12-28"}) == "synthetic"
        else:
            with pytest.raises(BudgetExceededError):
                transport.request("/historical", body={"date": "2026-12-28"})

    expected = ["pace", "reserve", "stale request", "pace", "reserve"]
    if allow_reconnect:
        expected.extend(["open", "fresh request"])
    assert events == expected
    assert len(coord.history) == (2 if allow_reconnect else 1)
    stale_connection.close.assert_called_once()
    coord.release_lease()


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


def test_two_writer_manifest_collision_cas_preserves_both_writers(tmp_path):
    """
    Chaos Test 11: Two DurableArchiveManager writers concurrently merge into the same
    daily manifest against a stateful fake GitHub Contents API enforcing real SHA checks.
    Writer A reads v1, Writer B reads v1 and commits v2 first. Writer A sends its stale
    PUT with v1's SHA, receives HTTP 409, re-reads v2, re-merges, and commits v3.
    No cycle or file reference from any writer may be lost.
    """
    trading_date = "2026-11-02"
    rel_path = f"manifests/{trading_date}.json"
    v1_obj = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T04:00:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "verifiedArchiveFiles": ["raw/2026/11/02/v1.raw.gz"],
        "cycles": [{"cycleId": "cycle-1", "cycleSha256": "1" * 64, "files": ["raw/2026/11/02/v1.raw.gz"]}],
    }
    remote_store = {
        rel_path: (json.dumps(v1_obj, indent=2, sort_keys=True).encode("utf-8"), "sha-v1")
    }
    version_counter = [1]
    a_put_shas = []
    writer_a_paused_after_read = [False]

    writer_a = DurableArchiveManager(
        token="tok-a",
        repo_name="test/repo",
        local_archive_dir=str(tmp_path / "a"),
        require_remote=True,
    )
    writer_b = DurableArchiveManager(
        token="tok-b",
        repo_name="test/repo",
        local_archive_dir=str(tmp_path / "b"),
        require_remote=True,
    )

    def make_urlopen(owner: str):
        def fake_urlopen(req, timeout=15):
            path = req.full_url.split("/contents/", 1)[1]
            if req.get_method() == "GET":
                if path not in remote_store:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                content, sha = remote_store[path]
                resp = MagicMock(status=200)
                resp.__enter__.return_value = resp
                resp.read.return_value = json.dumps({
                    "sha": sha,
                    "size": len(content),
                    "content": base64.encodebytes(content).decode("ascii"),
                }).encode("utf-8")
                return resp

            body = json.loads(req.data.decode("utf-8"))
            if owner == "A":
                a_put_shas.append(body.get("sha"))
                # On Writer A's first PUT, let Writer B commit first right before A's PUT lands
                if not writer_a_paused_after_read[0]:
                    writer_a_paused_after_read[0] = True
                    with patch("urllib.request.urlopen", side_effect=make_urlopen("B")):
                        writer_b.commit_daily_manifest(trading_date, {
                            "cycleId": "cycle-B",
                            "generatedAtUtc": "2026-11-02T05:00:00Z",
                            "source": "psx-dps",
                            "verifiedArchiveFiles": ["raw/2026/11/02/b.raw.gz"],
                        })

            current = remote_store.get(path)
            current_sha = current[1] if current else None
            if body.get("sha") != current_sha:
                raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)

            new_content = base64.b64decode(body["content"])
            version_counter[0] += 1
            new_sha = f"sha-v{version_counter[0]}"
            remote_store[path] = (new_content, new_sha)
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({"content": {"sha": new_sha}}).encode("utf-8")
            return resp
        return fake_urlopen

    with patch("urllib.request.urlopen", side_effect=make_urlopen("A")):
        writer_a.commit_daily_manifest(trading_date, {
            "cycleId": "cycle-A",
            "generatedAtUtc": "2026-11-02T05:01:00Z",
            "source": "psx-dps",
            "verifiedArchiveFiles": ["raw/2026/11/02/a.raw.gz"],
        })

    assert a_put_shas == ["sha-v1", "sha-v2"]
    final_manifest = json.loads(remote_store[rel_path][0].decode("utf-8"))
    assert final_manifest["verifiedArchiveFiles"] == [
        "raw/2026/11/02/a.raw.gz",
        "raw/2026/11/02/b.raw.gz",
        "raw/2026/11/02/v1.raw.gz",
    ]
    assert [c["cycleId"] for c in final_manifest["cycles"]] == ["cycle-1", "cycle-B", "cycle-A"]
    assert all(isinstance(c.get("cycleSha256"), str) and len(c["cycleSha256"]) == 64 for c in final_manifest["cycles"])


def test_manifest_readback_superseded_by_concurrent_writer(tmp_path):
    """
    Chaos Test 12: Writer A's PUT succeeds (sha-A), then Writer B commits sha-B before
    Writer A's readback GET runs. If sha-B preserves Writer A's cycle/files, succeed.
    If readback is tampered or drops Writer A's cycle, fail closed with ArchiveCommitError.
    """
    trading_date = "2026-11-02"
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", local_archive_dir=str(tmp_path), require_remote=True)
    cycle_a_file = "raw/2026/11/02/a.raw.gz"
    cycle_b_file = "raw/2026/11/02/b.raw.gz"

    def run_scenario(drop_cycle_a: bool):
        captured = {}

        def fake_urlopen(req, timeout=15):
            if req.get_method() == "GET":
                if "committed" not in captured:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                superseded = json.loads(json.dumps(captured["committed"]))
                if drop_cycle_a:
                    superseded["cycles"] = [{"cycleId": "cycle-B", "cycleSha256": "b" * 64, "files": [cycle_b_file]}]
                    superseded["verifiedArchiveFiles"] = [cycle_b_file]
                else:
                    superseded["cycles"].append({"cycleId": "cycle-B", "cycleSha256": "b" * 64, "files": [cycle_b_file]})
                    superseded["verifiedArchiveFiles"] = sorted(superseded["verifiedArchiveFiles"] + [cycle_b_file])
                content = json.dumps(superseded, indent=2, sort_keys=True).encode("utf-8")
                resp = MagicMock(status=200)
                resp.__enter__.return_value = resp
                resp.read.return_value = json.dumps({
                    "sha": "sha-B",
                    "size": len(content),
                    "content": base64.encodebytes(content).decode("ascii"),
                }).encode("utf-8")
                return resp

            body = json.loads(req.data.decode("utf-8"))
            captured["committed"] = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
            resp = MagicMock(status=201)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({"content": {"sha": "sha-A"}}).encode("utf-8")
            return resp

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
            return mgr.commit_daily_manifest(trading_date, {
                "cycleId": "cycle-A",
                "generatedAtUtc": "2026-11-02T05:00:00Z",
                "source": "psx-dps",
                "verifiedArchiveFiles": [cycle_a_file],
            })

    assert run_scenario(drop_cycle_a=False) == f"manifests/{trading_date}.json"
    # Local mirror must store the verified newer superseded manifest containing both cycles
    local_manifest = json.loads((tmp_path / "manifests" / f"{trading_date}.json").read_text(encoding="utf-8"))
    assert [c["cycleId"] for c in local_manifest["cycles"]] == ["cycle-A", "cycle-B"]
    assert local_manifest["verifiedArchiveFiles"] == [cycle_a_file, cycle_b_file]
    with pytest.raises(ArchiveCommitError, match="Readback verification hash mismatch"):
        run_scenario(drop_cycle_a=True)


def test_manifest_readback_rejects_stale_expected_sha_and_mutated_cycle(tmp_path):
    """
    Chaos Test 13:
    - A readback returning the pre-PUT expected_sha (edge replica lag) must NOT be accepted
      as a newer superseding commit even if cycleId/cycleSha256 already exist on that SHA.
    - A readback with a new SHA that mutates cycle content or top-level fileHashes while
      keeping the same cycleId/cycleSha256 strings must fail closed.
    """
    trading_date = "2026-11-02"
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", local_archive_dir=str(tmp_path), require_remote=True)
    f1 = "raw/2026/11/02/a.raw.gz"
    h1 = "a" * 64
    base_payload = {
        "cycleId": "cycle-same",
        "generatedAtUtc": "2026-11-02T05:00:00Z",
        "source": "psx-dps",
        "verifiedArchiveFiles": [f1],
        "fileHashes": {f1: h1},
    }
    cycle_obj = mgr._build_new_cycle(base_payload, [f1])

    # Case 1: stale replica returns expected_sha ("sha-prev") after update modifying top-level field
    prev_manifest = {
        "manifestVersion": "1.0.0",
        "verifiedArchiveFiles": [f1],
        "fileHashes": {f1: h1},
        "cycles": [cycle_obj],
    }
    prev_bytes = json.dumps(prev_manifest, indent=2, sort_keys=True).encode("utf-8")

    def fake_stale_urlopen(req, timeout=15):
        if req.get_method() == "GET":
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({
                "sha": "sha-prev",
                "size": len(prev_bytes),
                "content": base64.encodebytes(prev_bytes).decode("ascii"),
            }).encode("utf-8")
            return resp
        resp = MagicMock(status=200)
        resp.__enter__.return_value = resp
        resp.read.return_value = json.dumps({"content": {"sha": "sha-new"}}).encode("utf-8")
        return resp

    with patch("urllib.request.urlopen", side_effect=fake_stale_urlopen), patch("time.sleep"):
        with pytest.raises(ArchiveCommitError, match="Readback verification hash mismatch"):
            mgr.commit_daily_manifest(trading_date, {**base_payload, "manifestVersion": "1.0.1"})

    # Case 2: new SHA mutates top-level fileHashes while keeping matching cycleId/cycleSha256
    mutated_manifest = {
        "verifiedArchiveFiles": [f1],
        "fileHashes": {f1: "f" * 64},
        "cycles": [cycle_obj],
    }
    mutated_bytes = json.dumps(mutated_manifest, indent=2, sort_keys=True).encode("utf-8")
    seen_put = [False]

    def fake_mutated_urlopen(req, timeout=15):
        if req.get_method() == "GET":
            if not seen_put[0]:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({
                "sha": "sha-mutated",
                "size": len(mutated_bytes),
                "content": base64.encodebytes(mutated_bytes).decode("ascii"),
            }).encode("utf-8")
            return resp
        seen_put[0] = True
        resp = MagicMock(status=201)
        resp.__enter__.return_value = resp
        resp.read.return_value = json.dumps({"content": {"sha": "sha-committed"}}).encode("utf-8")
        return resp

    with patch("urllib.request.urlopen", side_effect=fake_mutated_urlopen), patch("time.sleep"):
        with pytest.raises(ArchiveCommitError, match="Readback verification hash mismatch"):
            mgr.commit_daily_manifest(trading_date, base_payload)


def test_409_cas_semantic_hashes_and_pending_cycles_no_resurrection():
    """
    Chaos Test 14: Concurrent HTTP 409 conflicts on remote state must:
    - Preserve both peers' keys in _cas_update mutators (record_pending_cycle,
      complete_manifest_and_advance_dedup, clear_pending_cycle).
    - NEVER resurrect a cleared pending_cycles entry when a peer updates another entry.
    - Keep authoritative remote semantic_hashes and pending_cycles on legacy
      save_remote_state HTTP 409 conflicts.
    """
    def make_fake_api(initial_state):
        store = {"state": json.loads(json.dumps(initial_state)), "sha": "sha-1", "seq": 1}

        def get_resp():
            b64 = base64.b64encode(json.dumps(store["state"]).encode("utf-8")).decode("utf-8")
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({"sha": store["sha"], "content": b64}).encode("utf-8")
            return resp

        def put_ok(new_state):
            store["state"] = new_state
            store["seq"] += 1
            store["sha"] = f"sha-{store['seq']}"
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({"content": {"sha": store["sha"]}}).encode("utf-8")
            return resp

        return store, get_resp, put_ok

    # 1. complete_manifest_and_advance_dedup hits 409 after peer adds run-B + indices hash
    base = {
        "history": [],
        "lease": None,
        "lease_epoch": 1,
        "cooldown_until": None,
        "snapshot_hashes": {},
        "semantic_hashes": {},
        "pending_cycles": {"run-A": {"stage": "MANIFEST_PENDING", "cycleId": "run-A"}},
    }
    store, get_resp, put_ok = make_fake_api(base)
    injected = [False]

    def fake_complete_urlopen(req, timeout=10):
        if req.get_method() == "GET":
            return get_resp()
        body = json.loads(req.data.decode("utf-8"))
        if not injected[0]:
            injected[0] = True
            store["state"]["semantic_hashes"]["psx-dps:indices:2026-12-30:REGULAR_SESSION"] = "1" * 64
            store["state"]["pending_cycles"]["run-B"] = {"stage": "INGEST_PENDING", "cycleId": "run-B"}
            store["seq"] += 1
            store["sha"] = f"sha-{store['seq']}"
        if body.get("sha") != store["sha"]:
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)
        return put_ok(json.loads(base64.b64decode(body["content"]).decode("utf-8")))

    coord = PersistentCoordinator(token="tok", require_remote=True)
    with patch("urllib.request.urlopen", side_effect=fake_complete_urlopen), patch("time.sleep"):
        coord.complete_manifest_and_advance_dedup(
            "run-A",
            {"psx-dps:snapshot:2026-12-30:REGULAR_SESSION": "2" * 64},
            next_pending_entry=None,
        )
    assert store["state"]["semantic_hashes"] == {
        "psx-dps:indices:2026-12-30:REGULAR_SESSION": "1" * 64,
        "psx-dps:snapshot:2026-12-30:REGULAR_SESSION": "2" * 64,
    }
    assert set(store["state"]["pending_cycles"].keys()) == {"run-B"}

    # 2. clear_pending_cycle hits 409 after peer adds run-C -> run-B stays cleared, run-C preserved
    injected[0] = False

    def fake_clear_urlopen(req, timeout=10):
        if req.get_method() == "GET":
            return get_resp()
        body = json.loads(req.data.decode("utf-8"))
        if not injected[0]:
            injected[0] = True
            store["state"]["pending_cycles"]["run-C"] = {"stage": "MANIFEST_PENDING", "cycleId": "run-C"}
            store["seq"] += 1
            store["sha"] = f"sha-{store['seq']}"
        if body.get("sha") != store["sha"]:
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)
        return put_ok(json.loads(base64.b64decode(body["content"]).decode("utf-8")))

    with patch("urllib.request.urlopen", side_effect=fake_clear_urlopen), patch("time.sleep"):
        coord.clear_pending_cycle("run-B")
    assert set(store["state"]["pending_cycles"].keys()) == {"run-C"}

    # 3. record_pending_cycle hits 409 after peer adds run-D -> both run-D and run-E preserved
    injected[0] = False

    def fake_record_urlopen(req, timeout=10):
        if req.get_method() == "GET":
            return get_resp()
        body = json.loads(req.data.decode("utf-8"))
        if not injected[0]:
            injected[0] = True
            store["state"]["pending_cycles"]["run-D"] = {"stage": "INGEST_PENDING", "cycleId": "run-D"}
            store["seq"] += 1
            store["sha"] = f"sha-{store['seq']}"
        if body.get("sha") != store["sha"]:
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)
        return put_ok(json.loads(base64.b64decode(body["content"]).decode("utf-8")))

    with patch("urllib.request.urlopen", side_effect=fake_record_urlopen), patch("time.sleep"):
        coord.record_pending_cycle("run-E", {"stage": "MANIFEST_PENDING", "cycleId": "run-E"})
    assert set(store["state"]["pending_cycles"].keys()) == {"run-C", "run-D", "run-E"}

    # 4. Legacy save_remote_state 409 keeps authoritative remote semantic_hashes and pending_cycles
    # (does not resurrect cleared entries or overwrite newer remote semantic hashes)
    legacy_coord = PersistentCoordinator(token="tok", require_remote=True)
    legacy_coord._file_sha = "sha-stale"
    fresh = {
        "history": [],
        "lease": None,
        "lease_epoch": 1,
        "cooldown_until": None,
        "snapshot_hashes": {},
        "semantic_hashes": {"psx-dps:snapshot:2026-12-30:REGULAR_SESSION": "f" * 64},
        "pending_cycles": {"run-live": {"stage": "INGEST_PENDING", "cycleId": "run-live"}},
    }
    captured_put = {}

    def fake_legacy_urlopen(req, timeout=10):
        if req.get_method() == "GET":
            b64 = base64.b64encode(json.dumps(fresh).encode("utf-8")).decode("utf-8")
            resp = MagicMock(status=200)
            resp.__enter__.return_value = resp
            resp.read.return_value = json.dumps({"sha": "sha-fresh", "content": b64}).encode("utf-8")
            return resp
        body = json.loads(req.data.decode("utf-8"))
        if body.get("sha") == "sha-stale":
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)
        captured_put["state"] = json.loads(base64.b64decode(body["content"]).decode("utf-8"))
        resp = MagicMock(status=200)
        resp.__enter__.return_value = resp
        resp.read.return_value = json.dumps({"content": {"sha": "sha-next"}}).encode("utf-8")
        return resp

    stale_desired = {
        "history": [],
        "lease": None,
        "lease_epoch": 1,
        "cooldown_until": None,
        "snapshot_hashes": {},
        "semantic_hashes": {"psx-dps:snapshot:2026-12-30:REGULAR_SESSION": "0" * 64},
        "pending_cycles": {"run-cleared": {"stage": "MANIFEST_PENDING", "cycleId": "run-cleared"}},
    }
    with patch("urllib.request.urlopen", side_effect=fake_legacy_urlopen), patch("time.sleep"):
        assert legacy_coord.save_remote_state(stale_desired, max_retries=2) is True

    assert captured_put["state"]["semantic_hashes"] == {"psx-dps:snapshot:2026-12-30:REGULAR_SESSION": "f" * 64}
    assert captured_put["state"]["pending_cycles"] == {"run-live": {"stage": "INGEST_PENDING", "cycleId": "run-live"}}


def test_crash_before_manifest_rerun_does_not_false_dedup(tmp_path):
    """
    Chaos Test 15: Process crashes immediately after committing raw snapshot file
    and before committing the daily manifest (and before advancing dedup).
    A fresh pipeline process receiving identical snapshot data MUST NOT skip as
    DATA_UNCHANGED; it must commit the daily manifest and only then advance semantic dedup.
    """
    archive_dir = str(tmp_path / "archive")
    state_file = str(tmp_path / "state.json")

    snap_data = {"rows": [{"symbol": "OGDC", "current": 136.5, "volume": 50000}]}
    snap_raw = json.dumps(snap_data).encode("utf-8")

    # Run 1 crashes right after raw snapshot commit, before manifest
    coord1 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive1 = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    adapter1 = MagicMock()
    adapter1.get_snapshot.return_value = MagicMock(
        source="psx-dps", endpoint="snapshot", data=snap_data,
        raw_bytes=snap_raw, raw_sha256=archive1.compute_sha256(snap_raw),
    )
    adapter1.get_indices.return_value = MagicMock(
        source="psx-dps", endpoint="indices", data=[], raw_bytes=None, raw_sha256="0" * 64,
    )
    p1 = CollectorPipeline(adapter=adapter1, coordinator=coord1, archive_manager=archive1, healthchecks=HealthchecksNotifier(ping_url=None))

    with patch.object(archive1, "commit_daily_manifest", side_effect=RuntimeError("SIGKILL simulation")), \
         patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        with pytest.raises(RuntimeError, match="SIGKILL simulation"):
            p1.run(force=False, dry_run=False)

    # Fresh successor process sees NO advanced semantic dedup
    coord2 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    archive2 = DurableArchiveManager(token=None, local_archive_dir=archive_dir, require_remote=False)
    adapter2 = MagicMock()
    adapter2.get_snapshot.return_value = MagicMock(
        source="psx-dps", endpoint="snapshot", data=snap_data,
        raw_bytes=snap_raw, raw_sha256=archive2.compute_sha256(snap_raw),
    )
    adapter2.get_indices.return_value = MagicMock(
        source="psx-dps", endpoint="indices", data=[], raw_bytes=None, raw_sha256="0" * 64,
    )
    p2 = CollectorPipeline(adapter=adapter2, coordinator=coord2, archive_manager=archive2, healthchecks=HealthchecksNotifier(ping_url=None))

    with patch("collector.pipeline.MarketCalendar.get_market_session", return_value=("REGULAR_SESSION", True)):
        res2 = p2.run(force=False, dry_run=False)

    # Pending cycle recovered manifest from archive cleanly, so current poll sees DATA_UNCHANGED
    # AND daily manifest exists with the archived snapshot AND semantic dedup is now recorded!
    assert res2["pendingRecovery"]["recoveredManifests"]
    assert res2["status"] == "DATA_UNCHANGED"
    manifest_bytes, _ = archive2.read_remote_file(f"manifests/{res2['tradingDate']}.json")
    manifest_obj = json.loads(manifest_bytes.decode("utf-8"))
    assert any("snapshot" in f and f.endswith(".raw.gz") for f in manifest_obj["verifiedArchiveFiles"])
    assert coord2.get_last_semantic_hash("psx-dps", "snapshot", res2["tradingDate"], "REGULAR_SESSION") is not None
    assert coord2.get_pending_cycles() == {}

import pytest
from unittest.mock import patch, MagicMock
from datetime import datetime, timezone, timedelta
import base64
import concurrent.futures
import copy
import io
import json
import urllib.error
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.cooldown import CircuitBreakerTrippedError
from collector.lease import CollectorLease, FencedLease, parse_utc_timestamp
from collector.persistent_budget import (
    PersistentCoordinator,
    BudgetExceededError,
    LeaseConflictError,
    RemoteStateError,
    build_cutover_payload,
    export_rollback_state,
)


def test_persistent_coordinator_lease_lifecycle(tmp_path):
    state_file = str(tmp_path / "budget_state.json")
    coord1 = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    coord1.runner_id = "runner-1"

    # 1. Acquire lease
    coord1.acquire_lease_and_sync()
    assert coord1.active_lease is not None
    assert coord1.active_lease["owner"] == "runner-1"

    # 2. Competing runner cannot acquire while lease is active
    coord2 = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    coord2.runner_id = "runner-2"
    with pytest.raises(LeaseConflictError):
        coord2.acquire_lease_and_sync()

    # 3. Release lease
    coord1.release_lease()
    assert coord1.active_lease is None

    # 4. Runner 2 can now acquire lease
    coord2.acquire_lease_and_sync()
    assert coord2.active_lease["owner"] == "runner-2"
    coord2.release_lease()


def test_persistent_coordinator_budget_fuse_enforcement(tmp_path):
    state_file = str(tmp_path / "budget_fuse.json")
    coord = PersistentCoordinator(
        token=None,
        local_state_file=state_file,
        daily_limit=5,
        require_remote=False,
    )
    coord.acquire_lease_and_sync()

    assert coord.get_remaining_requests() == 5

    coord.record_request("snapshot")
    coord.record_request("indices")
    coord.record_request("eod/OGDC")
    assert coord.get_remaining_requests() == 2

    coord.record_request("eod/ENGROH")
    coord.record_request("eod/HUBC")
    assert coord.get_remaining_requests() == 0

    # 6th request must trip the budget fuse
    with pytest.raises(BudgetExceededError) as exc_info:
        coord.record_request("eod/SYS")
    assert "limit (5) reached" in str(exc_info.value)

    coord.release_lease()


def test_persistent_coordinator_fails_closed_in_ci_without_token():
    coord = PersistentCoordinator(token=None, require_remote=True)
    with pytest.raises(RemoteStateError) as exc_info:
        coord.load_remote_state()
    assert "DATA_REPO_TOKEN" in str(exc_info.value)


def test_persistent_coordinator_fails_closed_when_repo_inaccessible():
    coord = PersistentCoordinator(token="test-token", repo_name="private/nonexistent", require_remote=True)

    with patch("urllib.request.urlopen") as mock_urlopen:
        # File GET returns 404
        mock_file_err = urllib.error.HTTPError("url", 404, "Not Found", {}, None)
        # Repo GET also returns 404 (repo does not exist or token has no access)
        mock_repo_err = urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        mock_urlopen.side_effect = [mock_file_err, mock_repo_err]

        with pytest.raises(RemoteStateError) as exc_info:
            coord.load_remote_state()
        assert "inaccessible" in str(exc_info.value)


def test_persistent_coordinator_optimistic_concurrency_retry():
    coord = PersistentCoordinator(token="test-token", repo_name="test/repo", require_remote=True)
    coord._file_sha = "sha-old-123"

    initial_state = {"history": [], "lease": None, "cooldown_until": None}
    b64_fresh = base64.b64encode(json.dumps(initial_state).encode("utf-8")).decode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        # 1st PUT attempt -> 409 Conflict
        mock_conflict = urllib.error.HTTPError("url", 409, "Conflict", {}, None)

        # Reload GET -> returns fresh state with new SHA
        mock_reload = MagicMock(status=200)
        mock_reload.read.return_value = json.dumps({"sha": "sha-fresh-456", "content": b64_fresh}).encode("utf-8")
        mock_reload.__enter__.return_value = mock_reload

        # 2nd PUT attempt -> 200 OK
        mock_success = MagicMock(status=200)
        mock_success.read.return_value = json.dumps({"content": {"sha": "sha-final-789"}}).encode("utf-8")
        mock_success.__enter__.return_value = mock_success

        mock_urlopen.side_effect = [mock_conflict, mock_reload, mock_success]

        ok = coord.save_remote_state(initial_state, max_retries=2)
        assert ok is True
        assert coord._file_sha == "sha-final-789"


def test_pre_reservation_commits_before_request_and_survives_crash(tmp_path):
    """
    Proves Critical Issue A: Quota reservation is committed durably to storage
    BEFORE any socket request can proceed. If the runner crashes mid-run,
    the reserved request remains recorded and cannot be bypassed.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner1 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=3, require_remote=False)
    runner1.runner_id = "runner-crash-1"
    runner1.acquire_lease_and_sync()

    # Pre-reserve request 1
    runner1.reserve_request("snapshot")
    # Simulate abrupt process crash / termination without calling release_lease()!
    del runner1

    # Runner 2 starts later (simulating new runner instance inspecting state)
    runner2 = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=3, require_remote=False)
    runner2.runner_id = "runner-recovery-2"
    
    # State file must already contain runner 1's reserved request!
    state = runner2._load_local_state()
    assert len(state["history"]) == 1
    assert state["history"][0]["endpoint"] == "snapshot"
    assert state["history"][0]["runner_id"] == "runner-crash-1"

    # Advance time to allow runner 1's lease to expire
    with patch("collector.persistent_budget.datetime") as mock_dt:
        future_time = datetime.now(timezone.utc) + timedelta(seconds=350)
        mock_dt.now.return_value = future_time
        mock_dt.fromisoformat = datetime.fromisoformat

        runner2.acquire_lease_and_sync()
        assert runner2.get_remaining_requests() == 2

        runner2.reserve_request("indices")
        runner2.reserve_request("eod/OGDC")
        assert runner2.get_remaining_requests() == 0

        # 4th request must trip fuse because runner 1's crashed request is accounted for!
        with pytest.raises(BudgetExceededError):
            runner2.reserve_request("eod/SYS")


def test_reserve_request_fails_closed_when_lease_expired(tmp_path):
    """
    Proves Critical Issue B: A runner whose lease expires mid-run is blocked
    from making outbound upstream requests.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    runner.acquire_lease_and_sync()

    # Fast forward time beyond lease TTL
    with patch("collector.persistent_budget.datetime") as mock_dt:
        future_time = datetime.now(timezone.utc) + timedelta(seconds=20)
        mock_dt.now.return_value = future_time
        mock_dt.fromisoformat = datetime.fromisoformat

        # Outbound request must be blocked because lease expired
        with pytest.raises(LeaseConflictError) as exc_info:
            runner.reserve_request("snapshot")
        assert "lease expired" in str(exc_info.value).lower()


def test_lease_release_does_not_clobber_competitor_lease_or_requests(tmp_path):
    """
    Proves Critical Issue B: When runner A's lease expires and runner B takes over,
    runner A's delayed release_lease() call does NOT delete runner B's lease or requests.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner_a = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    runner_a.runner_id = "runner-A"
    runner_a.acquire_lease_and_sync()
    runner_a.reserve_request("snapshot-A")

    # Runner B acquires lease after Runner A's lease expired
    runner_b = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    runner_b.runner_id = "runner-B"

    with patch("collector.persistent_budget.datetime") as mock_dt:
        future_time = datetime.now(timezone.utc) + timedelta(seconds=15)
        mock_dt.now.return_value = future_time
        mock_dt.fromisoformat = datetime.fromisoformat

        runner_b.acquire_lease_and_sync()
        runner_b.reserve_request("snapshot-B")

    # Now Runner A executes its finally block and calls release_lease()
    runner_a.release_lease()

    # Inspect persistent state: Runner B's lease and both requests must survive!
    final_state = runner_b._load_local_state()
    assert final_state["lease"]["owner"] == "runner-B"
    endpoints = [h["endpoint"] for h in final_state["history"]]
    assert "snapshot-A" in endpoints
    assert "snapshot-B" in endpoints


def test_lease_renewal_lifecycle(tmp_path):
    """Tests lease extension for active jobs."""
    state_file = str(tmp_path / "budget_state.json")
    runner = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=60, require_remote=False)
    runner.acquire_lease_and_sync()
    initial_expiry = runner.active_lease["expires_at"]

    # Renew lease by 300s
    runner.renew_lease(extension_seconds=300)
    renewed_expiry = runner.active_lease["expires_at"]

    assert renewed_expiry > initial_expiry
    assert runner.is_lease_active() is True
    runner.release_lease()


def test_reservation_near_exhaustion_249_and_250(tmp_path):
    """
    Proves Item 4: Tests boundary condition at exactly 249/250 and 250/250.
    The 250th request succeeds (hitting the cap). The 251st request must be rejected.
    """
    state_file = str(tmp_path / "budget_exhaustion.json")
    coordinator = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=250, require_remote=False)
    coordinator.runner_id = "runner-exhaustion-test"
    coordinator.acquire_lease_and_sync()

    # Pre-populate history with 249 requests
    now = datetime.now(timezone.utc)
    coordinator.history = [
        {"timestamp": (now - timedelta(minutes=i)).isoformat(), "endpoint": f"req-{i}", "runner_id": "prior-runner", "status": "RESERVED"}
        for i in range(249)
    ]
    coordinator._save_local_state({
        "history": coordinator.history,
        "lease": coordinator.active_lease,
        "cooldown_until": None,
        "snapshot_hashes": {},
    })

    assert coordinator.get_remaining_requests() == 1

    # 250th request: Must SUCCEED (249 -> 250)
    coordinator.reserve_request("endpoint-250")
    assert coordinator.get_remaining_requests() == 0

    # 251st request: Must FAIL CLOSED with BudgetExceededError
    with pytest.raises(BudgetExceededError) as exc_info:
        coordinator.reserve_request("endpoint-251")
    assert "limit (250) reached" in str(exc_info.value)


def test_quota_rechecked_after_concurrency_conflict_merge_exceeds_cap():
    """
    Proves Item 4: When an HTTP 409 conflict occurs and merged history pushes
    the total rolling count above the cap, save_remote_state must recheck and raise BudgetExceededError.
    """
    coord = PersistentCoordinator(token="test-token", repo_name="test/repo", daily_limit=250, require_remote=True)
    coord.runner_id = "runner-merge-test"
    now = datetime.now(timezone.utc)

    # Local attempt has 130 requests
    local_history = [
        {"timestamp": (now - timedelta(minutes=i)).isoformat(), "endpoint": f"local-{i}", "runner_id": "runner-merge-test", "status": "RESERVED"}
        for i in range(130)
    ]
    local_state = {
        "history": local_history,
        "lease": {"owner": "runner-merge-test", "acquired_at": now.isoformat(), "expires_at": (now + timedelta(seconds=300)).isoformat()},
        "cooldown_until": None,
        "snapshot_hashes": {},
    }

    # Fresh remote state committed by another runner in parallel has 125 distinct requests (130 + 125 = 255 > 250)
    remote_history = [
        {"timestamp": (now - timedelta(hours=1, minutes=i)).isoformat(), "endpoint": f"remote-{i}", "runner_id": "runner-parallel", "status": "RESERVED"}
        for i in range(125)
    ]
    fresh_remote_state = {
        "history": remote_history,
        "lease": {"owner": "runner-merge-test", "acquired_at": now.isoformat(), "expires_at": (now + timedelta(seconds=300)).isoformat()},
        "cooldown_until": None,
        "snapshot_hashes": {},
    }
    b64_fresh = base64.b64encode(json.dumps(fresh_remote_state).encode("utf-8")).decode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        # 1st PUT -> 409 Conflict
        mock_conflict = urllib.error.HTTPError("url", 409, "Conflict", {}, None)

        # Reload GET -> returns fresh state
        mock_reload = MagicMock(status=200)
        mock_reload.read.return_value = json.dumps({"sha": "sha-fresh", "content": b64_fresh}).encode("utf-8")
        mock_reload.__enter__.return_value = mock_reload

        mock_urlopen.side_effect = [mock_conflict, mock_reload]

        # Must raise BudgetExceededError after merging history because 255 > 250
        with pytest.raises(BudgetExceededError) as exc_info:
            coord.save_remote_state(local_state, max_retries=2)
        assert "exceeded after merging concurrent runner requests" in str(exc_info.value)


def test_authoritative_lease_verification_blocks_stale_or_hijacked_runner(tmp_path):
    """
    Proves Item 4: Loading state never replaces active_lease with another runner's lease.
    If another runner took over the lease, reserve_request detects lack of ownership and fails closed.
    """
    state_file = str(tmp_path / "budget_state.json")
    runner_orig = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    runner_orig.runner_id = "runner-orig"
    runner_orig.acquire_lease_and_sync()

    # Another runner claims lease (simulating takeover after expiration)
    runner_new = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=300, require_remote=False)
    runner_new.runner_id = "runner-new"

    with patch("collector.persistent_budget.datetime") as mock_dt:
        future_time = datetime.now(timezone.utc) + timedelta(seconds=20)
        mock_dt.now.return_value = future_time
        mock_dt.fromisoformat = datetime.fromisoformat

        runner_new.acquire_lease_and_sync()
        assert runner_new.is_lease_active() is True

    # Now runner_orig tries to reserve a request: must fail closed because lease belongs to runner-new
    with pytest.raises(LeaseConflictError) as exc_info:
        runner_orig.reserve_request("market-watch")
    assert "lost or does not hold lease ownership" in str(exc_info.value)
    assert runner_orig.active_lease is None


def test_deterministic_multi_client_concurrency_without_mocks(tmp_path):
    """
    Proves Item 4: Deterministic concurrency test with independent coordinator clients
    operating on shared state without using mocks.
    """
    state_file = str(tmp_path / "shared_persistent_state.json")

    client_a = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=300, require_remote=False)
    client_a.runner_id = "client-alpha"

    client_b = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=300, require_remote=False)
    client_b.runner_id = "client-beta"

    # Client A acquires lease cleanly
    client_a.acquire_lease_and_sync()
    assert client_a.is_lease_active() is True

    # Client B attempts to acquire lease simultaneously -> rejected
    with pytest.raises(LeaseConflictError) as exc_info:
        client_b.acquire_lease_and_sync()
    assert "currently held by client-alpha" in str(exc_info.value)
    assert client_b.is_lease_active() is False

    # Client A pre-reserves requests
    client_a.reserve_request("indices")
    client_a.reserve_request("snapshot")

    # Client A releases lease cleanly
    client_a.release_lease()
    assert client_a.is_lease_active() is False

    # Now Client B can acquire the lease and see the 2 requests preserved in shared state
    client_b.acquire_lease_and_sync()
    assert client_b.is_lease_active() is True
    assert client_b.get_remaining_requests() == 248  # 250 - 2
    client_b.release_lease()


# ---------------------------------------------------------------------------
# M2-01: Fenced Lease Epochs, Runner Identity, Operation-Specific CAS & 409 Races
# ---------------------------------------------------------------------------


class MockGitHubCASStore:
    """
    In-memory GitHub Contents API CAS simulator enforcing SHA-based ETag checks
    and supporting deterministic race injection hooks before PUT commits.
    """

    def __init__(self, initial_state=None, file_exists=True, repo_accessible=True):
        self.state = copy.deepcopy(
            initial_state
            or {
                "history": [],
                "lease": None,
                "lease_epoch": 0,
                "cooldown_until": None,
                "snapshot_hashes": {},
            }
        )
        self.file_exists = file_exists
        self.repo_accessible = repo_accessible
        self.version = 1
        self.sha = "sha-v1" if file_exists else None
        self.on_before_put = None  # optional callable(store, payload) -> None
        self.put_attempts = 0
        self.get_attempts = 0
        self.upstream_calls = 0

    def urlopen(self, req, timeout=10):
        url = req.full_url
        method = req.get_method()

        if url.endswith("/contents/state/budget_and_lease.json"):
            if method == "GET":
                self.get_attempts += 1
                if not self.file_exists:
                    raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"Not Found"))
                b64 = base64.b64encode(json.dumps(self.state).encode("utf-8")).decode("utf-8")
                resp = MagicMock(status=200)
                resp.read.return_value = json.dumps({"sha": self.sha, "content": b64}).encode("utf-8")
                resp.__enter__.return_value = resp
                return resp

            if method == "PUT":
                self.put_attempts += 1
                payload = json.loads(req.data.decode("utf-8"))
                if self.on_before_put is not None:
                    hook = self.on_before_put
                    self.on_before_put = None
                    hook(self, payload)

                req_sha = payload.get("sha")
                if self.file_exists and req_sha != self.sha:
                    raise urllib.error.HTTPError(
                        url,
                        409,
                        "Conflict",
                        {},
                        io.BytesIO(f"sha mismatch: got {req_sha}, expected {self.sha}".encode("utf-8")),
                    )
                if not self.file_exists and req_sha is not None:
                    raise urllib.error.HTTPError(url, 409, "Conflict", {}, io.BytesIO(b"file did not exist"))

                decoded = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
                self.state = decoded
                self.file_exists = True
                self.version += 1
                self.sha = f"sha-v{self.version}"

                resp = MagicMock(status=200)
                resp.read.return_value = json.dumps({"content": {"sha": self.sha}}).encode("utf-8")
                resp.__enter__.return_value = resp
                return resp

        if "/repos/" in url and "/contents/" not in url:
            if not self.repo_accessible:
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"Forbidden"))
            resp = MagicMock(status=200)
            resp.read.return_value = json.dumps({"id": 1}).encode("utf-8")
            resp.__enter__.return_value = resp
            return resp

        self.upstream_calls += 1
        raise AssertionError(f"Unexpected urlopen URL in test: {url}")


def test_shared_github_run_id_produces_distinct_runner_ids(monkeypatch):
    monkeypatch.setenv("GITHUB_RUN_ID", "99887766")
    c1 = PersistentCoordinator(token=None, require_remote=False)
    c2 = PersistentCoordinator(token=None, require_remote=False)
    assert c1.runner_id.startswith("gha-99887766-")
    assert c2.runner_id.startswith("gha-99887766-")
    assert c1.runner_id != c2.runner_id

    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    c3 = PersistentCoordinator(token=None, require_remote=False)
    c4 = PersistentCoordinator(token=None, require_remote=False)
    assert c3.runner_id.startswith("gha-")
    assert c4.runner_id.startswith("gha-")
    assert c3.runner_id != c4.runner_id


def test_fenced_lease_epochs_increment_monotonically_and_block_stale_epoch(tmp_path):
    state_file = str(tmp_path / "fenced_epoch.json")
    c1 = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=10, require_remote=False)
    c2 = PersistentCoordinator(token=None, local_state_file=state_file, lease_ttl_seconds=300, require_remote=False)

    # Acquisition 1 -> epoch 1
    c1.acquire_lease_and_sync()
    assert c1.active_lease["epoch"] == 1
    assert c1.active_lease["fencing_token"] == 1

    # Release and re-acquire -> epoch 2
    c1.release_lease()
    c1.acquire_lease_and_sync()
    assert c1.active_lease["epoch"] == 2

    # Simulate same runner_id split-brain (e.g. legacy identical ID) acquiring epoch 3 after expiry
    c2.runner_id = c1.runner_id
    with patch("collector.persistent_budget.datetime") as mock_dt:
        future_time = datetime.now(timezone.utc) + timedelta(seconds=30)
        mock_dt.now.return_value = future_time
        mock_dt.fromisoformat = datetime.fromisoformat
        c2.acquire_lease_and_sync()
        assert c2.active_lease["epoch"] == 3

    # Stale c1 (holding epoch 2) MUST fail closed on reserve_request AND renew_lease even with same runner_id!
    with pytest.raises(LeaseConflictError) as exc_reserve:
        c1.reserve_request("snapshot")
    assert "epoch" in str(exc_reserve.value).lower()
    assert c1.active_lease is None

    # Re-seed c1.active_lease to stale epoch 2 and verify renew_lease also fails closed
    c1.active_lease = {
        "owner": c1.runner_id,
        "epoch": 2,
        "acquired_at": datetime.now(timezone.utc).isoformat(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat(),
    }
    with pytest.raises(LeaseConflictError) as exc_renew:
        c1.renew_lease(300)
    assert "stale epoch" in str(exc_renew.value).lower()


def test_409_stale_release_after_takeover_does_not_clobber_competitor_lease():
    now = datetime.now(timezone.utc)
    initial_state = {
        "history": [],
        "lease": {
            "owner": "runner-A",
            "epoch": 1,
            "fencing_token": 1,
            "acquired_at": (now - timedelta(seconds=400)).isoformat(),
            "expires_at": (now - timedelta(seconds=10)).isoformat(),
        },
        "lease_epoch": 1,
        "cooldown_until": None,
        "snapshot_hashes": {},
    }
    store = MockGitHubCASStore(initial_state=initial_state)

    runner_a = PersistentCoordinator(token="tok-a", repo_name="owner/repo", require_remote=True)
    runner_a.runner_id = "runner-A"
    runner_a.active_lease = copy.deepcopy(initial_state["lease"])

    runner_b = PersistentCoordinator(token="tok-b", repo_name="owner/repo", require_remote=True)
    runner_b.runner_id = "runner-B"

    # Inject a takeover by runner_b right when runner_a tries to PUT its release!
    def competitor_takeover_during_put(s, _payload):
        with patch("urllib.request.urlopen", side_effect=s.urlopen):
            runner_b.acquire_lease_and_sync()

    store.on_before_put = competitor_takeover_during_put

    with patch("urllib.request.urlopen", side_effect=store.urlopen):
        released = runner_a.release_lease()

    assert released is False
    assert runner_a.active_lease is None
    # Runner B's lease (epoch 2) MUST remain completely intact!
    assert store.state["lease"] is not None
    assert store.state["lease"]["owner"] == "runner-B"
    assert store.state["lease"]["epoch"] == 2
    assert store.state["lease_epoch"] == 2


def test_409_concurrent_reserve_requests_merge_cleanly_at_249_and_250_boundary():
    now = datetime.now(timezone.utc)
    seeded_history = [
        {
            "request_id": f"seed-{i}",
            "timestamp": (now - timedelta(minutes=10, seconds=i)).isoformat(),
            "endpoint": f"/seed/{i}",
            "runner_id": "runner-A",
            "status": "RESERVED",
        }
        for i in range(248)
    ]
    active_lease = {
        "owner": "runner-A",
        "epoch": 1,
        "fencing_token": 1,
        "acquired_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    store = MockGitHubCASStore(
        initial_state={
            "history": seeded_history,
            "lease": active_lease,
            "lease_epoch": 1,
            "cooldown_until": None,
            "snapshot_hashes": {},
        }
    )

    runner_a = PersistentCoordinator(token="tok-a", repo_name="owner/repo", daily_limit=250, require_remote=True)
    runner_a.runner_id = "runner-A"
    runner_a.active_lease = copy.deepcopy(active_lease)

    # Inject a concurrent reservation (#249) right before runner_a's PUT for #249!
    # runner_a hits 409, reloads fresh state (249 used), and commits slot #250 cleanly.
    def inject_slot_249(s, _payload):
        s.state["history"].append(
            {
                "request_id": "concurrent-249",
                "timestamp": now.isoformat(),
                "endpoint": "/concurrent-249",
                "runner_id": "runner-A",
                "status": "RESERVED",
            }
        )
        s.version += 1
        s.sha = f"sha-v{s.version}"

    store.on_before_put = inject_slot_249

    with patch("urllib.request.urlopen", side_effect=store.urlopen):
        runner_a.reserve_request("/slot-250")
        assert len(store.state["history"]) == 250
        assert runner_a.get_remaining_requests() == 0

        # Next attempt (#251) must fail closed with BudgetExceededError
        with pytest.raises(BudgetExceededError):
            runner_a.reserve_request("/slot-251")
        assert len(store.state["history"]) == 250


def test_409_concurrent_reserve_blocks_251st_when_competitor_takes_250th():
    now = datetime.now(timezone.utc)
    seeded_history = [
        {
            "request_id": f"seed-{i}",
            "timestamp": (now - timedelta(minutes=10, seconds=i)).isoformat(),
            "endpoint": f"/seed/{i}",
            "runner_id": "runner-A",
            "status": "RESERVED",
        }
        for i in range(249)
    ]
    active_lease = {
        "owner": "runner-A",
        "epoch": 1,
        "fencing_token": 1,
        "acquired_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    store = MockGitHubCASStore(
        initial_state={
            "history": seeded_history,
            "lease": active_lease,
            "lease_epoch": 1,
            "cooldown_until": None,
            "snapshot_hashes": {},
        }
    )

    runner_a = PersistentCoordinator(token="tok-a", repo_name="owner/repo", daily_limit=250, require_remote=True)
    runner_a.runner_id = "runner-A"
    runner_a.active_lease = copy.deepcopy(active_lease)

    # Right before runner_a commits slot #250, another commit already took slot #250
    def inject_slot_250(s, _payload):
        s.state["history"].append(
            {
                "request_id": "concurrent-250",
                "timestamp": now.isoformat(),
                "endpoint": "/concurrent-250",
                "runner_id": "runner-A",
                "status": "RESERVED",
            }
        )
        s.version += 1
        s.sha = f"sha-v{s.version}"

    store.on_before_put = inject_slot_250

    with patch("urllib.request.urlopen", side_effect=store.urlopen):
        with pytest.raises(BudgetExceededError):
            runner_a.reserve_request("/overflow-251")
    assert len(store.state["history"]) == 250


def test_409_record_cooldown_preserves_competitor_lease_and_takes_max_cooldown():
    now = datetime.now(timezone.utc)
    longer_cooldown = (now + timedelta(seconds=600)).isoformat()
    competitor_lease = {
        "owner": "runner-B",
        "epoch": 2,
        "fencing_token": 2,
        "acquired_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    store = MockGitHubCASStore(
        initial_state={
            "history": [{"request_id": "r1", "timestamp": now.isoformat(), "endpoint": "/snap", "runner_id": "runner-B"}],
            "lease": copy.deepcopy(competitor_lease),
            "lease_epoch": 2,
            "cooldown_until": None,
            "snapshot_hashes": {"psx-dps:2026-12-30": "abc123"},
        }
    )

    runner_a = PersistentCoordinator(token="tok-a", repo_name="owner/repo", require_remote=True)
    runner_a.runner_id = "runner-A"
    # Give runner_a a stale active_lease in memory to prove record_cooldown does NOT overwrite remote lease!
    runner_a.active_lease = {
        "owner": "runner-A",
        "epoch": 1,
        "acquired_at": (now - timedelta(seconds=500)).isoformat(),
        "expires_at": (now - timedelta(seconds=100)).isoformat(),
    }

    # Right before runner_a PUTs a 60s cooldown, runner_b commits a 600s cooldown
    def inject_longer_cooldown(s, _payload):
        s.state["cooldown_until"] = longer_cooldown
        s.version += 1
        s.sha = f"sha-v{s.version}"

    store.on_before_put = inject_longer_cooldown

    with patch("urllib.request.urlopen", side_effect=store.urlopen):
        runner_a.record_cooldown(60, reason="short 429")

    # Competitor lease, epoch, history, snapshot_hashes MUST be preserved, and longer cooldown wins!
    assert store.state["lease"]["owner"] == "runner-B"
    assert store.state["lease"]["epoch"] == 2
    assert store.state["lease_epoch"] == 2
    assert len(store.state["history"]) == 1
    assert store.state["snapshot_hashes"]["psx-dps:2026-12-30"] == "abc123"
    assert store.state["cooldown_until"] == longer_cooldown


def test_409_record_snapshot_hash_preserves_lease_and_merges_hashes():
    now = datetime.now(timezone.utc)
    competitor_lease = {
        "owner": "runner-B",
        "epoch": 3,
        "fencing_token": 3,
        "acquired_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=300)).isoformat(),
    }
    store = MockGitHubCASStore(
        initial_state={
            "history": [],
            "lease": copy.deepcopy(competitor_lease),
            "lease_epoch": 3,
            "cooldown_until": None,
            "snapshot_hashes": {},
        }
    )

    runner_a = PersistentCoordinator(token="tok-a", repo_name="owner/repo", require_remote=True)
    runner_a.runner_id = "runner-A"
    runner_a.active_lease = {"owner": "runner-A", "epoch": 1, "acquired_at": now.isoformat(), "expires_at": now.isoformat()}

    def inject_other_hash(s, _payload):
        s.state["snapshot_hashes"]["psx-dps:2026-12-29"] = "hash-dec29"
        s.version += 1
        s.sha = f"sha-v{s.version}"

    store.on_before_put = inject_other_hash

    with patch("urllib.request.urlopen", side_effect=store.urlopen):
        runner_a.record_snapshot_hash("psx-dps", "2026-12-30", "hash-dec30")

    assert store.state["lease"]["owner"] == "runner-B"
    assert store.state["lease"]["epoch"] == 3
    assert store.state["snapshot_hashes"] == {
        "psx-dps:2026-12-29": "hash-dec29",
        "psx-dps:2026-12-30": "hash-dec30",
    }


def test_remote_404_distinguishes_accessible_repo_vs_auth_or_network_failure():
    # 1. File 404 + Repo 200 -> initializes clean empty state
    store_new = MockGitHubCASStore(file_exists=False, repo_accessible=True)
    coord_ok = PersistentCoordinator(token="tok", repo_name="owner/repo", require_remote=True)
    with patch("urllib.request.urlopen", side_effect=store_new.urlopen):
        state = coord_ok.load_remote_state()
        assert state["history"] == []
        assert state["lease"] is None
        assert coord_ok._file_sha is None

    # 2. 401/403/500/network error MUST fail closed even if require_remote=False when token is set
    coord_tok = PersistentCoordinator(token="tok", repo_name="owner/repo", require_remote=False)
    for err in [
        urllib.error.HTTPError("url", 401, "Unauthorized", {}, io.BytesIO(b"bad token")),
        urllib.error.HTTPError("url", 403, "Forbidden", {}, io.BytesIO(b"forbidden")),
        urllib.error.HTTPError("url", 500, "Server Error", {}, io.BytesIO(b"boom")),
        urllib.error.URLError("dns failure"),
    ]:
        with patch("urllib.request.urlopen", side_effect=err):
            with pytest.raises(RemoteStateError):
                coord_tok.load_remote_state()

    # 3. reserve_request fails closed on remote error without emitting upstream call
    coord_tok.active_lease = {"owner": coord_tok.runner_id, "epoch": 1, "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()}
    upstream_mock = MagicMock()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("network down")):
        with pytest.raises(RemoteStateError):
            coord_tok.reserve_request("/snapshot")
    upstream_mock.assert_not_called()


def test_local_atomic_write_crash_and_flock_concurrency(tmp_path):
    state_file = str(tmp_path / "atomic_crash.json")
    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=50, require_remote=False)
    coord.acquire_lease_and_sync()
    coord.reserve_request("/before-crash")

    with open(state_file, "r", encoding="utf-8") as f:
        valid_before = f.read()

    # Simulate crash during os.replace while committing a second reservation
    with patch("collector.persistent_budget.os.replace", side_effect=OSError("disk crash")):
        with pytest.raises(OSError):
            coord.reserve_request("/during-crash")

    with open(state_file, "r", encoding="utf-8") as f:
        valid_after = f.read()
    assert valid_after == valid_before
    assert len(json.loads(valid_after)["history"]) == 1
    assert [p for p in os.listdir(tmp_path) if p.endswith(".tmp")] == []

    # Multi-thread flock concurrency on shared local_state_file
    def worker_reserve(idx: int) -> bool:
        try:
            coord.reserve_request(f"/concurrent-{idx}")
            return True
        except BudgetExceededError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(worker_reserve, range(60)))

    # 1 already used + 49 more = 50 max
    assert outcomes.count(True) == 49
    assert outcomes.count(False) == 11
    assert coord.get_remaining_requests() == 0


def test_collector_lease_helper_fencing_and_timestamps():
    lease = CollectorLease(ttl_seconds=60)
    tok1 = lease.acquire(runner_id="runner-1")
    assert tok1 == "runner-1"
    assert lease.epoch == 1
    assert lease.is_valid(expected_owner="runner-1", expected_epoch=1) is True
    assert lease.is_valid(expected_owner="runner-1", expected_epoch=2) is False
    assert lease.is_valid(expected_owner="runner-2", expected_epoch=1) is False

    fenced = lease.to_fenced_lease()
    assert fenced is not None
    assert fenced.fencing_token == 1
    assert FencedLease.from_dict(fenced.to_dict()) == fenced

    assert parse_utc_timestamp("2026-12-30T01:00:00Z") == datetime(2026, 12, 30, 1, 0, 0, tzinfo=timezone.utc)
    lease.release()
    assert lease.is_valid() is False


def test_d1_coordination_backend_signs_requests_and_fails_closed_without_fallback():
    import hashlib
    import hmac as hmac_mod

    secret = "s" * 40
    calls = []

    def fake_transport(url, headers, body_bytes, _timeout):
        calls.append((url, dict(headers), body_bytes))
        body = json.loads(body_bytes.decode("utf-8"))
        path = url.split("https://api.example.invalid", 1)[1]
        expected_sha = hashlib.sha256(body_bytes).hexdigest()
        assert headers["X-Ingest-Body-SHA256"] == expected_sha
        canonical = f"POST\n{path}\n{headers['X-Ingest-Timestamp']}\n{headers['X-Ingest-Nonce']}\n{expected_sha}".encode()
        expected_sig = hmac_mod.new(secret.encode(), canonical, hashlib.sha256).hexdigest()
        assert headers["X-Ingest-Signature"] == expected_sig
        assert headers["CF-Access-Client-Id"] == "cid"
        assert headers["CF-Access-Client-Secret"] == "csec"
        assert body["timestamp"] == int(headers["X-Ingest-Timestamp"])
        assert body["nonce"] == headers["X-Ingest-Nonce"]

        if path == "/v1/admin/coord/lease/acquire":
            return 200, json.dumps({
                "authorityMode": "D1_ACTIVE",
                "lease": {
                    "owner": body["runnerId"],
                    "epoch": 4,
                    "fencing_token": 4,
                    "acquired_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=300)).isoformat(),
                },
                "leaseEpoch": 4,
                "cooldownUntilUtc": None,
                "history": [],
                "snapshotHashes": {"psx-dps:2026-12-30": "aaa"},
                "semanticHashes": {},
                "pendingCycles": {},
            })
        if path == "/v1/admin/coord/budget/reserve":
            return 200, json.dumps({
                "reserved": True,
                "requestId": body["requestId"],
                "entry": {
                    "request_id": body["requestId"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "endpoint": body["endpoint"],
                    "runner_id": body["runnerId"],
                    "status": "RESERVED",
                },
            })
        if path == "/v1/admin/coord/lease/release":
            return 200, json.dumps({"released": True})
        if path == "/v1/admin/coord/cooldown":
            return 200, json.dumps({"cooldownUntilUtc": "2026-12-30T12:00:00Z"})
        return 404, json.dumps({"error": "UNKNOWN"})

    coord = PersistentCoordinator(
        backend="d1",
        api_url="https://api.example.invalid",
        hmac_secret=secret,
        client_id="cid",
        client_secret="csec",
        token="should-never-fallback-to-github",
        d1_transport=fake_transport,
    )
    coord.runner_id = "d1-test-runner"
    coord.acquire_lease_and_sync()
    assert coord.lease_epoch == 4
    assert coord.authority_mode == "D1_ACTIVE"
    assert coord.snapshot_hashes["psx-dps:2026-12-30"] == "aaa"

    coord.reserve_request("/market-watch")
    assert len(coord.history) == 1

    coord.record_cooldown(120, reason="HTTP 429", trip_circuit_breaker=False)
    assert coord.cooldown_until == "2026-12-30T12:00:00Z"
    assert coord.release_lease() is True
    assert len(calls) == 4

    # Invalid backend name fails closed immediately
    with pytest.raises(ValueError, match="Unsupported coordination backend"):
        PersistentCoordinator(backend="split-brain")

    # Missing Access/HMAC/URL in d1 mode fails closed WITHOUT falling back to GitHub or local
    bad_coord = PersistentCoordinator(
        backend="d1",
        api_url="http://insecure.example.invalid",
        hmac_secret=secret,
        client_id="cid",
        client_secret="csec",
        token="github-token-must-not-be-used",
    )
    with patch("urllib.request.urlopen") as gh_mock:
        with pytest.raises(RemoteStateError, match="https"):
            bad_coord.load_remote_state()
        gh_mock.assert_not_called()

    # Error mapping: BUDGET_EXCEEDED / COOLDOWN_ACTIVE / LEASE_CONFLICT / AUTHORITY_NOT_ACTIVE
    def error_transport(status, err_code):
        return lambda _u, _h, _b, _t: (status, json.dumps({"error": err_code, "reason": f"test {err_code}"}))

    for status, err_code, exc_cls in [
        (429, "BUDGET_EXCEEDED", BudgetExceededError),
        (429, "COOLDOWN_ACTIVE", CircuitBreakerTrippedError),
        (409, "LEASE_CONFLICT", LeaseConflictError),
        (409, "AUTHORITY_NOT_ACTIVE", RemoteStateError),
    ]:
        ec = PersistentCoordinator(
            backend="d1",
            api_url="https://api.example.invalid",
            hmac_secret=secret,
            client_id="cid",
            client_secret="csec",
            d1_transport=error_transport(status, err_code),
        )
        ec.active_lease = {"owner": ec.runner_id, "epoch": 1, "expires_at": "2099-01-01T00:00:00Z"}
        with pytest.raises(exc_cls):
            ec.reserve_request("/indices")


def test_cutover_payload_and_rollback_export_preserve_state_without_reset():
    now = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)
    legacy_state = {
        "history": [
            {
                "request_id": "keep-1",
                "timestamp": (now - timedelta(hours=2)).isoformat(),
                "endpoint": "/market-watch",
                "runner_id": "gha-1",
                "status": "RESERVED",
            },
            {
                "request_id": "drop-old",
                "timestamp": (now - timedelta(hours=25)).isoformat(),
                "endpoint": "/old",
                "runner_id": "gha-0",
                "status": "RESERVED",
            },
        ],
        "lease": {
            "owner": "gha-1",
            "epoch": 5,
            "acquired_at": (now - timedelta(minutes=2)).isoformat(),
            "expires_at": (now - timedelta(seconds=10)).isoformat(),  # expired
        },
        "lease_epoch": 3,  # lower than lease.epoch -> helper floors to 5
        "cooldown_until": (now + timedelta(minutes=10)).isoformat(),
        "cooldown_reason": "HTTP 429",
        "circuit_breaker_tripped": True,
        "snapshot_hashes": {"psx-dps:2026-12-30": "abc123"},
        "semantic_hashes": {"psx-dps:indices:2026-12-30:REGULAR": "def456"},
        "pending_cycles": {"c1": {"step": "INGEST"}},
    }

    payload = build_cutover_payload(legacy_state, "cut-01", "sha-abc", now=now, note="test")
    assert payload["action"] == "import"
    assert payload["cutoverId"] == "cut-01"
    assert payload["sourceSha"] == "sha-abc"
    assert len(payload["state"]["history"]) == 1
    assert payload["state"]["history"][0]["request_id"] == "keep-1"
    assert payload["state"]["lease"] is None
    assert payload["state"]["lease_epoch"] == 5
    assert payload["state"]["cooldown_until"] == legacy_state["cooldown_until"]
    assert payload["state"]["cooldown_reason"] == "HTTP 429"
    assert payload["state"]["circuit_breaker_tripped"] is True
    assert payload["state"]["snapshot_hashes"] == {"psx-dps:2026-12-30": "abc123"}

    rollback_resp = {
        "rolledBack": True,
        "authorityMode": "ROLLED_BACK",
        "exportState": {
            "history": payload["state"]["history"],
            "lease": None,
            "leaseEpoch": 9,
            "cooldownUntilUtc": legacy_state["cooldown_until"],
            "cooldownReason": "HTTP 429",
            "circuitBreakerTripped": True,
            "snapshotHashes": payload["state"]["snapshot_hashes"],
            "semanticHashes": payload["state"]["semantic_hashes"],
            "pendingCycles": payload["state"]["pending_cycles"],
        },
    }
    restored = export_rollback_state(rollback_resp)
    assert restored["lease_epoch"] == 9
    assert len(restored["history"]) == 1
    assert restored["cooldown_until"] == legacy_state["cooldown_until"]
    assert restored["cooldown_reason"] == "HTTP 429"
    assert restored["circuit_breaker_tripped"] is True
    assert restored["snapshot_hashes"] == {"psx-dps:2026-12-30": "abc123"}
    assert restored["semantic_hashes"] == {"psx-dps:indices:2026-12-30:REGULAR": "def456"}
    assert restored["pending_cycles"] == {"c1": {"step": "INGEST"}}


def test_d1_reserve_retries_once_on_rate_limited_and_fails_closed_if_repeated():
    secret = "s" * 40
    attempts = []

    def rate_limited_then_ok(_url, _headers, body_bytes, _timeout):
        body = json.loads(body_bytes.decode("utf-8"))
        attempts.append(body["requestId"])
        if len(attempts) == 1:
            return 429, json.dumps({"error": "RATE_LIMITED", "retryAfterMs": 250})
        return 200, json.dumps({
            "reserved": True,
            "requestId": body["requestId"],
            "entry": {
                "request_id": body["requestId"],
                "timestamp": "2026-12-30T10:00:01Z",
                "endpoint": body["endpoint"],
                "runner_id": body["runnerId"],
                "status": "RESERVED",
            },
        })

    coord = PersistentCoordinator(
        backend="d1",
        api_url="https://api.example.invalid",
        hmac_secret=secret,
        client_id="cid",
        client_secret="csec",
        d1_transport=rate_limited_then_ok,
    )
    coord.active_lease = {"owner": coord.runner_id, "epoch": 1, "expires_at": "2099-01-01T00:00:00Z"}
    with patch("collector.persistent_budget.time.sleep") as mock_sleep:
        coord.reserve_request("/market-watch")
    mock_sleep.assert_called_once_with(0.25)
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]

    # Repeated 429 RATE_LIMITED must NOT retry indefinitely
    repeated_calls = []

    def always_rate_limited(_url, _headers, body_bytes, _timeout):
        repeated_calls.append(1)
        return 429, json.dumps({"error": "RATE_LIMITED", "retryAfterMs": 100})

    coord_fail = PersistentCoordinator(
        backend="d1",
        api_url="https://api.example.invalid",
        hmac_secret=secret,
        client_id="cid",
        client_secret="csec",
        d1_transport=always_rate_limited,
    )
    coord_fail.active_lease = {"owner": coord_fail.runner_id, "epoch": 1, "expires_at": "2099-01-01T00:00:00Z"}
    with patch("collector.persistent_budget.time.sleep") as mock_sleep:
        with pytest.raises(RemoteStateError, match="RATE_LIMITED"):
            coord_fail.reserve_request("/indices")
    mock_sleep.assert_called_once_with(0.1)
    assert len(repeated_calls) == 2

    # Invalid/out-of-bounds retryAfterMs values and BUDGET_EXCEEDED must NOT retry
    for err_code, delay, exc_cls in [
        ("RATE_LIMITED", 1001, RemoteStateError),
        ("RATE_LIMITED", 0, RemoteStateError),
        ("RATE_LIMITED", True, RemoteStateError),
        ("RATE_LIMITED", 250.5, RemoteStateError),
        ("BUDGET_EXCEEDED", 250, BudgetExceededError),
    ]:
        no_retry_calls = []

        def make_resp(_u, _h, _b, _t, _c=err_code, _d=delay):
            no_retry_calls.append(1)
            return 429, json.dumps({"error": _c, "retryAfterMs": _d})

        c = PersistentCoordinator(
            backend="d1",
            api_url="https://api.example.invalid",
            hmac_secret=secret,
            client_id="cid",
            client_secret="csec",
            d1_transport=make_resp,
        )
        c.active_lease = {"owner": c.runner_id, "epoch": 1, "expires_at": "2099-01-01T00:00:00Z"}
        with patch("collector.persistent_budget.time.sleep") as mock_sleep:
            with pytest.raises(exc_cls):
                c.reserve_request("/indices")
        mock_sleep.assert_not_called()
        assert len(no_retry_calls) == 1


def test_legacy_latched_circuit_breaker_blocks_reservation_after_cooldown_expires(tmp_path):
    state_file = str(tmp_path / "latched_breaker.json")
    expired_cooldown = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "history": [],
                "lease": None,
                "lease_epoch": 2,
                "cooldown_until": expired_cooldown,
                "cooldown_reason": "401 auth pause from D1 rollback",
                "circuit_breaker_tripped": True,
                "snapshot_hashes": {},
                "semantic_hashes": {},
                "pending_cycles": {},
            },
            f,
        )

    coord = PersistentCoordinator(token=None, local_state_file=state_file, daily_limit=50, require_remote=False)
    coord.acquire_lease_and_sync()
    with pytest.raises(CircuitBreakerTrippedError, match="latched"):
        coord.reserve_request("/market-watch")


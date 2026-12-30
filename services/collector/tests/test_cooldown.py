from datetime import datetime, timezone, timedelta
from email.utils import format_datetime
import json
import os
import sys
import threading
import urllib.error
from unittest.mock import MagicMock, patch
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.budget import RequestBudgetManager
from collector.cooldown import (
    CooldownManager,
    CircuitBreakerTrippedError,
    parse_retry_after_seconds,
)
from collector.probe import run_bounded_probe
from collector.session_token import PSXTokenProvider
from collector.vendor.psx_dps.cache import Cache
from collector.vendor.psx_dps.errors import CoolingDown, TransportError
from collector.vendor.psx_dps.ratelimit import Breaker, Throttle
from collector.vendor.psx_dps.transport import Transport


def test_cooldown_on_429_retry_after(tmp_path):
    state_file = str(tmp_path / "cooldown_test.json")
    manager = CooldownManager(default_cooldown_seconds=300, state_file=state_file)

    assert manager.is_in_cooldown() is False

    # Simulate 429 with Retry-After: 120 seconds
    manager.record_error(status_code=429, retry_after=120, reason="Too Many Requests")

    assert manager.is_in_cooldown() is True
    assert 110 <= manager.remaining_cooldown_seconds() <= 120

    # Next attempt must raise CircuitBreakerTrippedError
    with pytest.raises(CircuitBreakerTrippedError) as exc:
        manager.check_preflight()

    assert "circuit breaker is active" in str(exc.value)


def test_cooldown_on_consecutive_errors(tmp_path):
    state_file = str(tmp_path / "cooldown_test.json")
    manager = CooldownManager(max_consecutive_errors=3, default_cooldown_seconds=60, state_file=state_file)

    # 1st error - not in cooldown yet
    manager.record_error(status_code=500, reason="Internal error")
    assert manager.is_in_cooldown() is False

    # 2nd error
    manager.record_error(status_code=500, reason="Internal error")
    assert manager.is_in_cooldown() is False

    # 3rd error - trips circuit breaker
    manager.record_error(status_code=500, reason="Internal error")
    assert manager.is_in_cooldown() is True
    assert manager.remaining_cooldown_seconds() > 0


def test_cooldown_clears_on_success(tmp_path):
    state_file = str(tmp_path / "cooldown_test.json")
    manager = CooldownManager(state_file=state_file)

    manager.record_error(status_code=429, retry_after=10)
    assert manager.is_in_cooldown() is True

    # After success (e.g. following cooldown), error count resets
    manager.record_success()
    assert manager.is_in_cooldown() is False
    assert manager.consecutive_errors == 0


def test_cross_runner_cooldown_sync(tmp_path):
    from collector.persistent_budget import PersistentCoordinator
    state_file = str(tmp_path / "budget_state.json")
    coord1 = PersistentCoordinator(local_state_file=state_file, require_remote=False)
    cd_manager1 = CooldownManager(coordinator=coord1, state_file=str(tmp_path / "cd_state.json"))

    # Runner 1 triggers a 429
    cd_manager1.record_error(status_code=429, retry_after=180, reason="Upstream rate limit")
    assert coord1.is_in_cooldown() is True

    # Runner 2 starts in a new runner context reading shared persistent state
    coord2 = PersistentCoordinator(local_state_file=state_file, require_remote=False)
    assert coord2.is_in_cooldown() is True
    assert 170 <= coord2.get_remaining_cooldown_seconds() <= 180

    # Runner 2 attempts reserve_request - must fail closed with CircuitBreakerTrippedError before socket call
    with pytest.raises(CircuitBreakerTrippedError) as exc:
        coord2.reserve_request("/stocks")
    assert "circuit breaker is active" in str(exc.value)


def test_parse_retry_after_seconds_int_and_http_date():
    assert parse_retry_after_seconds("120") == 120
    assert parse_retry_after_seconds(" 45 ") == 45
    assert parse_retry_after_seconds("0") == 0
    assert parse_retry_after_seconds(None) is None
    assert parse_retry_after_seconds("") is None
    assert parse_retry_after_seconds("not-a-valid-header") is None

    future_dt = datetime.now(timezone.utc) + timedelta(seconds=90)
    http_date = format_datetime(future_dt, usegmt=True)
    parsed_future = parse_retry_after_seconds(http_date)
    assert parsed_future is not None
    assert 85 <= parsed_future <= 92

    past_dt = datetime.now(timezone.utc) - timedelta(seconds=30)
    assert parse_retry_after_seconds(format_datetime(past_dt, usegmt=True)) == 0


def test_cooldown_utc_timestamp_parsing_naive_and_z_strings(tmp_path):
    state_file = tmp_path / "cooldown_utc.json"

    # 1. Trailing Z timestamp
    future_z = (datetime.now(timezone.utc) + timedelta(seconds=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    state_file.write_text(json.dumps({"consecutive_errors": 1, "cooldown_until": future_z}), encoding="utf-8")
    mgr_z = CooldownManager(state_file=str(state_file))
    assert mgr_z.is_in_cooldown() is True
    assert 80 <= mgr_z.remaining_cooldown_seconds() <= 92

    # 2. Naive ISO timestamp (interpreted as UTC without raising TypeError)
    future_naive = (datetime.now(timezone.utc) + timedelta(seconds=75)).replace(tzinfo=None).isoformat()
    state_file.write_text(json.dumps({"consecutive_errors": 2, "cooldown_until": future_naive}), encoding="utf-8")
    mgr_naive = CooldownManager(state_file=str(state_file))
    assert mgr_naive.is_in_cooldown() is True
    assert 65 <= mgr_naive.remaining_cooldown_seconds() <= 77


def test_cooldown_atomic_lock_safe_persistence_and_coordinator_failure_saves_local(tmp_path):
    state_file = str(tmp_path / "cooldown_atomic.json")
    failing_coord = MagicMock()
    failing_coord.is_in_cooldown.return_value = False
    failing_coord.get_remaining_cooldown_seconds.return_value = 0.0
    failing_coord.record_cooldown.side_effect = RuntimeError("coordinator unavailable")

    mgr = CooldownManager(state_file=state_file, coordinator=failing_coord)
    mgr.record_error(status_code=429, retry_after=150, reason="429 from upstream")

    # Local state must still be persisted despite coordinator failure
    assert os.path.exists(state_file)
    saved = json.loads(open(state_file, encoding="utf-8").read())
    assert saved["consecutive_errors"] == 1
    assert saved["cooldown_until"] is not None
    assert mgr.is_in_cooldown() is True

    # Simulate crash during os.replace: prior valid JSON must remain intact
    with patch("collector.cooldown.os.replace", side_effect=OSError("simulated crash")):
        mgr.record_success()
    after_crash = json.loads(open(state_file, encoding="utf-8").read())
    assert after_crash["cooldown_until"] is not None
    leftover_tmps = [p for p in os.listdir(tmp_path) if p.startswith(".cooldown_state_")]
    assert leftover_tmps == []

    # Concurrent writers must leave valid JSON
    errors = []

    def _worker(idx: int):
        try:
            m = CooldownManager(state_file=state_file)
            m.record_error(status_code=429, retry_after=60 + idx, reason=f"worker-{idx}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    final_data = json.loads(open(state_file, encoding="utf-8").read())
    assert final_data["cooldown_until"] is not None


def test_token_provider_preflight_cooldown_fails_closed(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "cooldown.json"))
    cooldown.record_error(status_code=429, retry_after=120, reason="active cooldown")

    provider = PSXTokenProvider(
        ttl_seconds=3600,
        budget_recorder=budget,
        cooldown_manager=cooldown,
    )
    # Even with an expired stale token cached, preflight must fail closed without HTTP or budget spend
    provider._cached_token = "stale_token_1234567890"
    provider._cached_at = datetime.now(timezone.utc) - timedelta(hours=2)

    with patch("urllib.request.urlopen") as mock_urlopen:
        with pytest.raises(CircuitBreakerTrippedError):
            provider.get_token()

    mock_urlopen.assert_not_called()
    assert budget.get_used_count() == 0


def test_token_provider_http_429_503_and_network_errors_fail_closed(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(
        max_consecutive_errors=2,
        default_cooldown_seconds=60,
        state_file=str(tmp_path / "cooldown.json"),
    )
    provider = PSXTokenProvider(
        ttl_seconds=3600,
        budget_recorder=budget,
        cooldown_manager=cooldown,
    )
    provider._cached_token = "stale_token_1234567890"
    provider._cached_at = datetime.now(timezone.utc) - timedelta(hours=2)

    # 1. HTTP 429 with integer Retry-After trips cooldown and refuses stale token bypass
    err_429 = urllib.error.HTTPError(
        "https://dps.psx.com.pk/",
        429,
        "Too Many Requests",
        {"Retry-After": "80"},
        None,
    )
    with patch("urllib.request.urlopen", side_effect=err_429):
        with pytest.raises(CircuitBreakerTrippedError):
            provider.get_token()

    assert cooldown.is_in_cooldown() is True
    assert 70 <= cooldown.remaining_cooldown_seconds() <= 80

    # 2. Clear cooldown, test HTTP 503 with HTTP-date Retry-After
    cooldown.record_success()
    http_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=110), usegmt=True)
    err_503 = urllib.error.HTTPError(
        "https://dps.psx.com.pk/",
        503,
        "Service Unavailable",
        {"Retry-After": http_date},
        None,
    )
    with patch("urllib.request.urlopen", side_effect=err_503):
        with pytest.raises(CircuitBreakerTrippedError):
            provider.get_token()

    assert cooldown.is_in_cooldown() is True
    assert 100 <= cooldown.remaining_cooldown_seconds() <= 112

    # 3. Clear cooldown, test URLError accumulating up to max_consecutive_errors=2
    cooldown.record_success()
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("timed out")):
        # 1st transient error (< max_consecutive_errors=2): records error, falls back to cached token
        assert provider.get_token() == "stale_token_1234567890"
        assert cooldown.is_in_cooldown() is False
        # 2nd transient error (>= max_consecutive_errors=2): trips cooldown & raises CircuitBreakerTrippedError
        with pytest.raises(CircuitBreakerTrippedError):
            provider.get_token()
    assert cooldown.is_in_cooldown() is True


def _make_fake_http_conn(status: int, body: bytes = b"{}", headers: dict | None = None):
    hdrs = headers or {}
    resp = MagicMock()
    resp.status = status
    resp.will_close = False
    resp.read.return_value = body
    resp.getheader.side_effect = lambda key, default=None: hdrs.get(key, default)

    conn = MagicMock()
    conn.getresponse.return_value = resp
    return conn


def test_transport_429_503_and_retry_exhaustion_propagate_to_cooldown_and_coordinator(tmp_path):
    from collector.persistent_budget import PersistentCoordinator

    coord_file = str(tmp_path / "persistent.json")
    coord = PersistentCoordinator(local_state_file=coord_file, require_remote=False)
    coord.acquire_lease_and_sync()

    cd = CooldownManager(
        max_consecutive_errors=1,
        default_cooldown_seconds=90,
        state_file=str(tmp_path / "cooldown.json"),
        coordinator=coord,
    )
    cache_dir = str(tmp_path / "dps_cache")
    transport = Transport(
        cache=Cache(cache_dir),
        throttle=Throttle(min_interval=0.0, directory=cache_dir),
        breaker=Breaker(directory=cache_dir),
        retries=2,
        state_dir=cache_dir,
        cooldown_manager=cd,
    )
    transport.budget_recorder = coord
    transport._node = "52.128.23.16"

    # 1. HTTP 429 with HTTP-date Retry-After propagates to Breaker, CooldownManager, and PersistentCoordinator
    retry_date = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=130), usegmt=True)
    conn_429 = _make_fake_http_conn(429, b"rate limited", {"Retry-After": retry_date})

    with patch.object(transport, "_open", return_value=conn_429) as mock_open:
        with pytest.raises(CoolingDown):
            transport.request("/market-watch")
        assert mock_open.call_count == 1

    assert cd.is_in_cooldown() is True
    assert coord.is_in_cooldown() is True
    assert 120 <= coord.get_remaining_cooldown_seconds() <= 132

    # Subsequent request() and probe() must fail before opening any socket or consuming budget
    used_before = len(coord.history)
    with patch("socket.create_connection") as mock_sock, patch.object(transport, "_open") as mock_open2:
        with pytest.raises(CoolingDown):
            transport.request("/indices")
        with pytest.raises(CoolingDown):
            transport.probe("52.128.23.16")
    mock_sock.assert_not_called()
    mock_open2.assert_not_called()
    assert len(coord.history) == used_before

    # 2. Reset breaker/cooldown and test exhausted 500/502/504 retries -> TransportError + CooldownManager tripped
    transport.close()
    cd.record_success()
    coord.cooldown_until = None
    coord._save_local_state({
        "history": coord.history,
        "lease": coord.active_lease,
        "lease_epoch": coord.lease_epoch,
        "cooldown_until": None,
        "snapshot_hashes": coord.snapshot_hashes,
    })
    transport.breaker = Breaker(directory=str(tmp_path / "dps_cache_2"))

    conn_502 = _make_fake_http_conn(502, b"bad gateway")
    with (
        patch("collector.vendor.psx_dps.transport.time.sleep"),
        patch.object(transport, "select_node", return_value="52.128.23.16"),
        patch.object(transport, "_open", return_value=conn_502),
    ):
        with pytest.raises(TransportError):
            transport.request("/market-watch")

    assert cd.is_in_cooldown() is True
    assert coord.is_in_cooldown() is True


def test_probe_live_mode_respects_pre_active_cooldown_without_sockets(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_cooldown"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "live_budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "live_cooldown.json"))
    cooldown.record_error(status_code=429, retry_after=95, reason="pre-existing cooldown")

    out_dir = tmp_path / "probe_cd_out"
    with (
        patch("collector.probe.RequestBudgetManager", return_value=budget),
        patch("collector.probe.CooldownManager", return_value=cooldown),
        patch("socket.create_connection", side_effect=AssertionError("must not open TCP socket")),
        patch("urllib.request.urlopen", side_effect=AssertionError("must not open HTTP URL")),
    ):
        res = run_bounded_probe(mode="live", output_dir=str(out_dir), include_history_date=True)

    assert res["cooldown_active"] is True
    assert res["remaining_cooldown_seconds"] > 0
    assert res["requests_executed"] == 0
    assert res["actual_upstream_requests"] == 0
    assert res["budget_used_24h"] == 0
    assert len(res["calls"]) == 7
    assert all(c["status"] == "COOLDOWN_ACTIVE" for c in res["calls"])
    assert res["history_date_check"]["status"] == "COOLDOWN_ACTIVE"

    # Also verify live mode injects cooldown_manager onto adapter.token_provider & transport
    cooldown.record_success()
    seen = {}

    def _capture_adapter(*args, **kwargs):
        from collector.adapters.psx_dps_adapter import PSXDPSAdapter
        real = PSXDPSAdapter(cache_dir=str(tmp_path / "dps_cache"), *args, **kwargs)
        real.client.symbols = MagicMock(return_value=[{"symbol": "OGDC"}])
        real.client.snapshot = MagicMock(return_value={"rows": [{"symbol": "OGDC"}]})
        real.client.eod = MagicMock(return_value=[{"date": "2026-11-03", "open": 100, "close": 101, "volume": 10}])
        real.client.indices = MagicMock(return_value=[{"Index": "KSE100"}])
        real.client.intraday = MagicMock(return_value=[{"time": "t", "price": 101, "volume": 10}])
        seen["adapter"] = real
        return real

    with (
        patch("collector.probe.RequestBudgetManager", return_value=budget),
        patch("collector.probe.CooldownManager", return_value=cooldown),
        patch("collector.probe.PSXDPSAdapter", side_effect=_capture_adapter),
        patch("collector.probe.time.sleep"),
    ):
        run_bounded_probe(mode="live", output_dir=str(tmp_path / "probe_inject_out"))

    assert seen["adapter"].token_provider.cooldown_manager is cooldown
    assert seen["adapter"].client.transport.cooldown_manager is cooldown

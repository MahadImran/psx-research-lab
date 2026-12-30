from datetime import datetime, timezone
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.adapters.base import UpstreamResponse
from collector.adapters.fixture_adapter import FixtureAdapter
from collector.adapters.psx_dps_adapter import PSXDPSAdapter
from collector.budget import RequestBudgetManager
from collector.cooldown import CooldownManager
from collector.probe import latest_completed_weekday_pkt, run_bounded_probe
from collector.quarantine import DataQualityGrade, QuarantineAuditor
from collector.reconciliation import EODReconciler
from collector.storage import StorageManager
from collector.vendor.psx_dps.errors import NoData, UnknownSymbol, UpstreamError


def test_historical_eod_timeseries_normalization():
    # PSX /timeseries/eod/<SYMBOL> format: array of [date_str, open, close, volume]
    raw_eod_response = [
        ["2026-10-26", 132.5, 134.0, 1500000],
        ["2026-10-27", 134.0, 133.8, 1200000],
        ["2026-10-28", 133.8, 135.2, 1800000],
        ["2026-10-29", 135.0, 136.0, 2100000],
        ["2026-10-30", 135.0, 136.2, 2450800],
    ]

    normalized_bars = []
    for item in raw_eod_response:
        trading_date, open_val, close_val, volume_val = item
        bar = {
            "symbol": "OGDC",
            "tradingDate": trading_date,
            "open": float(open_val),
            "high": None,  # High is null in eod() timeseries; must not be fabricated
            "low": None,   # Low is null in eod() timeseries; must not be fabricated
            "close": float(close_val),
            "volume": int(volume_val),
            "revision": 0,
            "is_unadjusted": True,  # Critical limitation: raw settlement close, not split/dividend-adjusted
        }
        valid, failure = QuarantineAuditor.audit_daily_bar(bar)
        assert valid is True
        assert failure is None
        normalized_bars.append(bar)

    assert len(normalized_bars) == 5
    assert normalized_bars[4]["close"] == 136.2
    assert normalized_bars[4]["high"] is None


def test_historical_intraday_tick_sequence_preservation():
    # PSX intraday ticks often report identical prices & volumes in the same second
    raw_ticks = [
        {"time": "09:30:15", "price": 135.5, "volume": 500},
        {"time": "09:30:15", "price": 135.5, "volume": 500},  # Identical tick
        {"time": "09:30:16", "price": 135.6, "volume": 1000},
    ]

    preserved_ticks = []
    for seq_id, tick in enumerate(raw_ticks):
        preserved_ticks.append({
            "symbol": "OGDC",
            "sequenceId": seq_id,  # Monotonic key prevents dropping identical trades
            "marketTimeKarachi": tick["time"],
            "price": tick["price"],
            "volume": tick["volume"],
        })

    assert len(preserved_ticks) == 3
    assert preserved_ticks[0]["sequenceId"] != preserved_ticks[1]["sequenceId"]
    assert preserved_ticks[0]["price"] == preserved_ticks[1]["price"]


def test_market_wide_datewise_historical_reconciliation():
    reconciler = EODReconciler()
    # POST /historical sample representing full-market settlement (subset of 712 symbols)
    official_market = [
        {"symbol": "OGDC", "open": 135.0, "high": 137.5, "low": 134.2, "close": 136.2, "volume": 2450800},
        {"symbol": "ENGROH", "open": 286.0, "high": 290.0, "low": 284.0, "close": 288.5, "volume": 850000},
        {"symbol": "HUBC", "open": 118.0, "high": 120.5, "low": 117.8, "close": 119.4, "volume": 1200000},
    ]
    preliminary_snapshot = [
        {"symbol": "OGDC", "current": 136.0, "volume": 2400000},  # Price & vol revised at settlement
        {"symbol": "ENGROH", "current": 288.5, "volume": 850000}, # Exact match
        {"symbol": "HUBC", "current": 119.4, "volume": 1190000},   # Vol revised
    ]

    res = reconciler.reconcile_trading_day("2026-10-30", official_market, preliminary_snapshot)
    assert res["totalSymbols"] == 3
    assert res["revisionsCount"] == 2
    assert res["quarantinedCount"] == 0

    ogdc_bar = next(b for b in res["bars"] if b["symbol"] == "OGDC")
    assert ogdc_bar["revision"] == 1
    assert ogdc_bar["high"] == 137.5
    assert ogdc_bar["low"] == 134.2

    engro_bar = next(b for b in res["bars"] if b["symbol"] == "ENGROH")
    assert engro_bar["revision"] == 0


def test_storage_normalize_eod_bars_two_symbols_preserves_nullable_high_low():
    ogdc_raw = [
        {"date": "2026-10-29", "open": 134.0, "close": 135.0, "volume": 2100000},
        {"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 2450800},
    ]
    engroh_raw = [
        ["2026-10-29", 285.0, 286.0, 610000],
        ["2026-10-30", 287.0, 285.5, 680400],
    ]

    ogdc_bars = StorageManager.normalize_eod_bars(
        "OGDC",
        ogdc_raw,
        source="psx-dps",
        fetched_at_utc="2026-10-30T16:00:00Z",
    )
    engroh_bars = StorageManager.normalize_eod_bars(
        "ENGROH",
        engroh_raw,
        source="psx-dps",
        fetched_at_utc="2026-10-30T16:00:00Z",
    )

    assert len(ogdc_bars) == 2
    assert len(engroh_bars) == 2
    for bar in ogdc_bars + engroh_bars:
        assert bar["high"] is None
        assert bar["low"] is None
        assert bar["dataGrade"] == DataQualityGrade.GRADE_B
        assert bar["isQuarantined"] is False
        assert len(bar["hash"]) == 64
        valid, reason = QuarantineAuditor.audit_daily_bar(bar)
        assert valid is True
        assert reason is None

    assert ogdc_bars[1]["symbol"] == "OGDC"
    assert engroh_bars[1]["symbol"] == "ENGROH"
    assert ogdc_bars[1]["hash"] != engroh_bars[1]["hash"]


def test_psx_dps_nodata_and_unknown_symbol_do_not_trip_cooldown(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(
        max_consecutive_errors=2,
        state_file=str(tmp_path / "cooldown.json"),
    )
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    # 3 consecutive NoData / UnknownSymbol calls must NOT trip cooldown
    adapter.client.history_by_date = MagicMock(
        side_effect=NoData("2026-11-01: no rows (weekend, public holiday, or too old)")
    )
    adapter.client.eod = MagicMock(side_effect=UnknownSymbol("FAKE: no eod data"))
    adapter.client.index_constituents = MagicMock(side_effect=NoData("NOIDX: no constituents"))

    with pytest.raises(NoData):
        adapter.get_historical_date("2026-11-01")
    with pytest.raises(UnknownSymbol):
        adapter.get_eod("FAKE")
    with pytest.raises(NoData):
        adapter.get_index_constituents("NOIDX")

    assert cooldown.consecutive_errors == 0
    assert cooldown.is_in_cooldown() is False
    assert budget.get_used_count() == 3

    # By contrast, real UpstreamError / 503 still trips CooldownManager normally
    adapter.client.history_by_date = MagicMock(side_effect=UpstreamError("HTTP 503"))
    with pytest.raises(UpstreamError):
        adapter.get_historical_date("2026-10-30")
    assert cooldown.consecutive_errors == 1
    assert cooldown.is_in_cooldown() is True
    assert budget.get_used_count() == 4


def test_psx_dps_two_symbol_eod_alias_and_index_constituents_capabilities(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "cooldown.json"))
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    def _eod_side_effect(sym):
        adapter.client.transport.requests_made += 1
        return [{"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 2450800}]

    def _constituents_side_effect(code):
        adapter.client.transport.requests_made += 1
        return [{"SYMBOL": "OGDC", "NAME": "Oil & Gas Development"}]

    adapter.client.eod = MagicMock(side_effect=_eod_side_effect)
    adapter.client.index_constituents = MagicMock(side_effect=_constituents_side_effect)

    ogdc_resp = adapter.get_eod("OGDC")
    engro_resp = adapter.get_eod("ENGRO")
    const_resp = adapter.get_index_constituents("kse100")

    assert ogdc_resp.endpoint == "eod/OGDC"
    assert engro_resp.endpoint == "eod/ENGROH"
    assert const_resp.endpoint == "index_constituents/KSE100"
    assert ogdc_resp.upstream_requests_delta == 1
    assert engro_resp.upstream_requests_delta == 1
    assert const_resp.upstream_requests_delta == 1
    assert budget.get_used_count() == 3

    caps = adapter.describe_capabilities()
    assert "get_index_constituents" in caps["endpoints"]
    assert "unavailable" in caps["endpoints"]["get_index_constituents"]["limitations"].lower()
    assert "nodata" in caps["endpoints"]["get_historical_date"]["limitations"].lower()
    limitations_joined = " ".join(caps["known_limitations"]).lower()
    assert "historical point-in-time constituent membership" in limitations_joined
    assert "history_by_date" in limitations_joined


def test_fixture_adapter_get_historical_date_success_and_nodata(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "cooldown.json"))
    adapter = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)

    resp = adapter.get_historical_date("2026-10-30")
    assert resp.status_code == 200
    assert resp.endpoint == "history_date/2026-10-30"
    assert resp.record_count == 2
    assert {r["symbol"] for r in resp.data} == {"OGDC", "ENGRO"}
    assert all(r["high"] is None and r["low"] is None for r in resp.data)

    with pytest.raises(NoData):
        adapter.get_historical_date("2026-12-25")

    assert cooldown.consecutive_errors == 0
    assert cooldown.is_in_cooldown() is False
    assert budget.get_used_count() == 2


def test_latest_completed_weekday_pkt_skips_weekends_and_holidays():
    # 2026-12-28 (Monday): Dec 27 Sun, Dec 26 Sat, Dec 25 Quaid-e-Azam Day holiday -> Dec 24 Thu
    assert latest_completed_weekday_pkt("2026-12-28") == "2026-12-24"
    # 2026-11-02 (Monday): Nov 1 Sun, Oct 31 Sat -> Oct 30 Fri
    assert latest_completed_weekday_pkt("2026-11-02") == "2026-10-30"


def test_probe_offline_with_history_date_and_pending_settlement(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_offline"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    # 1. Offline run with matching fixture date 2026-10-30 during weekend (off-session)
    res_ok = run_bounded_probe(
        mode="offline",
        output_dir=str(tmp_path / "probe_ok"),
        include_history_date=True,
        now_utc=datetime(2026, 10, 31, 8, 0, 0, tzinfo=timezone.utc),
    )
    assert res_ok["requests_executed"] == 7
    assert res_ok["fixture_calls"] == 7
    assert res_ok["actual_upstream_requests"] == 0
    assert res_ok["budget_used_24h"] == 7
    assert res_ok["budget_remaining_24h"] == 243
    assert res_ok["session_context"]["trading_date_pkt"] == "2026-10-31"
    assert res_ok["session_context"]["session"] == "CLOSED_WEEKEND"
    assert res_ok["session_context"]["is_market_open"] is False
    assert "in_eod_window" in res_ok["session_context"]
    assert "is_ramadan" in res_ok["session_context"]

    calls_by_id = {c["id"]: c for c in res_ok["calls"]}
    assert set(calls_by_id.keys()) == {
        "symbols",
        "snapshot",
        "eod_ogdc",
        "eod_engro",
        "indices",
        "intraday_ogdc",
        "history_date",
    }
    assert calls_by_id["history_date"]["status"] == "SUCCESS"
    assert calls_by_id["history_date"]["record_count"] == 2
    assert calls_by_id["intraday_ogdc"]["session_label"] == "OFF_SESSION_PRIOR_DATA"
    assert res_ok["history_date_check"]["target_date"] == "2026-10-30"
    assert res_ok["history_date_check"]["status"] == "SUCCESS"

    # 2. Offline run with a holiday date -> NoData handled cleanly as PENDING_SETTLEMENT_OR_NODATA
    res_nodata = run_bounded_probe(
        mode="offline",
        output_dir=str(tmp_path / "probe_nodata"),
        history_date="2026-12-25",
        now_utc=datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert res_nodata["requests_executed"] == 7
    assert res_nodata["session_context"]["session"] == "CLOSED_HOLIDAY"
    nd_calls = {c["id"]: c for c in res_nodata["calls"]}
    assert nd_calls["history_date"]["status"] == "PENDING_SETTLEMENT_OR_NODATA"
    assert nd_calls["history_date"]["session_label"] == "PENDING_SETTLEMENT_OR_NODATA"
    assert res_nodata["history_date_check"]["status"] == "PENDING_SETTLEMENT_OR_NODATA"

    # Zero mutation of HOME
    assert not (fake_home / ".psx_budget_state.json").exists()
    assert not (fake_home / ".psx_cooldown_state.json").exists()


def test_probe_mocked_live_pending_settlement_history_date_accounting(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_live"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "live_budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "live_cooldown.json"))
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "dps_cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    def _inc_and_return(val):
        def _fn(*_args, **_kwargs):
            adapter.client.transport.requests_made += 1
            return val
        return _fn

    def _raise_nodata(*_args, **_kwargs):
        adapter.client.transport.requests_made += 1
        raise NoData("2026-10-30: settlement pending")

    adapter.client.symbols = MagicMock(return_value=[{"symbol": "OGDC"}, {"symbol": "ENGROH"}])
    adapter.client.snapshot = MagicMock(side_effect=_inc_and_return({"rows": [{"symbol": "OGDC"}]}))
    adapter.client.eod = MagicMock(side_effect=[
        [{"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 2450800}],
        [{"date": "2026-10-30", "open": 287.0, "close": 285.5, "volume": 680400}],
    ])
    adapter.client.indices = MagicMock(return_value=[{"Index": "KSE100", "Current": "90000"}])
    adapter.client.intraday = MagicMock(side_effect=_inc_and_return([
        {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
        {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
    ]))
    adapter.client.history_by_date = MagicMock(side_effect=_raise_nodata)

    with (
        patch("collector.probe.RequestBudgetManager", return_value=budget),
        patch("collector.probe.CooldownManager", return_value=cooldown),
        patch("collector.probe.PSXDPSAdapter", return_value=adapter),
        patch("collector.probe.time.sleep"),
    ):
        res = run_bounded_probe(
            mode="live",
            output_dir=str(tmp_path / "live_probe"),
            include_history_date=True,
            now_utc=datetime(2026, 11, 2, 13, 0, 0, tzinfo=timezone.utc),  # 18:00 PKT post-close
        )

    assert res["requests_executed"] == 7
    assert res["actual_upstream_requests"] == 3  # snapshot + intraday + history_date NoData
    assert res["cached_calls"] == 4
    assert res["budget_used_24h"] == 7
    assert cooldown.consecutive_errors == 0
    assert cooldown.is_in_cooldown() is False

    calls_by_id = {c["id"]: c for c in res["calls"]}
    assert calls_by_id["eod_ogdc"]["status"] == "SUCCESS"
    assert calls_by_id["eod_engro"]["status"] == "SUCCESS"
    assert calls_by_id["intraday_ogdc"]["session_label"] == "OFF_SESSION_PRIOR_DATA"
    assert calls_by_id["history_date"]["status"] == "PENDING_SETTLEMENT_OR_NODATA"
    assert calls_by_id["history_date"]["upstream_requests_delta"] == 1
    assert res["history_date_check"]["target_date"] == "2026-10-30"
    assert res["history_date_check"]["status"] == "PENDING_SETTLEMENT_OR_NODATA"
    assert not (fake_home / ".psx_budget_state.json").exists()


def _make_fake_archive_mgr(tmp_path):
    from collector.archive import ArchiveCommitError, DurableArchiveManager
    import gzip
    import hashlib

    mgr = DurableArchiveManager(
        repo_name="MahadImran/psx-research-data",
        token="fake-test-token",
        local_archive_dir=str(tmp_path / "archive"),
        require_remote=True,
    )
    store = {}

    def _commit_file(rel_path, content_bytes, commit_message, expected_sha=None):
        if rel_path.startswith("raw/") and rel_path in store and store[rel_path] != content_bytes:
            raise ArchiveCommitError(
                f"Immutability violation: raw archive object {rel_path} already exists with differing content"
            )
        store[rel_path] = content_bytes
        return True

    def _read_file(rel_path, retries=3, retry_delay=0.75):
        data = store.get(rel_path)
        if data is None:
            return None, None
        return data, hashlib.sha1(data).hexdigest()

    def _commit_manifest(trading_date, payload):
        rel = f"manifests/{trading_date}.json"
        existing = store.get(rel)
        merged = json.loads(existing.decode("utf-8")) if existing else {"verifiedArchiveFiles": [], "cycles": []}
        merged.update(payload)
        files = set(merged.get("verifiedArchiveFiles", []))
        files.update(payload.get("verifiedArchiveFiles", []))
        merged["verifiedArchiveFiles"] = sorted(files)
        merged.setdefault("cycles", []).append({"generatedAtUtc": payload["generatedAtUtc"]})
        store[rel] = json.dumps(merged, sort_keys=True).encode("utf-8")
        return rel

    mgr.commit_file_to_archive = MagicMock(side_effect=_commit_file)
    mgr.read_remote_file = MagicMock(side_effect=_read_file)
    mgr.commit_daily_manifest = MagicMock(side_effect=_commit_manifest)
    return mgr, store


def _make_raw_resp(endpoint, data, raw_bytes):
    import hashlib

    return UpstreamResponse(
        source="psx-dps",
        endpoint=endpoint,
        data=data,
        raw_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        semantic_sha256=hashlib.sha256(json.dumps(data, sort_keys=True).encode("utf-8")).hexdigest(),
        record_count=len(data) if isinstance(data, list) else len(data.get("rows", [])),
        duration_ms=2.0,
        is_cached=False,
        upstream_requests_delta=1,
        raw_bytes=raw_bytes,
    )


def test_verify_durable_archive_exact_raw_eod_intraday_and_reconciliation(tmp_path):
    from collector import verify_durable_archive

    mgr, store = _make_fake_archive_mgr(tmp_path)
    indices_list = [
        {"Index": f"IDX{i}", "Current": 1000.0 + i, "High": 1010.0 + i, "Low": 990.0 + i, "Volume": 100}
        for i in range(10)
    ]
    stock_rows = [
        {
            "symbol": f"SYM{i:03d}",
            "ldcp": 99.0 + i,
            "open": 100.0 + i,
            "high": 102.0 + i,
            "low": 98.5 + i,
            "close": 100.0 + i,
            "change": 1.0,
            "percentChange": 1.01,
            "volume": 1000.0,
            "listed": ["KSE100"],
        }
        for i in range(400)
    ]
    stock_rows[0] = {
        "symbol": "OGDC",
        "ldcp": 135.0,
        "open": 135.0,
        "high": 137.5,
        "low": 134.2,
        "close": 136.0,
        "change": 1.0,
        "percentChange": 0.74,
        "volume": 2400000.0,
        "listed": ["KSE100"],
    }
    snapshot_obj = {"rows": stock_rows}

    eod_ogdc = [{"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 2450800}]
    eod_engroh = [["2026-10-30", 287.0, 285.5, 680400]]
    intraday_ogdc = [
        {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
        {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
    ]
    hist_date_bars = [
        {"symbol": "OGDC", "open": 135.0, "high": 137.5, "low": 134.2, "close": 136.2, "volume": 2450800},
    ]

    mock_adapter = MagicMock()
    mock_adapter.get_indices.return_value = _make_raw_resp("indices", indices_list, b'[{"Index":"IDX0"}]')
    mock_adapter.get_snapshot.return_value = _make_raw_resp("snapshot", snapshot_obj, b'{"rows":[{"symbol":"OGDC"}]}')
    mock_adapter.get_eod.side_effect = [
        _make_raw_resp("eod/OGDC", eod_ogdc, b'[{"date":"2026-10-30","open":135.0}]'),
        _make_raw_resp("eod/ENGROH", eod_engroh, b'[["2026-10-30",287.0,285.5,680400]]'),
    ]
    mock_adapter.get_intraday.return_value = _make_raw_resp(
        "intraday/OGDC", intraday_ogdc, b'[{"time":"09:15:30","price":135.0,"volume":500}]'
    )
    mock_adapter.get_historical_date.return_value = _make_raw_resp(
        "history_date/2026-10-30", hist_date_bars, b'[{"symbol":"OGDC","close":136.2}]'
    )

    remaining = {"val": 250}
    mock_coord = MagicMock()
    mock_coord.get_remaining_requests.side_effect = lambda: remaining["val"]
    mock_coord.acquire_lease_and_sync.side_effect = lambda: None
    mock_coord.sync_budget_to_remote.side_effect = lambda: remaining.__setitem__("val", 244)

    with (
        patch.object(verify_durable_archive, "PersistentCoordinator", return_value=mock_coord),
        patch.object(verify_durable_archive, "PSXTokenProvider", return_value=MagicMock()),
        patch.object(verify_durable_archive, "PSXDPSAdapter", return_value=mock_adapter),
        patch.object(verify_durable_archive, "DurableArchiveManager", return_value=mgr),
    ):
        result = verify_durable_archive.run_verification(
            token="fake-test-token",
            include_history_date=True,
            history_date="2026-10-30",
            now_utc=datetime(2026, 10, 31, 8, 0, 0, tzinfo=timezone.utc),
        )

    assert result["status"] == "PASSED"
    assert result["archivedFileCount"] == 6
    assert result["budgetBefore"] == 250
    assert result["budgetSpent"] == 6
    assert result["indicesSummary"]["validIndices"] == 10
    assert result["indicesSummary"]["rawSha256"]
    assert result["snapshotSummary"]["validStocks"] == 400
    assert result["snapshotSummary"]["rawSha256"]
    assert result["eodSummary"]["OGDC"]["nullableHighLowBars"] == 1
    assert result["eodSummary"]["ENGROH"]["nullableHighLowBars"] == 1
    assert result["intradaySummary"]["OGDC"]["status"] == "ARCHIVED"
    assert result["intradaySummary"]["OGDC"]["sequenceOrdered"] is True
    assert result["intradaySummary"]["OGDC"]["totalTicks"] == 2
    assert result["intradaySummary"]["OGDC"]["sessionLabel"]["status"] == "OFF_SESSION_PRIOR_DATA"
    assert result["reconciliationSummary"]["status"] == "RECONCILED"
    assert result["reconciliationSummary"]["revisionsCount"] == 1
    assert all(p.endswith(".raw.gz") for p in store if p.startswith("raw/"))
    mock_coord.release_lease.assert_called_once()


def test_verify_durable_archive_handles_intraday_nodata_without_full_history_claim(tmp_path):
    from collector import verify_durable_archive

    mgr, store = _make_fake_archive_mgr(tmp_path)
    indices_list = [
        {"Index": f"IDX{i}", "Current": 1000.0 + i, "High": 1010.0 + i, "Low": 990.0 + i, "Volume": 100}
        for i in range(10)
    ]
    stock_rows = [{"symbol": f"SYM{i:03d}", "current": 100.0 + i, "volume": 1000} for i in range(400)]

    mock_adapter = MagicMock()
    mock_adapter.get_indices.return_value = _make_raw_resp("indices", indices_list, b'[{"Index":"IDX0"}]')
    mock_adapter.get_snapshot.return_value = _make_raw_resp("snapshot", {"rows": stock_rows}, b'{"rows":[]}')
    mock_adapter.get_eod.return_value = _make_raw_resp(
        "eod/OGDC", [{"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 1000}], b'[]'
    )
    mock_adapter.get_intraday.side_effect = NoData("No intraday rows for session")

    remaining = {"val": 250}
    mock_coord = MagicMock()
    mock_coord.get_remaining_requests.side_effect = lambda: remaining["val"]
    mock_coord.sync_budget_to_remote.side_effect = lambda: remaining.__setitem__("val", 246)

    with (
        patch.object(verify_durable_archive, "PersistentCoordinator", return_value=mock_coord),
        patch.object(verify_durable_archive, "PSXTokenProvider", return_value=MagicMock()),
        patch.object(verify_durable_archive, "PSXDPSAdapter", return_value=mock_adapter),
        patch.object(verify_durable_archive, "DurableArchiveManager", return_value=mgr),
    ):
        result = verify_durable_archive.run_verification(
            token="fake-test-token",
            eod_symbols=("OGDC",),
            intraday_symbols=("OGDC",),
            now_utc=datetime(2026, 10, 31, 8, 0, 0, tzinfo=timezone.utc),
        )

    assert result["status"] == "PASSED"
    assert result["intradaySummary"]["OGDC"]["status"] == "UNAVAILABLE_FOR_SESSION"
    manifest = json.loads(store[result["manifestPath"]].decode("utf-8"))
    assert "not full historical backfill" in manifest["coverageNote"].lower()
    mock_coord.release_lease.assert_called_once()


def test_parse_snapshot_int_accepts_whole_floats_and_rejects_invalid():
    from collector.pipeline import _build_snapshot_candidate
    from collector.quarantine import QuarantineAuditor

    valid_cand = _build_snapshot_candidate(
        {"symbol": "OGDC", "close": 136.0, "volume": 2400000.0, "change": 1.0, "percentChange": 0.74}
    )
    assert valid_cand["volume"] == 2400000
    assert isinstance(valid_cand["volume"], int)
    ok, err = QuarantineAuditor.audit_snapshot_observation(valid_cand)
    assert ok is True, err

    for bad_vol in (10.5, -1.0, float("nan"), float("inf"), True, False, "abc"):
        cand = _build_snapshot_candidate({"symbol": "OGDC", "close": 136.0, "volume": bad_vol})
        ok_bad, _ = QuarantineAuditor.audit_snapshot_observation(cand)
        assert ok_bad is False, f"expected volume={bad_vol!r} to be quarantined"

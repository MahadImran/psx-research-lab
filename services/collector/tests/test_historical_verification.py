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

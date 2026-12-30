from datetime import datetime, timezone
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.adapters.base import UpstreamResponse
from collector.adapters.fixture_adapter import FixtureAdapter
from collector.adapters.psx_dps_adapter import PSXDPSAdapter
from collector.budget import RequestBudgetManager
from collector.calendar import PKT_ZONE
from collector.cooldown import CooldownManager
from collector.probe import run_bounded_probe
from collector.quarantine import QuarantineAuditor
from collector.storage import StorageManager
from collector.vendor.psx_dps.errors import NoData, UnknownSymbol


def test_intraday_sequence_preservation():
    """
    Contract test: identical ticks (same timestamp, price, volume) must NOT be dropped
    by a naive (timestamp, price) unique constraint.
    SequenceId must distinguish them.
    """
    adapter = FixtureAdapter()
    resp = adapter.get_intraday("OGDC")
    assert resp.status_code == 200

    ticks = resp.data
    assert len(ticks) >= 3

    # Check that sequenceIds are strictly ordered
    seq_ids = [t["sequenceId"] for t in ticks]
    assert seq_ids == sorted(seq_ids)

    # In our fixture, tick 1 and 2 have identical timestamp, price, and volume
    tick1, tick2 = ticks[0], ticks[1]
    assert tick1["timestampUtc"] == tick2["timestampUtc"]
    assert tick1["price"] == tick2["price"]
    assert tick1["volume"] == tick2["volume"]
    assert tick1["sequenceId"] != tick2["sequenceId"]


def test_storage_normalize_intraday_ticks_preserves_identical_ticks_and_monotonic_sequence():
    raw_ticks = [
        {"time": datetime(2026, 10, 30, 9, 15, 30, tzinfo=PKT_ZONE), "price": 135.0, "volume": 500},
        {"time": datetime(2026, 10, 30, 9, 15, 30, tzinfo=PKT_ZONE), "price": 135.0, "volume": 500},
        {"time": datetime(2026, 10, 30, 9, 16, 10, tzinfo=PKT_ZONE), "price": 135.25, "volume": 1200},
    ]

    normalized = StorageManager.normalize_intraday_ticks("ogdc", raw_ticks, trading_date_pkt="2026-10-30")
    assert len(normalized) == 3
    assert [t["sequenceId"] for t in normalized] == [0, 1, 2]
    assert normalized[0]["symbol"] == "OGDC"
    assert normalized[0]["timestampUtc"] == "2026-10-30T04:15:30Z"
    assert normalized[0]["marketTimeKarachi"] == "09:15:30"
    assert normalized[0]["price"] == normalized[1]["price"] == 135.0
    assert normalized[0]["volume"] == normalized[1]["volume"] == 500

    # Must survive QuarantineAuditor deduplication without dropping identical price/volume ticks
    audited = QuarantineAuditor.deduplicate_and_quarantine(normalized, record_type="intraday_tick")
    assert all(not item["is_quarantined"] for item in audited)
    assert len(audited) == 3


def test_storage_normalize_intraday_ticks_supports_wall_clock_strings():
    raw_ticks = [
        {"time": "09:30:15", "price": 135.5, "volume": 500},
        {"time": "09:30:15", "price": 135.5, "volume": 500},
    ]
    normalized = StorageManager.normalize_intraday_ticks("OGDC", raw_ticks, trading_date_pkt="2026-10-30")
    assert [t["sequenceId"] for t in normalized] == [0, 1]
    assert normalized[0]["timestampUtc"] == "2026-10-30T04:30:15Z"
    assert normalized[1]["timestampUtc"] == "2026-10-30T04:30:15Z"
    assert normalized[0]["marketTimeKarachi"] == "09:30:15"


def test_psx_dps_intraday_unknown_symbol_and_nodata_do_not_trip_cooldown(tmp_path):
    budget = RequestBudgetManager(daily_limit=250, state_file=str(tmp_path / "budget.json"))
    cooldown = CooldownManager(state_file=str(tmp_path / "cooldown.json"))
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    adapter.client.intraday = MagicMock(side_effect=UnknownSymbol("BADSYM: no int data"))
    with pytest.raises(UnknownSymbol):
        adapter.get_intraday("BADSYM")

    adapter.client.intraday = MagicMock(side_effect=NoData("OGDC: no intraday rows"))
    with pytest.raises(NoData):
        adapter.get_intraday("OGDC")

    assert cooldown.consecutive_errors == 0
    assert cooldown.is_in_cooldown() is False
    assert budget.get_used_count() == 2


def test_probe_intraday_labels_off_session_and_live_session(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_intraday"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    def _resp(endpoint, data, is_cached, delta):
        return UpstreamResponse(
            source="psx-dps",
            endpoint=endpoint,
            data=data,
            raw_sha256="b" * 64,
            record_count=len(data) if isinstance(data, list) else len(data.get("rows", [])),
            duration_ms=1.5,
            is_cached=is_cached,
            upstream_requests_delta=delta,
        )

    def _build_mock_adapter():
        mock_adapter = MagicMock()
        mock_adapter.source_name = "psx-dps"
        mock_adapter.get_symbols.return_value = _resp("symbols", [{"symbol": "OGDC"}], True, 0)
        mock_adapter.get_snapshot.return_value = _resp("snapshot", {"rows": [{"symbol": "OGDC"}]}, False, 1)
        mock_adapter.get_eod.side_effect = [
            _resp("eod/OGDC", [{"date": "2026-10-30", "open": 135.0, "close": 136.2, "volume": 1000}], False, 1),
            _resp("eod/ENGROH", [{"date": "2026-10-30", "open": 287.0, "close": 285.5, "volume": 500}], False, 1),
        ]
        mock_adapter.get_indices.return_value = _resp("indices", [{"Index": "KSE100"}], True, 0)
        mock_adapter.get_intraday.return_value = _resp(
            "intraday/OGDC",
            [
                {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
                {"time": "2026-10-30T09:15:30+05:00", "price": 135.0, "volume": 500},
            ],
            False,
            1,
        )
        return mock_adapter

    # Off-session: Saturday 2026-10-31T08:00:00Z (13:00 PKT)
    with patch("collector.probe.PSXDPSAdapter", return_value=_build_mock_adapter()), patch("collector.probe.time.sleep"):
        off_res = run_bounded_probe(
            mode="live",
            output_dir=str(tmp_path / "off"),
            now_utc=datetime(2026, 10, 31, 8, 0, 0, tzinfo=timezone.utc),
        )
    assert off_res["session_context"]["session"] == "CLOSED_WEEKEND"
    assert off_res["session_context"]["is_market_open"] is False
    off_intraday = next(c for c in off_res["calls"] if c["id"] == "intraday_ogdc")
    assert off_intraday["session_label"] == "OFF_SESSION_PRIOR_DATA"
    assert "OFF_SESSION_PRIOR_DATA" in off_intraday["provenance_label"]

    # Open session: Monday 2026-11-02T05:30:00Z (10:30 PKT)
    with patch("collector.probe.PSXDPSAdapter", return_value=_build_mock_adapter()), patch("collector.probe.time.sleep"):
        live_res = run_bounded_probe(
            mode="live",
            output_dir=str(tmp_path / "live"),
            now_utc=datetime(2026, 11, 2, 5, 30, 0, tzinfo=timezone.utc),
        )
    assert live_res["session_context"]["session"] == "REGULAR_SESSION"
    assert live_res["session_context"]["is_market_open"] is True
    live_intraday = next(c for c in live_res["calls"] if c["id"] == "intraday_ogdc")
    assert live_intraday["session_label"] == "LIVE_SESSION_DATA"
    assert "LIVE_SESSION_DATA" in live_intraday["provenance_label"]
    assert not (fake_home / ".psx_budget_state.json").exists()


def test_storage_normalize_intraday_ticks_epoch_converts_utc_to_pkt():
    # 2026-10-30T04:15:30Z == 2026-10-30 09:15:30 PKT (UTC+5)
    epoch_sec = int(datetime(2026, 10, 30, 4, 15, 30, tzinfo=timezone.utc).timestamp())
    raw_ticks = [
        {"time": epoch_sec, "price": 135.0, "volume": 500},
        {"time": epoch_sec, "price": 135.0, "volume": 500},
    ]
    normalized = StorageManager.normalize_intraday_ticks("OGDC", raw_ticks)
    assert [t["sequenceId"] for t in normalized] == [0, 1]
    assert normalized[0]["timestampUtc"] == "2026-10-30T04:15:30Z"
    assert normalized[0]["marketTimeKarachi"] == "09:15:30"
    assert normalized[0]["tradingDatePkt"] == "2026-10-30"

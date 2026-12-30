import json
import os
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest

# Ensure collector package is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.adapters.fixture_adapter import FixtureAdapter
from collector.adapters.psx_dps_adapter import PSXDPSAdapter
from collector.budget import RequestBudgetManager
from collector.cooldown import CooldownManager
from collector.probe import run_bounded_probe
from collector.quarantine import DataQualityGrade, QuarantineAuditor
from collector.vendor.psx_dps.errors import UpstreamError


def _make_isolated_managers(tmp_path):
    budget = RequestBudgetManager(
        daily_limit=250,
        state_file=str(tmp_path / "budget_state.json"),
    )
    cooldown = CooldownManager(state_file=str(tmp_path / "cooldown_state.json"))
    return budget, cooldown


def test_fixture_adapter_symbols(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    adapter = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)

    resp = adapter.get_symbols()
    assert resp.status_code == 200
    assert resp.endpoint == "symbols"
    assert resp.record_count >= 5
    assert len(resp.raw_sha256) == 64
    assert any(s["symbol"] == "OGDC" for s in resp.data)


def test_fixture_adapter_snapshot(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    adapter = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)

    resp = adapter.get_snapshot()
    assert resp.status_code == 200
    assert resp.endpoint == "snapshot"
    assert "observations" in resp.data
    assert len(resp.data["observations"]) >= 3


def test_fixture_adapter_eod(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    adapter = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)

    resp = adapter.get_eod("OGDC")
    assert resp.status_code == 200
    assert resp.endpoint == "eod/OGDC"
    # High/Low are null in eod bars, open/close/volume must exist
    for bar in resp.data:
        assert "open" in bar
        assert "close" in bar
        assert "volume" in bar


def test_adapter_capabilities_inventory(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    dps = PSXDPSAdapter(
        cache_dir=str(tmp_path / "dps_cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )
    caps = dps.describe_capabilities()

    assert caps["source_name"] == "psx-dps"
    assert caps["vendor_commit_pin"] == "02001d8b744aeabe284513cd6a9898d7f7189561"
    assert caps["vendor_license"] == "MIT"
    assert caps["rate_limits"]["min_interval_seconds"] == 1.0
    assert caps["rate_limits"]["daily_budget_24h"] == 250
    for method_name in (
        "get_symbols",
        "get_snapshot",
        "get_eod",
        "get_indices",
        "get_intraday",
        "get_historical_date",
    ):
        assert method_name in caps["endpoints"]
        assert "upstream_path" in caps["endpoints"][method_name]

    limitations_text = " ".join(caps["known_limitations"]).lower()
    assert "high/low" in limitations_text
    assert "current-session" in limitations_text
    assert "psxdata" in caps["unimplemented_sources"]
    assert "PSXpert" in caps["unimplemented_sources"]

    fixture = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)
    fixture_caps = fixture.describe_capabilities()
    assert fixture_caps["offline_only"] is True
    assert "get_symbols" in fixture_caps["endpoints"]


def test_psx_dps_adapter_detects_cached_vs_upstream_calls(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "dps_cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    sample_bars = [{"date": "2026-11-03", "open": 100.0, "close": 102.5, "volume": 5000}]

    # 1. Cache hit: transport.requests_made does not change
    adapter.client.eod = MagicMock(return_value=sample_bars)
    cached_resp = adapter.get_eod("OGDC")
    assert cached_resp.is_cached is True
    assert cached_resp.upstream_requests_delta == 0

    # 2. Actual upstream call: transport.requests_made increments
    def live_eod(_symbol):
        adapter.client.transport.requests_made += 1
        return sample_bars

    adapter.client.eod = MagicMock(side_effect=live_eod)
    live_resp = adapter.get_eod("OGDC")
    assert live_resp.is_cached is False
    assert live_resp.upstream_requests_delta == 1


def test_psx_dps_allshr_fallback_preserves_none_instead_of_zero(tmp_path):
    budget, cooldown = _make_isolated_managers(tmp_path)
    adapter = PSXDPSAdapter(
        cache_dir=str(tmp_path / "dps_cache"),
        budget_manager=budget,
        cooldown_manager=cooldown,
    )

    def fail_snapshot():
        adapter.client.transport.requests_made += 1
        raise UpstreamError("/market-watch: HTTP 404")

    def fake_allshr(_code):
        adapter.client.transport.requests_made += 1
        return [
            {
                "SYMBOL": "OGDC",
                "NAME": "Oil & Gas Development",
                "CURRENT": "125.50",
                "CHANGE": "-1.25",
                "VOLUME": "1,500",
            },
            {
                "SYMBOL": "BAD1",
                "NAME": "Broken Price Co",
                "CURRENT": "N/A",
                "CHANGE": "--",
                "VOLUME": "",
            },
            {
                "SYMBOL": "BAD2",
                "NAME": "NaN Price Co",
                "CURRENT": "nan",
                "CHANGE": None,
                "VOLUME": "N/A",
            },
        ]

    adapter.client.snapshot = MagicMock(side_effect=fail_snapshot)
    adapter.client.index_constituents = MagicMock(side_effect=fake_allshr)

    resp = adapter.get_snapshot()
    assert resp.is_cached is False
    assert resp.upstream_requests_delta == 2
    rows = {r["symbol"]: r for r in resp.data["rows"]}

    assert rows["OGDC"]["current"] == 125.5
    assert rows["OGDC"]["change"] == -1.25
    assert rows["OGDC"]["volume"] == 1500

    assert rows["BAD1"]["current"] is None
    assert rows["BAD1"]["change"] is None
    assert rows["BAD1"]["volume"] is None

    assert rows["BAD2"]["current"] is None
    assert rows["BAD2"]["change"] is None
    assert rows["BAD2"]["volume"] is None

    # Downstream quarantine must reject None prices rather than accepting 0.0
    audited = QuarantineAuditor.sanitize_and_flag(resp.data["rows"], record_type="snapshot")
    audited_by_sym = {r["symbol"]: r for r in audited}
    assert audited_by_sym["OGDC"]["is_quarantined"] is False
    assert audited_by_sym["BAD1"]["is_quarantined"] is True
    assert audited_by_sym["BAD1"]["data_grade"] == DataQualityGrade.QUARANTINE
    assert audited_by_sym["BAD2"]["is_quarantined"] is True


def test_offline_probe_isolated_from_home_budget_state(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    out_dir = tmp_path / "probe_out"
    res = run_bounded_probe(mode="offline", output_dir=str(out_dir))

    assert res["mode"] == "offline"
    assert res["adapter"] == "fixture-offline"
    assert res["requests_executed"] == 6
    assert res["actual_upstream_requests"] == 0
    assert res["cached_calls"] == 0
    assert res["fixture_calls"] == 6
    assert res["budget_used_24h"] == 6
    assert res["budget_remaining_24h"] == 244

    for call in res["calls"]:
        assert call["status"] == "SUCCESS"
        assert call["source_classification"] == "fixture-offline"
        assert call["upstream_requests_delta"] == 0
        assert call["is_cached"] is False

    # Home directory budget & cooldown files must NOT be created or mutated
    assert not (fake_home / ".psx_budget_state.json").exists()
    assert not (fake_home / ".psx_cooldown_state.json").exists()

    # CLI execution with --mode offline also preserves HOME budget state
    cli_out = tmp_path / "cli_out"
    probe_script = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "../src/collector/probe.py")
    )
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    proc = subprocess.run(
        [sys.executable, probe_script, "--mode", "offline", "--output-dir", str(cli_out)],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[PROBE COMPLETE]" in proc.stdout
    assert not (fake_home / ".psx_budget_state.json").exists()
    saved = json.loads((cli_out / "probe_result.json").read_text(encoding="utf-8"))
    assert saved["fixture_calls"] == 6
    assert saved["actual_upstream_requests"] == 0


def test_probe_distinguishes_cached_and_actual_upstream_in_live_mode(tmp_path, monkeypatch):
    fake_home = tmp_path / "home_live"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))

    fake_adapter = MagicMock()
    fake_adapter.source_name = "psx-dps"

    from collector.adapters.base import UpstreamResponse

    def _resp(endpoint, data, is_cached, delta):
        return UpstreamResponse(
            source="psx-dps",
            endpoint=endpoint,
            data=data,
            raw_sha256="a" * 64,
            record_count=1,
            duration_ms=2.5,
            is_cached=is_cached,
            upstream_requests_delta=delta,
        )

    fake_adapter.get_symbols.return_value = _resp("symbols", [{"symbol": "OGDC"}], True, 0)
    fake_adapter.get_snapshot.return_value = _resp("snapshot", {"rows": [{"symbol": "OGDC"}]}, False, 1)
    fake_adapter.get_eod.side_effect = [
        _resp("eod/OGDC", [{"date": "2026-11-03", "open": 100, "close": 101, "volume": 10}], False, 1),
        _resp("eod/ENGROH", [{"date": "2026-11-03", "open": 200, "close": 202, "volume": 20}], True, 0),
    ]
    fake_adapter.get_indices.return_value = _resp("indices", [{"Index": "KSE100"}], False, 1)
    fake_adapter.get_intraday.return_value = _resp("intraday/OGDC", [{"time": "t", "price": 101, "volume": 10}], True, 0)

    out_dir = tmp_path / "live_mock_out"
    with patch("collector.probe.PSXDPSAdapter", return_value=fake_adapter), patch("collector.probe.time.sleep"):
        res = run_bounded_probe(mode="live", output_dir=str(out_dir))

    assert res["requests_executed"] == 6
    assert res["actual_upstream_requests"] == 3
    assert res["cached_calls"] == 3
    assert res["fixture_calls"] == 0
    classifications = {c["id"]: c["source_classification"] for c in res["calls"]}
    assert classifications == {
        "symbols": "is_cached",
        "snapshot": "actual_upstream",
        "eod_ogdc": "actual_upstream",
        "eod_engro": "is_cached",
        "indices": "actual_upstream",
        "intraday_ogdc": "is_cached",
    }

import json
import math
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.quarantine import DataQualityGrade, QuarantineAuditor

FIXTURES_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../../data/fixtures")
)


def test_quarantine_rejects_negative_or_nan_prices():
    bad_bar = {
        "symbol": "OGDC",
        "open": -10.0,
        "high": None,
        "low": None,
        "close": 135.0,
        "volume": 1000,
    }
    is_valid, reason = QuarantineAuditor.audit_daily_bar(bad_bar)
    assert is_valid is False
    assert "Invalid open price" in reason


def test_quarantine_rejects_high_lower_than_low():
    bad_bar = {
        "symbol": "ENGRO",
        "open": 285.0,
        "high": 280.0,
        "low": 290.0, # low > high!
        "close": 282.0,
        "volume": 500,
    }
    is_valid, reason = QuarantineAuditor.audit_daily_bar(bad_bar)
    assert is_valid is False
    assert "High (280.0) is lower than Low (290.0)" in reason


def test_quarantine_accepts_valid_bar_with_nullable_high_low():
    valid_bar = {
        "symbol": "OGDC",
        "open": 135.0,
        "high": None, # Nullable for psx-dps eod()
        "low": None,
        "close": 136.2,
        "volume": 50000,
    }
    is_valid, reason = QuarantineAuditor.audit_daily_bar(valid_bar)
    assert is_valid is True
    assert reason is None


def test_quarantine_rejects_high_lower_than_close_or_open():
    bad_bar = {
        "symbol": "SYS",
        "open": 450.0,
        "high": 440.0, # high < open!
        "low": 430.0,
        "close": 435.0,
        "volume": 200,
    }
    is_valid, reason = QuarantineAuditor.audit_daily_bar(bad_bar)
    assert is_valid is False
    assert "High (440.0) is lower than Open (450.0)" in reason


def test_quarantine_rejects_low_higher_than_close_or_open():
    bad_bar = {
        "symbol": "SYS",
        "open": 450.0,
        "high": 460.0,
        "low": 455.0, # low > close!
        "close": 440.0,
        "volume": 200,
    }
    is_valid, reason = QuarantineAuditor.audit_daily_bar(bad_bar)
    assert is_valid is False
    assert "Low (455.0) is higher than Open" in reason or "Close" in reason


def test_quarantine_classifies_data_grades():
    complete_bar = {"symbol": "OGDC", "open": 135.0, "high": 137.0, "low": 134.0, "close": 136.0, "volume": 1000}
    intraday_bar = {"symbol": "OGDC", "open": 135.0, "high": None, "low": None, "close": 136.0, "volume": 1000}
    seed_bar = {"source": "unverified-seed", "symbol": "OGDC", "open": 135.0, "high": None, "low": None, "close": 136.0, "volume": 1000}
    bad_bar = {"symbol": "OGDC", "open": -1.0, "high": None, "low": None, "close": 136.0, "volume": 1000}

    tagged = QuarantineAuditor.sanitize_and_flag([complete_bar, intraday_bar, seed_bar, bad_bar], record_type="daily_bar")
    assert tagged[0]["data_grade"] == "GRADE_A"
    assert tagged[1]["data_grade"] == "GRADE_B"
    assert tagged[2]["data_grade"] == "GRADE_C"
    assert tagged[3]["data_grade"] == "QUARANTINE"


def test_sanitize_and_flag_tags_records():
    records = [
        {"symbol": "OGDC", "open": 135.0, "high": None, "low": None, "close": 136.0, "volume": 1000},
        {"symbol": "INVALID", "open": -5.0, "high": None, "low": None, "close": 10.0, "volume": 100},
    ]
    tagged = QuarantineAuditor.sanitize_and_flag(records, record_type="daily_bar")
    assert len(tagged) == 2
    assert tagged[0]["is_quarantined"] is False
    assert tagged[1]["is_quarantined"] is True
    assert tagged[1]["quarantine_reason"] is not None


@pytest.mark.parametrize("bad_num", [float("nan"), float("inf"), float("-inf"), True, False, 0.0, -1.0])
def test_daily_bar_rejects_nonfinite_bool_and_nonpositive_prices(bad_num):
    for field in ("open", "close"):
        bar = {"symbol": "OGDC", "open": 100.0, "high": None, "low": None, "close": 101.0, "volume": 100}
        bar[field] = bad_num
        ok, _ = QuarantineAuditor.audit_daily_bar(bar)
        assert ok is False


def test_daily_bar_rejects_bool_or_negative_volume_and_validates_single_sided_high_low():
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": None, "low": None, "close": 101.0, "volume": True}
    )[0] is False
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": None, "low": None, "close": 101.0, "volume": -1}
    )[0] is False
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": None, "low": None, "close": 101.0, "volume": 10.5}
    )[0] is False

    # Single-sided high present without low: must validate high >= max(open, close)
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": 100.5, "low": None, "close": 101.0, "volume": 100}
    )[0] is False
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": float("inf"), "low": None, "close": 101.0, "volume": 100}
    )[0] is False
    # Valid single-sided high stays GRADE_B (not GRADE_A since low is missing)
    single_high = {"symbol": "OGDC", "open": 100.0, "high": 105.0, "low": None, "close": 101.0, "volume": 100}
    tagged = QuarantineAuditor.sanitize_and_flag([single_high], record_type="daily_bar")
    assert tagged[0]["is_quarantined"] is False
    assert tagged[0]["data_grade"] == DataQualityGrade.GRADE_B

    # Single-sided low present without high: must validate low <= min(open, close)
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": None, "low": 100.5, "close": 101.0, "volume": 100}
    )[0] is False
    assert QuarantineAuditor.audit_daily_bar(
        {"symbol": "OGDC", "open": 100.0, "high": None, "low": -5.0, "close": 101.0, "volume": 100}
    )[0] is False


def test_daily_bar_validates_trading_date_and_timestamps():
    base = {"symbol": "OGDC", "open": 100.0, "high": None, "low": None, "close": 101.0, "volume": 100}
    assert QuarantineAuditor.audit_daily_bar({**base, "tradingDate": "2026-10-30", "fetchedAtUtc": "2026-10-30T16:00:00Z"})[0] is True
    assert QuarantineAuditor.audit_daily_bar({**base, "tradingDate": "2026-02-30"})[0] is False
    assert QuarantineAuditor.audit_daily_bar({**base, "tradingDate": "30-10-2026"})[0] is False
    assert QuarantineAuditor.audit_daily_bar({**base, "fetchedAtUtc": "2026-10-30"})[0] is False
    assert QuarantineAuditor.audit_daily_bar({**base, "timestamp": "not-a-date"})[0] is False


def test_snapshot_observation_rejects_nonfinite_bool_and_invalid_geometry():
    valid = {"symbol": "OGDC", "current": 135.0, "open": 134.0, "high": 136.0, "low": 133.0, "change": 1.0, "changePercent": 0.75, "volume": 500}
    assert QuarantineAuditor.audit_snapshot_observation(valid)[0] is True

    for bad in (float("nan"), float("inf"), float("-inf"), True, False):
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "current": bad})[0] is False
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "change": bad})[0] is False
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "changePercent": bad})[0] is False
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "high": bad})[0] is False
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "low": bad})[0] is False
        assert QuarantineAuditor.audit_snapshot_observation({**valid, "open": bad})[0] is False

    assert QuarantineAuditor.audit_snapshot_observation({**valid, "volume": True})[0] is False
    assert QuarantineAuditor.audit_snapshot_observation({**valid, "volume": -10})[0] is False
    assert QuarantineAuditor.audit_snapshot_observation({**valid, "high": 134.5})[0] is False  # high < current
    assert QuarantineAuditor.audit_snapshot_observation({**valid, "low": 134.5})[0] is False   # low > open (134.0)
    assert QuarantineAuditor.audit_snapshot_observation({"symbol": "OGDC", "current": 135.0, "high": 130.0, "volume": 10})[0] is False


def test_audit_index_record_supports_psx_dps_and_canonical_formats():
    # Valid psx-dps comma-formatted row with High/Low -> GRADE_A
    dps_row = {
        "Index": "KSE100",
        "Current": "166,409.25",
        "High": "167,100.50",
        "Low": "165,800.00",
        "Change": "350.25",
        "% Change": "0.21%",
        "Volume": "120,000,000",
    }
    # Auxiliary row with omitted/null High/Low -> GRADE_B
    aux_row = {
        "Index": "KMIALLSHR",
        "Current": "82,150.10",
        "High": None,
        "Low": None,
        "Change": "-120.00",
        "% Change": "-0.15%",
    }
    # Canonical row
    canon_row = {
        "code": "KSE30",
        "current": 26840.5,
        "change": 120.3,
        "changePercent": 0.45,
        "volume": 500000,
    }

    tagged = QuarantineAuditor.sanitize_and_flag([dps_row, aux_row, canon_row], record_type="index")
    assert all(not r["is_quarantined"] for r in tagged)
    assert tagged[0]["data_grade"] == DataQualityGrade.GRADE_A
    assert tagged[1]["data_grade"] == DataQualityGrade.GRADE_B
    assert tagged[2]["data_grade"] == DataQualityGrade.GRADE_B

    # Invalid index rows: missing/NaN/inf/0/negative/bool Current, negative volume, bad geometry
    invalid_rows = [
        {"Index": "KSE100", "Current": ""},
        {"Index": "KSE100", "Current": "N/A"},
        {"Index": "KSE100", "Current": "NaN"},
        {"Index": "KSE100", "Current": float("inf")},
        {"Index": "KSE100", "Current": True},
        {"Index": "KSE100", "Current": 0.0},
        {"Index": "KSE100", "Current": "85,000.00", "Volume": -5},
        {"Index": "KSE100", "Current": "85,000.00", "Volume": True},
        {"Index": "KSE100", "Current": "85,000.00", "High": "84,000.00"},
        {"Index": "KSE100", "Current": "85,000.00", "Low": "86,000.00"},
        {"Index": "KSE100", "Current": "85,000.00", "High": "86,000.00", "Low": "87,000.00"},
    ]
    for bad in invalid_rows:
        ok, reason = QuarantineAuditor.audit_index_record(bad)
        assert ok is False, f"Expected rejection for {bad}, got valid"
        assert reason is not None


def test_audit_intraday_tick_and_duplicate_sequence_preservation():
    tick1 = {
        "symbol": "OGDC",
        "sequenceId": 0,
        "timestampUtc": "2026-10-30T04:15:30Z",
        "price": 135.5,
        "volume": 500,
    }
    tick2 = {
        "symbol": "OGDC",
        "sequenceId": 1,
        "timestampUtc": "2026-10-30T04:15:30Z",
        "price": 135.5,
        "volume": 500,
    }
    tick_dup_seq = {
        "symbol": "OGDC",
        "sequenceId": 1,
        "timestampUtc": "2026-10-30T04:15:31Z",
        "price": 135.6,
        "volume": 200,
    }
    audited = QuarantineAuditor.deduplicate_and_quarantine([tick1, tick2, tick_dup_seq], record_type="intraday_tick")
    assert audited[0]["is_quarantined"] is False
    assert audited[1]["is_quarantined"] is False  # Identical price/vol with distinct sequenceId preserved!
    assert audited[2]["is_quarantined"] is True   # Duplicate (symbol, sequenceId) quarantined!
    assert "Duplicate" in audited[2]["quarantine_reason"]

    # Reject bad ticks (bool sequenceId, negative seq, non-finite price, bad timestamp)
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "sequenceId": True})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "sequenceId": -1})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "price": float("nan")})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "price": 0.0})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "volume": False})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({**tick1, "timestampUtc": "invalid"})[0] is False
    assert QuarantineAuditor.audit_intraday_tick({"symbol": "OGDC", "sequence_id": 0, "time": datetime.now(timezone.utc), "price": 135.0, "volume": 10})[0] is True


def test_deduplicate_and_quarantine_for_snapshot_index_and_daily_bar():
    # Snapshot duplicate (symbol)
    snaps = QuarantineAuditor.deduplicate_and_quarantine(
        [
            {"symbol": "OGDC", "current": -1.0, "volume": 100},  # quarantined -> shouldn't poison next valid OGDC
            {"symbol": "OGDC", "current": 135.0, "volume": 100},
            {"symbol": "ogdc ", "current": 135.5, "volume": 200},
        ],
        record_type="snapshot",
    )
    assert snaps[0]["is_quarantined"] is True
    assert snaps[1]["is_quarantined"] is False
    assert snaps[2]["is_quarantined"] is True
    assert "Duplicate" in snaps[2]["quarantine_reason"]

    # Index duplicate (code)
    idxs = QuarantineAuditor.deduplicate_and_quarantine(
        [
            {"Index": "KSE100", "Current": "166,409.25"},
            {"code": "KSE100", "current": 166410.0},
        ],
        record_type="index",
    )
    assert idxs[0]["is_quarantined"] is False
    assert idxs[1]["is_quarantined"] is True

    # Daily bar duplicate (symbol, tradingDate)
    bars = QuarantineAuditor.deduplicate_and_quarantine(
        [
            {"symbol": "OGDC", "tradingDate": "2026-10-30", "open": 135.0, "high": None, "low": None, "close": 136.0, "volume": 100},
            {"symbol": "OGDC", "tradingDate": "2026-10-31", "open": 136.0, "high": None, "low": None, "close": 137.0, "volume": 100},
            {"symbol": "OGDC", "tradingDate": "2026-10-30", "open": 135.0, "high": None, "low": None, "close": 136.5, "volume": 150},
        ],
        record_type="daily_bar",
    )
    assert bars[0]["is_quarantined"] is False
    assert bars[1]["is_quarantined"] is False
    assert bars[2]["is_quarantined"] is True


def test_golden_malformed_and_partial_fixtures():
    with open(os.path.join(FIXTURES_DIR, "malformed_comprehensive.json"), "r", encoding="utf-8") as f:
        bad = json.load(f)

    bad_bars = QuarantineAuditor.sanitize_and_flag(bad["daily_bars"], record_type="daily_bar")
    assert all(r["is_quarantined"] for r in bad_bars)

    bad_indices = QuarantineAuditor.sanitize_and_flag(bad["indices"], record_type="index")
    assert all(r["is_quarantined"] for r in bad_indices)

    bad_ticks = QuarantineAuditor.sanitize_and_flag(bad["intraday_ticks"], record_type="intraday_tick")
    assert all(r["is_quarantined"] for r in bad_ticks)

    with open(os.path.join(FIXTURES_DIR, "partial_coverage.json"), "r", encoding="utf-8") as f:
        partial = json.load(f)

    bars = QuarantineAuditor.deduplicate_and_quarantine(partial["daily_bars"], record_type="daily_bar")
    assert all(not r["is_quarantined"] and r["data_grade"] == DataQualityGrade.GRADE_B for r in bars)

    indices = QuarantineAuditor.deduplicate_and_quarantine(partial["indices"], record_type="index")
    assert indices[0]["is_quarantined"] is False and indices[0]["data_grade"] == DataQualityGrade.GRADE_A
    assert indices[1]["is_quarantined"] is False and indices[1]["data_grade"] == DataQualityGrade.GRADE_B
    assert indices[2]["is_quarantined"] is True  # duplicate KSE100

    ticks = QuarantineAuditor.deduplicate_and_quarantine(partial["intraday_ticks"], record_type="intraday_tick")
    assert all(not r["is_quarantined"] for r in ticks)

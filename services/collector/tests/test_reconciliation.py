import pytest
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.reconciliation import EODReconciler


def test_reconciliation_exact_match():
    reconciler = EODReconciler()
    official = [
        {"symbol": "OGDC", "open": 135.0, "high": 138.0, "low": 134.0, "close": 136.5, "volume": 10000},
        {"symbol": "ENGROH", "open": 280.0, "high": 285.0, "low": 279.0, "close": 283.0, "volume": 5000},
    ]
    preliminary = [
        {"symbol": "OGDC", "current": 136.5, "volume": 10000},
        {"symbol": "ENGROH", "current": 283.0, "volume": 5000},
    ]

    res = reconciler.reconcile_trading_day("2026-11-02", official, preliminary)
    assert res["totalSymbols"] == 2
    assert res["revisionsCount"] == 0
    assert res["discrepanciesCount"] == 0
    assert len(res["bars"]) == 2
    assert res["bars"][0]["revision"] == 0
    assert res["bars"][0]["isQuarantined"] is False


def test_reconciliation_detects_price_and_volume_revisions():
    reconciler = EODReconciler()
    official = [
        # Close adjusted from 136.0 (preliminary) to 136.5 (official settlement)
        {"symbol": "OGDC", "open": 135.0, "high": 138.0, "low": 134.0, "close": 136.5, "volume": 10500},
        # Volume adjusted from 4800 to 5000
        {"symbol": "ENGROH", "open": 280.0, "high": 285.0, "low": 279.0, "close": 283.0, "volume": 5000},
    ]
    preliminary = [
        {"symbol": "OGDC", "current": 136.0, "volume": 10000},
        {"symbol": "ENGROH", "current": 283.0, "volume": 4800},
    ]

    res = reconciler.reconcile_trading_day("2026-11-02", official, preliminary)
    assert res["revisionsCount"] == 2
    assert res["discrepanciesCount"] == 2

    # Check OGDC discrepancy
    ogdc_disc = next(d for d in res["discrepancies"] if d["symbol"] == "OGDC")
    assert ogdc_disc["type"] == "SETTLEMENT_PRICE_ADJUSTMENT"
    assert ogdc_disc["diff_price"] == 0.5

    # Check ENGROH discrepancy
    engro_disc = next(d for d in res["discrepancies"] if d["symbol"] == "ENGROH")
    assert engro_disc["type"] == "VOLUME_RECONCILIATION"


def test_reconciliation_quarantines_defective_bars():
    reconciler = EODReconciler()
    official = [
        # Negative close price
        {"symbol": "DEFECT1", "open": 100.0, "high": 105.0, "low": 95.0, "close": -10.0, "volume": 500},
        # High lower than Low
        {"symbol": "DEFECT2", "open": 50.0, "high": 45.0, "low": 55.0, "close": 48.0, "volume": 500},
    ]

    res = reconciler.reconcile_trading_day("2026-11-02", official)
    assert res["totalSymbols"] == 2
    assert res["quarantinedCount"] == 2
    assert res["bars"][0]["isQuarantined"] is True
    assert res["bars"][1]["isQuarantined"] is True


def test_reconciliation_preserves_nullable_high_low_without_fabrication():
    reconciler = EODReconciler()
    official = [
        {"symbol": "OGDC", "open": 135.0, "high": None, "low": None, "close": 136.2, "volume": 2450800},
    ]
    res = reconciler.reconcile_trading_day("2026-11-02", official, fetched_at_utc="2026-11-02T14:00:00Z")
    assert res["quarantinedCount"] == 0
    bar = res["bars"][0]
    assert bar["high"] is None
    assert bar["low"] is None
    assert bar["dataGrade"] == "GRADE_B"
    assert bar["isQuarantined"] is False


def test_reconciliation_quarantines_missing_boolean_and_nonfinite_prices():
    reconciler = EODReconciler()
    official = [
        {"symbol": "MISS", "open": None, "close": None, "volume": None},
        {"symbol": "BOOL", "open": True, "close": 100.0, "volume": 10},
        {"symbol": "STRBAD", "open": "bad", "close": 100.0, "volume": 10},
        {"symbol": "NAN", "open": float("nan"), "close": 100.0, "volume": 10},
    ]
    res = reconciler.reconcile_trading_day("2026-11-02", official, fetched_at_utc="2026-11-02T14:00:00Z")
    assert res["totalSymbols"] == 4
    assert res["quarantinedCount"] == 4
    assert all(b["isQuarantined"] is True for b in res["bars"])
    assert all(b["dataGrade"] == "QUARANTINE" for b in res["bars"])
    miss = next(b for b in res["bars"] if b["symbol"] == "MISS")
    assert miss["open"] is None
    assert miss["close"] is None
    assert miss["volume"] is None


def test_reconciliation_retains_revision_history_and_skips_invalid_preliminary():
    reconciler = EODReconciler()
    previous = [
        {"symbol": "OGDC", "open": 135.0, "high": 137.0, "low": 134.0, "close": 136.0, "volume": 10000, "revision": 0},
    ]
    official = [
        {"symbol": "OGDC", "open": 135.0, "high": 138.0, "low": 134.0, "close": 136.5, "volume": 10500},
        {"symbol": "ENGROH", "open": 280.0, "high": 285.0, "low": 279.0, "close": 283.0, "volume": 5000},
    ]
    prelim = [
        {"symbol": "ENGROH", "current": "invalid", "volume": None},
    ]
    res = reconciler.reconcile_trading_day(
        "2026-11-02",
        official,
        preliminary_snapshots=prelim,
        previous_bars=previous,
        fetched_at_utc="2026-11-02T14:00:00Z",
    )
    assert res["revisionsCount"] == 1
    assert res["discrepanciesCount"] == 0
    ogdc = next(b for b in res["bars"] if b["symbol"] == "OGDC")
    engroh = next(b for b in res["bars"] if b["symbol"] == "ENGROH")
    assert ogdc["revision"] == 1
    assert engroh["revision"] == 0
    assert len(res["revisionHistory"]) == 1
    assert res["revisionHistory"][0]["previousBar"]["close"] == 136.0
    assert res["revisionHistory"][0]["supersededRevision"] == 0
    assert res["revisionHistory"][0]["newRevision"] == 1


def test_reconciliation_payload_hash_is_deterministic_across_timestamps():
    reconciler = EODReconciler()
    official = [
        {"symbol": "OGDC", "open": 135.0, "high": 138.0, "low": 134.0, "close": 136.5, "volume": 10000},
    ]
    res1 = reconciler.reconcile_trading_day("2026-11-02", official, fetched_at_utc="2026-11-02T14:00:00Z")
    res2 = reconciler.reconcile_trading_day("2026-11-02", official, fetched_at_utc="2026-11-02T18:30:00Z")
    assert res1["payloadSha256"] == res2["payloadSha256"]
    assert res1["bars"][0]["hash"] == res2["bars"][0]["hash"]


def test_reconciliation_quarantines_invalid_trading_date():
    reconciler = EODReconciler()
    official = [
        {"symbol": "OGDC", "open": 135.0, "high": 138.0, "low": 134.0, "close": 136.5, "volume": 10000},
    ]
    res = reconciler.reconcile_trading_day("not-a-date", official, fetched_at_utc="2026-11-02T14:00:00Z")
    assert res["quarantinedCount"] == 1
    assert res["bars"][0]["isQuarantined"] is True
    assert "tradingDate" in res["bars"][0]["quarantineReason"]

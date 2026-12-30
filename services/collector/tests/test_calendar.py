from datetime import date, datetime, timezone
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.calendar import (
    MarketCalendar,
    PKT_ZONE,
    PSX_HOLIDAYS_2026,
    classify_session_response,
    evaluate_timestamp_validity,
    label_intraday_response,
    load_calendar_overrides,
    to_pkt,
    trading_date_pkt,
)


def test_market_calendar_karachi_timezone():
    now = MarketCalendar.now_pkt()
    assert now.tzinfo is not None
    assert str(now.tzinfo) == "Asia/Karachi"


def test_regular_session_monday():
    # Monday 2026-11-02 at 11:30 AM PKT -> Regular Session Open
    dt = datetime(2026, 11, 2, 11, 30, tzinfo=PKT_ZONE)
    session, is_open = MarketCalendar.get_market_session(dt)
    assert session == "REGULAR_SESSION"
    assert is_open is True

    should_run, reason = MarketCalendar.should_scheduled_collector_run(dt)
    assert should_run is True
    assert "Market active" in reason


def test_pre_open_and_post_close_weekday():
    # Monday 08:30 AM PKT -> Pre-open
    dt_pre = datetime(2026, 11, 2, 8, 30, tzinfo=PKT_ZONE)
    session, is_open = MarketCalendar.get_market_session(dt_pre)
    assert session == "PRE_OPEN"
    assert is_open is False
    should_run, _ = MarketCalendar.should_scheduled_collector_run(dt_pre)
    assert should_run is False

    # Monday 16:00 PKT -> Post-close (within EOD reconciliation window 15:30-18:00)
    dt_post = datetime(2026, 11, 2, 16, 0, tzinfo=PKT_ZONE)
    session, is_open = MarketCalendar.get_market_session(dt_post)
    assert session == "POST_CLOSE"
    assert is_open is False
    should_run, reason = MarketCalendar.should_scheduled_collector_run(dt_post)
    assert should_run is True
    assert "EOD reconciliation window" in reason

    # Monday 21:00 PKT -> Closed (past EOD reconciliation window)
    dt_night = datetime(2026, 11, 2, 21, 0, tzinfo=PKT_ZONE)
    should_run_night, reason_night = MarketCalendar.should_scheduled_collector_run(dt_night)
    assert should_run_night is False
    assert "Market closed" in reason_night


def test_friday_split_sessions_and_post_close_window():
    # Friday 2026-11-06 boundaries in PKT
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 9, 14, tzinfo=PKT_ZONE)) == ("PRE_OPEN", False)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 9, 15, tzinfo=PKT_ZONE)) == ("FRIDAY_SESSION_1", True)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 12, 0, tzinfo=PKT_ZONE)) == ("FRIDAY_SESSION_1", True)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 13, 0, tzinfo=PKT_ZONE)) == ("FRIDAY_PRAYER_BREAK", False)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 14, 29, tzinfo=PKT_ZONE)) == ("FRIDAY_PRAYER_BREAK", False)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 14, 30, tzinfo=PKT_ZONE)) == ("FRIDAY_SESSION_2", True)
    assert MarketCalendar.get_market_session(datetime(2026, 11, 6, 16, 30, tzinfo=PKT_ZONE)) == ("FRIDAY_SESSION_2", True)

    # Friday EOD reconciliation window: 16:30 - 19:00 PKT
    dt_fri_eod = datetime(2026, 11, 6, 18, 45, tzinfo=PKT_ZONE)
    assert MarketCalendar.get_market_session(dt_fri_eod) == ("POST_CLOSE", False)
    should_run, reason = MarketCalendar.should_scheduled_collector_run(dt_fri_eod)
    assert should_run is True
    assert "EOD reconciliation window" in reason

    dt_fri_late = datetime(2026, 11, 6, 19, 1, tzinfo=PKT_ZONE)
    should_run_late, _ = MarketCalendar.should_scheduled_collector_run(dt_fri_late)
    assert should_run_late is False


def test_weekend_detection():
    # Saturday 2026-11-07
    dt_sat = datetime(2026, 11, 7, 12, 0, tzinfo=PKT_ZONE)
    session, is_open = MarketCalendar.get_market_session(dt_sat)
    assert session == "CLOSED_WEEKEND"
    assert is_open is False
    should_run, _ = MarketCalendar.should_scheduled_collector_run(dt_sat)
    assert should_run is False


def test_holiday_detection():
    # Kashmir Day 2026-02-05
    assert "2026-02-05" in PSX_HOLIDAYS_2026
    dt_hol = datetime(2026, 2, 5, 11, 0, tzinfo=PKT_ZONE)
    session, is_open = MarketCalendar.get_market_session(dt_hol)
    assert session == "CLOSED_HOLIDAY"
    assert is_open is False
    should_run, _ = MarketCalendar.should_scheduled_collector_run(dt_hol)
    assert should_run is False


def test_utc_to_pkt_conversion_and_date_boundary_crossing():
    # 2026-11-02 18:59:59 UTC == 2026-11-02 23:59:59 PKT
    before_midnight = datetime(2026, 11, 2, 18, 59, 59, tzinfo=timezone.utc)
    assert trading_date_pkt(before_midnight) == "2026-11-02"

    # 2026-11-02 19:00:00 UTC == 2026-11-03 00:00:00 PKT (next Karachi trading date)
    exact_midnight = datetime(2026, 11, 2, 19, 0, 0, tzinfo=timezone.utc)
    assert trading_date_pkt(exact_midnight) == "2026-11-03"

    # 2026-11-02 20:30:00 UTC == 2026-11-03 01:30:00 PKT
    late_utc = datetime(2026, 11, 2, 20, 30, 0, tzinfo=timezone.utc)
    pkt_dt = to_pkt(late_utc)
    assert str(pkt_dt.tzinfo) == "Asia/Karachi"
    assert pkt_dt.date() == date(2026, 11, 3)
    assert pkt_dt.hour == 1 and pkt_dt.minute == 30
    assert MarketCalendar.trading_date_pkt(late_utc) == "2026-11-03"

    # Sunday 2026-11-01 20:00:00 UTC == Monday 2026-11-02 01:00:00 PKT -> PRE_OPEN, not weekend
    sun_utc_mon_pkt = datetime(2026, 11, 1, 20, 0, 0, tzinfo=timezone.utc)
    assert MarketCalendar.get_market_session(sun_utc_mon_pkt) == ("PRE_OPEN", False)

    # Naive datetimes rejected unless assume_utc=True is explicit
    naive_dt = datetime(2026, 11, 2, 20, 0, 0)
    with pytest.raises(ValueError, match="Naive datetime"):
        to_pkt(naive_dt)
    with pytest.raises(ValueError, match="Naive datetime"):
        trading_date_pkt(naive_dt)
    assert trading_date_pkt(naive_dt, assume_utc=True) == "2026-11-03"

    with pytest.raises(TypeError):
        to_pkt("2026-11-02T20:00:00Z")  # type: ignore[arg-type]


def test_dynamic_holiday_additions_and_removals_via_dict_and_env(monkeypatch, tmp_path):
    # Add emergency/lunar holiday and remove estimated holiday 2026-03-20
    overrides = {
        "add_holidays": {"2026-11-03": "Emergency Bank/Market Holiday"},
        "remove_holidays": ["2026-03-20"],
    }

    dt_added = datetime(2026, 11, 3, 11, 0, tzinfo=PKT_ZONE)
    assert MarketCalendar.is_holiday(date(2026, 11, 3), overrides=overrides) is True
    assert MarketCalendar.get_market_session(dt_added, overrides=overrides) == ("CLOSED_HOLIDAY", False)
    meta_added = MarketCalendar.get_session_metadata(dt_added, overrides=overrides)
    assert meta_added["override_applied"] is True
    assert meta_added["override_details"]["holiday_added"] is True
    assert meta_added["override_details"]["holiday_reason"] == "Emergency Bank/Market Holiday"

    dt_removed = datetime(2026, 3, 20, 10, 0, tzinfo=PKT_ZONE)  # Friday
    assert MarketCalendar.is_holiday(date(2026, 3, 20), overrides=overrides) is False
    assert MarketCalendar.get_market_session(dt_removed, overrides=overrides) == ("FRIDAY_SESSION_1", True)
    meta_removed = MarketCalendar.get_session_metadata(dt_removed, overrides=overrides)
    assert meta_removed["override_applied"] is True
    assert meta_removed["override_details"]["holiday_removed"] is True

    # Environment variable PSX_CALENDAR_OVERRIDES_JSON
    monkeypatch.setenv(
        "PSX_CALENDAR_OVERRIDES_JSON",
        json.dumps({"add_holidays": ["2026-11-04"], "remove_holidays": ["2026-03-20"]}),
    )
    assert MarketCalendar.is_holiday(date(2026, 11, 4)) is True
    assert MarketCalendar.is_holiday(date(2026, 3, 20)) is False
    monkeypatch.delenv("PSX_CALENDAR_OVERRIDES_JSON")

    # Environment variable PSX_CALENDAR_OVERRIDES_FILE
    override_file = tmp_path / "calendar_overrides.json"
    override_file.write_text(json.dumps({"add_holidays": ["2026-11-05"]}), encoding="utf-8")
    monkeypatch.setenv("PSX_CALENDAR_OVERRIDES_FILE", str(override_file))
    assert MarketCalendar.is_holiday(date(2026, 11, 5)) is True

    # Overlap between add and remove must fail loudly
    with pytest.raises(ValueError, match="Conflicting holiday override"):
        load_calendar_overrides({"add_holidays": ["2026-11-03"], "remove_holidays": ["2026-11-03"]})


def test_ramadan_schedule_overrides_mon_thu_and_friday_and_eod():
    overrides = {
        "ramadan_windows": [
            {
                "start": "2026-02-19",
                "end": "2026-03-19",
                "label": "Ramadan 1447H",
            }
        ]
    }

    # Thursday 2026-02-19 (inside Ramadan): Mon-Thu default 09:00-13:30, EOD 13:30-16:00
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 19, 9, 5, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("REGULAR_SESSION", True)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 19, 13, 30, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("REGULAR_SESSION", True)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 19, 13, 45, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("POST_CLOSE", False)

    # EOD window inside Ramadan Mon-Thu: 13:30 - 16:00 PKT
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 19, 15, 45, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is True
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 19, 16, 5, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is False

    meta_ramadan = MarketCalendar.get_session_metadata(
        datetime(2026, 2, 19, 10, 0, tzinfo=PKT_ZONE), overrides=overrides
    )
    assert meta_ramadan["is_ramadan"] is True
    assert meta_ramadan["override_applied"] is True
    assert meta_ramadan["schedule"]["mon_thu"] == ["09:00", "13:30"]
    assert meta_ramadan["schedule"]["eod_mon_thu_end"] == "16:00"

    # Friday 2026-02-20 (inside Ramadan): S1 09:00-12:00, Break 12:00-14:00, S2 14:00-15:00, EOD 15:00-17:30
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 20, 9, 5, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("FRIDAY_SESSION_1", True)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 20, 12, 30, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("FRIDAY_PRAYER_BREAK", False)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 20, 14, 0, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("FRIDAY_SESSION_2", True)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 20, 15, 1, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("POST_CLOSE", False)
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 20, 17, 15, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is True
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 20, 17, 35, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is False

    # Outside Ramadan window -> normal Mon-Thu 09:15-15:30 and Friday 09:15-12:00 / 14:30-16:30 intact
    outside_mon = datetime(2026, 2, 16, 14, 30, tzinfo=PKT_ZONE)
    assert MarketCalendar.get_market_session(outside_mon, overrides=overrides) == ("REGULAR_SESSION", True)
    meta_outside = MarketCalendar.get_session_metadata(outside_mon, overrides=overrides)
    assert meta_outside["is_ramadan"] is False
    assert meta_outside["override_applied"] is False


def test_custom_ramadan_hours_override():
    overrides = {
        "ramadan_windows": [
            {
                "start": "2026-02-19",
                "end": "2026-03-19",
                "mon_thu": ["09:30", "14:00"],
                "friday_session_1": ["09:30", "12:00"],
                "friday_session_2": ["14:00", "15:30"],
                "eod_grace_minutes": 90,
            }
        ]
    }
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 19, 9, 20, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("PRE_OPEN", False)
    assert MarketCalendar.get_market_session(
        datetime(2026, 2, 19, 13, 50, tzinfo=PKT_ZONE), overrides=overrides
    ) == ("REGULAR_SESSION", True)
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 19, 15, 15, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is True
    assert MarketCalendar.should_scheduled_collector_run(
        datetime(2026, 2, 19, 15, 35, tzinfo=PKT_ZONE), overrides=overrides
    )[0] is False


def test_evaluate_timestamp_validity_cases():
    now_utc = "2026-11-02T07:00:00Z"

    # 1. Valid & fresh
    res_valid = evaluate_timestamp_validity(
        fetched_at_utc="2026-11-02T06:55:00Z",
        source_timestamp="2026-11-02T06:50:00Z",
        now_utc=now_utc,
        record_count=500,
    )
    assert res_valid["status"] == "VALID_FRESH"
    assert res_valid["is_valid_timestamp"] is True
    assert res_valid["is_fresh"] is True
    assert res_valid["is_stale"] is False
    assert res_valid["age_seconds"] == pytest.approx(600.0)
    assert res_valid["trading_date_pkt"] == "2026-11-02"

    # 2. Stale source timestamp (> 7200s)
    res_stale = evaluate_timestamp_validity(
        fetched_at_utc="2026-11-02T06:55:00Z",
        source_timestamp="2026-11-02T04:00:00Z",
        now_utc=now_utc,
        stale_after_seconds=7200,
        record_count=500,
    )
    assert res_stale["status"] == "STALE"
    assert res_stale["is_valid_timestamp"] is True
    assert res_stale["is_fresh"] is False
    assert res_stale["is_stale"] is True

    # 3. Future fetched_at_utc beyond skew
    res_future_fetch = evaluate_timestamp_validity(
        fetched_at_utc="2026-11-02T07:02:00Z",
        now_utc=now_utc,
        max_future_skew_seconds=60,
    )
    assert res_future_fetch["status"] == "FUTURE_TIMESTAMP"
    assert res_future_fetch["is_valid_timestamp"] is False

    # 4. source_timestamp > fetched_at_utc + skew
    res_future_source = evaluate_timestamp_validity(
        fetched_at_utc="2026-11-02T06:50:00Z",
        source_timestamp="2026-11-02T06:52:00Z",
        now_utc=now_utc,
        max_future_skew_seconds=60,
    )
    assert res_future_source["status"] == "FUTURE_TIMESTAMP"
    assert res_future_source["is_valid_timestamp"] is False

    # 5. Invalid / naive / bare date timestamps
    for bad_ts in ("not-a-timestamp", "2026-11-02", "2026-11-02T06:55:00", "", None):
        res_bad = evaluate_timestamp_validity(fetched_at_utc=bad_ts, now_utc=now_utc)  # type: ignore[arg-type]
        assert res_bad["status"] == "INVALID_TIMESTAMP"
        assert res_bad["is_valid_timestamp"] is False

    # 6. No data with valid timestamps
    res_nodata = evaluate_timestamp_validity(
        fetched_at_utc="2026-11-02T06:55:00Z",
        now_utc=now_utc,
        record_count=0,
    )
    assert res_nodata["status"] == "NO_DATA"
    assert res_nodata["is_valid_timestamp"] is True
    assert res_nodata["is_fresh"] is False


def test_classify_session_response_and_off_session_intraday_labeling():
    # 1. Active regular session (Monday 2026-11-02 11:30 PKT == 06:30 UTC) -> LIVE_SESSION_DATA
    live = label_intraday_response(
        dt_utc="2026-11-02T06:30:00Z",
        source_timestamp="2026-11-02T06:29:00Z",
        record_count=1891,
    )
    assert live["classification"] == "LIVE_SESSION_DATA"
    assert live["is_market_open"] is True
    assert live["is_live_session_data"] is True
    assert live["is_off_session_data"] is False

    # 2. Off-session intraday response with rows (Monday 23:43 PKT == 18:43 UTC, prior close 10:30 UTC)
    off_night = label_intraday_response(
        dt_utc="2026-11-02T18:43:56Z",
        source_timestamp="2026-11-02T10:30:00Z",
        record_count=1891,
    )
    assert off_night["classification"] == "OFF_SESSION_PRIOR_DATA"
    assert off_night["is_market_open"] is False
    assert off_night["is_live_session_data"] is False
    assert off_night["is_off_session_data"] is True
    assert off_night["trading_date_pkt"] == "2026-11-02"
    assert "not live active-session" in off_night["provenance_label"]

    # 3. Friday prayer break with rows -> OFF_SESSION_PRIOR_DATA
    off_break = classify_session_response(
        dt_utc="2026-11-06T08:00:00Z",  # 13:00 PKT
        source_timestamp="2026-11-06T07:00:00Z",  # 12:00 PKT
        record_count=450,
    )
    assert off_break["classification"] == "OFF_SESSION_PRIOR_DATA"
    assert off_break["session"] == "FRIDAY_PRAYER_BREAK"
    assert off_break["is_live_session_data"] is False

    # 4. Weekend / holiday with rows -> OFF_SESSION_PRIOR_DATA
    off_weekend = classify_session_response(
        dt_utc="2026-11-07T07:00:00Z",  # Saturday 12:00 PKT
        record_count=500,
    )
    assert off_weekend["classification"] == "OFF_SESSION_PRIOR_DATA"
    assert off_weekend["session"] == "CLOSED_WEEKEND"

    off_holiday = classify_session_response(
        dt_utc="2026-02-05T06:00:00Z",  # Kashmir Day 11:00 PKT
        record_count=500,
    )
    assert off_holiday["classification"] == "OFF_SESSION_PRIOR_DATA"
    assert off_holiday["session"] == "CLOSED_HOLIDAY"

    # 5. Market closed & 0 rows -> NO_DATA_MARKET_CLOSED
    no_data_closed = classify_session_response(
        dt_utc="2026-11-07T07:00:00Z",
        record_count=0,
    )
    assert no_data_closed["classification"] == "NO_DATA_MARKET_CLOSED"
    assert no_data_closed["is_live_session_data"] is False

    # 6. Market open & 0 rows -> NO_DATA_MARKET_OPEN
    no_data_open = classify_session_response(
        dt_utc="2026-11-02T06:30:00Z",
        record_count=0,
    )
    assert no_data_open["classification"] == "NO_DATA_MARKET_OPEN"
    assert no_data_open["is_live_session_data"] is False

    # 7. Market open & stale source timestamp -> STALE_DATA
    stale_open = classify_session_response(
        dt_utc="2026-11-02T08:30:00Z",  # 13:30 PKT
        source_timestamp="2026-11-02T05:00:00Z",  # 10:00 PKT (3.5h old)
        record_count=500,
        stale_after_seconds=7200,
    )
    assert stale_open["classification"] == "STALE_DATA"
    assert stale_open["is_stale"] is True
    assert stale_open["is_live_session_data"] is False

    # 8. Ramadan override changes 14:00 PKT (09:00 UTC) on Monday from LIVE to OFF_SESSION_PRIOR_DATA
    ramadan_overrides = {"ramadan_windows": [("2026-02-19", "2026-03-19")]}
    ramadan_post_close = label_intraday_response(
        dt_utc="2026-02-23T09:00:00Z",  # Mon 14:00 PKT
        source_timestamp="2026-02-23T08:30:00Z",  # 13:30 PKT
        record_count=300,
        overrides=ramadan_overrides,
    )
    assert ramadan_post_close["classification"] == "OFF_SESSION_PRIOR_DATA"
    assert ramadan_post_close["session"] == "POST_CLOSE"
    assert ramadan_post_close["is_ramadan"] is True
    assert ramadan_post_close["override_applied"] is True

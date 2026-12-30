"""
PSX Trading Calendar, Override Manager, Timestamp Validator, and Session Labeling.
All market hours are evaluated in Asia/Karachi (PKT, UTC+5).

Default Regular Sessions:
  - Monday to Thursday: 09:15 - 15:30 PKT (EOD reconciliation: 15:30 - 18:00 PKT)
Friday Sessions (Split):
  - Session 1: 09:15 - 12:00 PKT
  - Prayer Break: 12:00 - 14:30 PKT
  - Session 2: 14:30 - 16:30 PKT (EOD reconciliation: 16:30 - 19:00 PKT)

Data-driven holiday and Ramadan schedule overrides may be supplied via an explicit
`overrides` dict or environment variables `PSX_CALENDAR_OVERRIDES_JSON` /
`PSX_CALENDAR_OVERRIDES_FILE` without hardcoding stale lunar overrides.
"""

from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union
import zoneinfo

PKT_ZONE = zoneinfo.ZoneInfo("Asia/Karachi")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DEFAULT_EOD_GRACE_MINUTES = 150  # 2h 30m post-close reconciliation window

_DEFAULT_SCHEDULE = {
    "mon_thu": (time(9, 15), time(15, 30)),
    "friday_session_1": (time(9, 15), time(12, 0)),
    "friday_session_2": (time(14, 30), time(16, 30)),
    "eod_grace_minutes": _DEFAULT_EOD_GRACE_MINUTES,
}

_DEFAULT_RAMADAN_SCHEDULE = {
    "mon_thu": (time(9, 0), time(13, 30)),
    "friday_session_1": (time(9, 0), time(12, 0)),
    "friday_session_2": (time(14, 0), time(15, 0)),
    "eod_grace_minutes": _DEFAULT_EOD_GRACE_MINUTES,
}

# Standard Pakistan Public & Market Holidays (YYYY-MM-DD)
PSX_HOLIDAYS_2026 = {
    "2026-02-05",  # Kashmir Day
    "2026-03-20",  # Eid-ul-Fitr (Estimated)
    "2026-03-21",  # Eid-ul-Fitr Day 2
    "2026-03-22",  # Eid-ul-Fitr Day 3
    "2026-03-23",  # Pakistan Day
    "2026-05-01",  # Labour Day
    "2026-05-27",  # Eid-ul-Adha (Estimated)
    "2026-05-28",  # Eid-ul-Adha Day 2
    "2026-06-25",  # Ashura (9th Muharram)
    "2026-06-26",  # Ashura (10th Muharram)
    "2026-08-14",  # Independence Day
    "2026-08-26",  # Eid Milad-un-Nabi
    "2026-11-09",  # Iqbal Day
    "2026-12-25",  # Quaid-e-Azam Day / Christmas
}


def _is_aware_datetime(dt: datetime) -> bool:
    return dt.tzinfo is not None and dt.utcoffset() is not None


def to_pkt(dt: datetime, assume_utc: bool = False) -> datetime:
    """
    Convert a datetime to Asia/Karachi (PKT).
    Rejects naive datetimes unless `assume_utc=True` is explicitly provided.
    """
    if not isinstance(dt, datetime):
        raise TypeError(f"Expected datetime, got {type(dt).__name__}")
    if not _is_aware_datetime(dt):
        if not assume_utc:
            raise ValueError(
                "Naive datetime is not allowed; pass a timezone-aware datetime or set assume_utc=True."
            )
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(PKT_ZONE)


def trading_date_pkt(dt: Optional[datetime] = None, assume_utc: bool = False) -> str:
    """
    Return the canonical PSX trading date (`YYYY-MM-DD`) in `Asia/Karachi`.
    For example, `2026-11-02T20:00:00Z` resolves to `2026-11-03` PKT.
    """
    pkt_dt = MarketCalendar.now_pkt() if dt is None else to_pkt(dt, assume_utc=assume_utc)
    return pkt_dt.date().isoformat()


def _parse_strict_date(value: Any, field_name: str = "date") -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError(f"Invalid {field_name} {value!r}; expected YYYY-MM-DD.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid calendar {field_name} {value!r}: {exc}") from exc


def _parse_hhmm(value: Any, field_name: str = "time") -> time:
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if not isinstance(value, str):
        raise ValueError(f"Invalid {field_name} {value!r}; expected HH:MM or HH:MM:SS.")
    text = value.strip()
    if not re.match(r"^\d{2}:\d{2}(:\d{2})?$", text):
        raise ValueError(f"Invalid {field_name} {value!r}; expected HH:MM or HH:MM:SS.")
    try:
        return time.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"Invalid {field_name} {value!r}: {exc}") from exc


def _parse_session_pair(
    raw: Any,
    default_pair: Tuple[time, time],
    field_name: str,
) -> Tuple[time, time]:
    if raw is None:
        return default_pair
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        start_t = _parse_hhmm(raw[0], f"{field_name}[0]")
        end_t = _parse_hhmm(raw[1], f"{field_name}[1]")
    elif isinstance(raw, dict):
        start_raw = raw.get("open", raw.get("start"))
        end_raw = raw.get("close", raw.get("end"))
        start_t = _parse_hhmm(start_raw, f"{field_name}.open")
        end_t = _parse_hhmm(end_raw, f"{field_name}.close")
    else:
        raise ValueError(f"Invalid session pair for {field_name}: {raw!r}")

    if start_t >= end_t:
        raise ValueError(f"Session start must precede end for {field_name}: {start_t} >= {end_t}")
    return start_t, end_t


def _add_minutes_same_day(base_t: time, minutes: int) -> time:
    if minutes < 0:
        raise ValueError(f"Minutes must be non-negative, got {minutes}")
    combined = datetime.combine(date(2000, 1, 1), base_t) + timedelta(minutes=minutes)
    if combined.date() > date(2000, 1, 1):
        return time(23, 59, 59)
    return combined.time()


def _normalize_holiday_additions(raw: Any) -> Dict[str, str]:
    if raw is None:
        return {}
    out: Dict[str, str] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            d_iso = _parse_strict_date(k, "add_holidays key").isoformat()
            out[d_iso] = str(v) if v is not None else "Override holiday"
        return out
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            d_iso = _parse_strict_date(item, "add_holidays item").isoformat()
            out[d_iso] = "Override holiday"
        return out
    raise ValueError(f"add_holidays must be a list or dict, got {type(raw).__name__}")


def _normalize_holiday_removals(raw: Any) -> Set[str]:
    if raw is None:
        return set()
    if not isinstance(raw, (list, tuple, set)):
        raise ValueError(f"remove_holidays must be a list or set, got {type(raw).__name__}")
    return {_parse_strict_date(item, "remove_holidays item").isoformat() for item in raw}


def _normalize_ramadan_windows(raw: Any) -> List[Dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"ramadan_windows must be a list, got {type(raw).__name__}")

    windows: List[Dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if isinstance(entry, (list, tuple)) and len(entry) == 2:
            start_d = _parse_strict_date(entry[0], f"ramadan_windows[{idx}][0]")
            end_d = _parse_strict_date(entry[1], f"ramadan_windows[{idx}][1]")
            cfg: Dict[str, Any] = {}
        elif isinstance(entry, dict):
            start_d = _parse_strict_date(
                entry.get("start", entry.get("start_date")),
                f"ramadan_windows[{idx}].start",
            )
            end_d = _parse_strict_date(
                entry.get("end", entry.get("end_date")),
                f"ramadan_windows[{idx}].end",
            )
            cfg = entry
        else:
            raise ValueError(f"Invalid ramadan_windows[{idx}] entry: {entry!r}")

        if start_d > end_d:
            raise ValueError(
                f"ramadan_windows[{idx}] start date {start_d} must be <= end date {end_d}"
            )

        mon_thu = _parse_session_pair(
            cfg.get("mon_thu"),
            _DEFAULT_RAMADAN_SCHEDULE["mon_thu"],
            f"ramadan_windows[{idx}].mon_thu",
        )
        fri_s1 = _parse_session_pair(
            cfg.get("friday_session_1"),
            _DEFAULT_RAMADAN_SCHEDULE["friday_session_1"],
            f"ramadan_windows[{idx}].friday_session_1",
        )
        fri_s2 = _parse_session_pair(
            cfg.get("friday_session_2"),
            _DEFAULT_RAMADAN_SCHEDULE["friday_session_2"],
            f"ramadan_windows[{idx}].friday_session_2",
        )
        if fri_s1[1] > fri_s2[0]:
            raise ValueError(
                f"ramadan_windows[{idx}] Friday session 1 end ({fri_s1[1]}) "
                f"must be <= session 2 start ({fri_s2[0]})"
            )

        grace_raw = cfg.get("eod_grace_minutes", _DEFAULT_RAMADAN_SCHEDULE["eod_grace_minutes"])
        if isinstance(grace_raw, bool) or not isinstance(grace_raw, int) or grace_raw < 0:
            raise ValueError(f"ramadan_windows[{idx}].eod_grace_minutes must be non-negative int")

        eod_mon_thu_end = (
            _parse_hhmm(cfg["eod_mon_thu_end"], f"ramadan_windows[{idx}].eod_mon_thu_end")
            if cfg.get("eod_mon_thu_end") is not None
            else _add_minutes_same_day(mon_thu[1], grace_raw)
        )
        eod_friday_end = (
            _parse_hhmm(cfg["eod_friday_end"], f"ramadan_windows[{idx}].eod_friday_end")
            if cfg.get("eod_friday_end") is not None
            else _add_minutes_same_day(fri_s2[1], grace_raw)
        )

        if eod_mon_thu_end < mon_thu[1] or eod_friday_end < fri_s2[1]:
            raise ValueError(f"ramadan_windows[{idx}] EOD window end must be >= session close")

        windows.append({
            "start": start_d,
            "end": end_d,
            "label": str(cfg.get("label") or "Ramadan"),
            "mon_thu": mon_thu,
            "friday_session_1": fri_s1,
            "friday_session_2": fri_s2,
            "eod_grace_minutes": grace_raw,
            "eod_mon_thu_end": eod_mon_thu_end,
            "eod_friday_end": eod_friday_end,
        })

    return windows


def _read_env_override_dict() -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    file_path = os.environ.get("PSX_CALENDAR_OVERRIDES_FILE", "").strip()
    if file_path:
        try:
            with open(file_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
        except Exception as exc:
            raise ValueError(
                f"Failed to load PSX_CALENDAR_OVERRIDES_FILE ({file_path}): {exc}"
            ) from exc
        if not isinstance(loaded, dict):
            raise ValueError("PSX_CALENDAR_OVERRIDES_FILE must contain a JSON object.")
        merged.update(loaded)

    raw_json = os.environ.get("PSX_CALENDAR_OVERRIDES_JSON", "").strip()
    if raw_json:
        try:
            loaded_json = json.loads(raw_json)
        except Exception as exc:
            raise ValueError(f"Invalid PSX_CALENDAR_OVERRIDES_JSON: {exc}") from exc
        if not isinstance(loaded_json, dict):
            raise ValueError("PSX_CALENDAR_OVERRIDES_JSON must decode to a JSON object.")
        merged.update(loaded_json)

    return merged


def load_calendar_overrides(overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Normalize calendar overrides from an explicit dictionary or environment variables
    (`PSX_CALENDAR_OVERRIDES_FILE` / `PSX_CALENDAR_OVERRIDES_JSON`).
    """
    if overrides is None:
        raw = _read_env_override_dict()
    else:
        if not isinstance(overrides, dict):
            raise ValueError(f"overrides must be a dict, got {type(overrides).__name__}")
        raw = overrides

    add_raw = raw.get("add_holidays", raw.get("holidays_add", raw.get("extra_holidays")))
    remove_raw = raw.get("remove_holidays", raw.get("holidays_remove"))
    ramadan_raw = raw.get("ramadan_windows", raw.get("ramadan"))

    add_holidays = _normalize_holiday_additions(add_raw)
    remove_holidays = _normalize_holiday_removals(remove_raw)

    overlap = set(add_holidays.keys()) & remove_holidays
    if overlap:
        raise ValueError(f"Conflicting holiday override dates in add and remove: {sorted(overlap)}")

    ramadan_windows = _normalize_ramadan_windows(ramadan_raw)

    return {
        "add_holidays": add_holidays,
        "remove_holidays": remove_holidays,
        "ramadan_windows": ramadan_windows,
    }


def _resolve_day_context(cur_date: date, norm_overrides: Dict[str, Any]) -> Dict[str, Any]:
    date_iso = cur_date.isoformat()
    in_base = date_iso in PSX_HOLIDAYS_2026
    holiday_added = date_iso in norm_overrides["add_holidays"]
    holiday_removed = in_base and (date_iso in norm_overrides["remove_holidays"])
    is_holiday = (in_base and not holiday_removed) or holiday_added

    matching_ramadan = None
    for win in norm_overrides["ramadan_windows"]:
        if win["start"] <= cur_date <= win["end"]:
            matching_ramadan = win

    is_ramadan = matching_ramadan is not None
    if matching_ramadan is not None:
        mon_thu = matching_ramadan["mon_thu"]
        fri_s1 = matching_ramadan["friday_session_1"]
        fri_s2 = matching_ramadan["friday_session_2"]
        eod_mon_thu_end = matching_ramadan["eod_mon_thu_end"]
        eod_friday_end = matching_ramadan["eod_friday_end"]
    else:
        mon_thu = _DEFAULT_SCHEDULE["mon_thu"]
        fri_s1 = _DEFAULT_SCHEDULE["friday_session_1"]
        fri_s2 = _DEFAULT_SCHEDULE["friday_session_2"]
        eod_mon_thu_end = _add_minutes_same_day(mon_thu[1], _DEFAULT_EOD_GRACE_MINUTES)
        eod_friday_end = _add_minutes_same_day(fri_s2[1], _DEFAULT_EOD_GRACE_MINUTES)

    return {
        "is_holiday": is_holiday,
        "holiday_added": holiday_added,
        "holiday_removed": holiday_removed,
        "holiday_reason": norm_overrides["add_holidays"].get(date_iso) if holiday_added else None,
        "is_ramadan": is_ramadan,
        "ramadan_window": (
            {
                "start": matching_ramadan["start"].isoformat(),
                "end": matching_ramadan["end"].isoformat(),
                "label": matching_ramadan["label"],
            }
            if matching_ramadan is not None
            else None
        ),
        "override_applied": holiday_added or holiday_removed or is_ramadan,
        "mon_thu": mon_thu,
        "friday_session_1": fri_s1,
        "friday_session_2": fri_s2,
        "eod_mon_thu_end": eod_mon_thu_end,
        "eod_friday_end": eod_friday_end,
    }


def _parse_utc_timestamp(
    value: Union[str, datetime],
    field_name: str,
    allow_naive_utc: bool = False,
) -> Tuple[Optional[datetime], Optional[str]]:
    if isinstance(value, bool) or value is None:
        return None, f"{field_name} is missing or invalid type ({type(value).__name__})."

    if isinstance(value, datetime):
        if not _is_aware_datetime(value):
            if not allow_naive_utc:
                return None, f"{field_name} must be timezone-aware."
            return value.replace(tzinfo=timezone.utc), None
        return value.astimezone(timezone.utc), None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, f"{field_name} is empty."
        # Require an explicit time component so bare calendar dates are not coerced to midnight.
        if ("T" not in text and " " not in text) or ":" not in text:
            return None, f"{field_name} must include date and time in ISO-8601 format."
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            return None, f"{field_name} is not a valid ISO-8601 timestamp: {exc}"
        if not _is_aware_datetime(parsed):
            if not allow_naive_utc:
                return None, f"{field_name} must include an explicit UTC offset or 'Z'."
            return parsed.replace(tzinfo=timezone.utc), None
        return parsed.astimezone(timezone.utc), None

    return None, f"{field_name} has unsupported type {type(value).__name__}."


def evaluate_timestamp_validity(
    fetched_at_utc: Union[str, datetime],
    source_timestamp: Optional[Union[str, datetime]] = None,
    now_utc: Optional[Union[str, datetime]] = None,
    max_future_skew_seconds: float = 60.0,
    stale_after_seconds: float = 7200.0,
    record_count: Optional[int] = None,
    allow_naive_utc: bool = False,
) -> Dict[str, Any]:
    """
    Validate UTC fetch and source timestamps against skew and staleness bounds.

    Classifies into:
      - `INVALID_TIMESTAMP`: unparseable or naive timestamp when disallowed
      - `FUTURE_TIMESTAMP`: fetched_at_utc > now_utc + skew, or source_timestamp > fetched_at_utc + skew / now_utc + skew
      - `NO_DATA`: timestamps are valid and `record_count == 0`
      - `STALE`: age exceeds `stale_after_seconds`
      - `VALID_FRESH`: valid, non-future, within staleness threshold
    """
    if (
        isinstance(max_future_skew_seconds, bool)
        or not isinstance(max_future_skew_seconds, (int, float))
        or not math.isfinite(max_future_skew_seconds)
        or max_future_skew_seconds < 0
    ):
        raise ValueError("max_future_skew_seconds must be a finite non-negative number.")

    if (
        isinstance(stale_after_seconds, bool)
        or not isinstance(stale_after_seconds, (int, float))
        or not math.isfinite(stale_after_seconds)
        or stale_after_seconds < 0
    ):
        raise ValueError("stale_after_seconds must be a finite non-negative number.")

    if record_count is not None:
        if isinstance(record_count, bool) or not isinstance(record_count, int) or record_count < 0:
            raise ValueError("record_count must be a non-negative integer when provided.")

    fetched_dt, fetched_err = _parse_utc_timestamp(
        fetched_at_utc, "fetched_at_utc", allow_naive_utc=allow_naive_utc
    )
    if now_utc is None:
        now_dt = datetime.now(timezone.utc)
        now_err = None
    else:
        now_dt, now_err = _parse_utc_timestamp(
            now_utc, "now_utc", allow_naive_utc=allow_naive_utc
        )

    source_dt: Optional[datetime] = None
    source_err: Optional[str] = None
    if source_timestamp is not None:
        source_dt, source_err = _parse_utc_timestamp(
            source_timestamp, "source_timestamp", allow_naive_utc=allow_naive_utc
        )

    def _result(
        status: str,
        reason: str,
        age_seconds: Optional[float] = None,
        fetch_age_seconds: Optional[float] = None,
        source_age_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "is_valid_timestamp": status in ("VALID_FRESH", "STALE", "NO_DATA"),
            "is_fresh": status == "VALID_FRESH",
            "is_stale": status == "STALE",
            "age_seconds": age_seconds,
            "fetch_age_seconds": fetch_age_seconds,
            "source_age_seconds": source_age_seconds,
            "fetched_at_utc": fetched_dt.isoformat() if fetched_dt is not None else None,
            "source_timestamp_utc": source_dt.isoformat() if source_dt is not None else None,
            "now_utc": now_dt.isoformat() if now_dt is not None else None,
            "trading_date_pkt": trading_date_pkt(fetched_dt) if fetched_dt is not None else None,
            "record_count": record_count,
            "reason": reason,
        }

    for err in (fetched_err, now_err, source_err):
        if err is not None:
            return _result("INVALID_TIMESTAMP", err)

    assert fetched_dt is not None and now_dt is not None

    fetch_skew = (fetched_dt - now_dt).total_seconds()
    if fetch_skew > max_future_skew_seconds:
        return _result(
            "FUTURE_TIMESTAMP",
            f"fetched_at_utc is {fetch_skew:.1f}s ahead of now_utc (max skew {max_future_skew_seconds:.1f}s).",
        )

    if source_dt is not None:
        source_vs_fetch_skew = (source_dt - fetched_dt).total_seconds()
        if source_vs_fetch_skew > max_future_skew_seconds:
            return _result(
                "FUTURE_TIMESTAMP",
                f"source_timestamp is {source_vs_fetch_skew:.1f}s ahead of fetched_at_utc "
                f"(max skew {max_future_skew_seconds:.1f}s).",
            )
        source_vs_now_skew = (source_dt - now_dt).total_seconds()
        if source_vs_now_skew > max_future_skew_seconds:
            return _result(
                "FUTURE_TIMESTAMP",
                f"source_timestamp is {source_vs_now_skew:.1f}s ahead of now_utc "
                f"(max skew {max_future_skew_seconds:.1f}s).",
            )

    fetch_age = max(0.0, (now_dt - fetched_dt).total_seconds())
    source_age = max(0.0, (now_dt - source_dt).total_seconds()) if source_dt is not None else None
    effective_age = max(fetch_age, source_age) if source_age is not None else fetch_age

    if record_count == 0:
        return _result(
            "NO_DATA",
            "Timestamps valid, but response contains zero records.",
            age_seconds=effective_age,
            fetch_age_seconds=fetch_age,
            source_age_seconds=source_age,
        )

    if effective_age > stale_after_seconds:
        return _result(
            "STALE",
            f"Observation age {effective_age:.1f}s exceeds stale threshold {stale_after_seconds:.1f}s.",
            age_seconds=effective_age,
            fetch_age_seconds=fetch_age,
            source_age_seconds=source_age,
        )

    return _result(
        "VALID_FRESH",
        "Timestamps valid and within freshness threshold.",
        age_seconds=effective_age,
        fetch_age_seconds=fetch_age,
        source_age_seconds=source_age,
    )


class MarketCalendar:
    @staticmethod
    def now_pkt() -> datetime:
        return datetime.now(PKT_ZONE)

    @staticmethod
    def to_pkt(dt: datetime, assume_utc: bool = False) -> datetime:
        return to_pkt(dt, assume_utc=assume_utc)

    @staticmethod
    def trading_date_pkt(dt: Optional[datetime] = None, assume_utc: bool = False) -> str:
        return trading_date_pkt(dt, assume_utc=assume_utc)

    @staticmethod
    def is_holiday(d: date, overrides: Optional[Dict[str, Any]] = None) -> bool:
        norm_overrides = load_calendar_overrides(overrides)
        return _resolve_day_context(d, norm_overrides)["is_holiday"]

    @staticmethod
    def is_weekend(d: date) -> bool:
        # 5 = Saturday, 6 = Sunday
        return d.weekday() >= 5

    @staticmethod
    def _evaluate_eod_window(pkt_time: datetime, ctx: Dict[str, Any]) -> bool:
        cur_date = pkt_time.date()
        cur_time = pkt_time.time()
        if MarketCalendar.is_weekend(cur_date) or ctx["is_holiday"]:
            return False
        if pkt_time.weekday() == 4:
            close_time = ctx["friday_session_2"][1]
            eod_end = ctx["eod_friday_end"]
        else:
            close_time = ctx["mon_thu"][1]
            eod_end = ctx["eod_mon_thu_end"]
        return close_time <= cur_time <= eod_end

    @classmethod
    def get_session_metadata(
        cls,
        dt: Optional[datetime] = None,
        overrides: Optional[Dict[str, Any]] = None,
        assume_utc: bool = False,
    ) -> Dict[str, Any]:
        """
        Return full Karachi market session metadata including Ramadan and override flags.
        """
        pkt_time = cls.now_pkt() if dt is None else to_pkt(dt, assume_utc=assume_utc)
        cur_date = pkt_time.date()
        norm_overrides = load_calendar_overrides(overrides)
        ctx = _resolve_day_context(cur_date, norm_overrides)
        is_wknd = cls.is_weekend(cur_date)
        session_name, is_open = cls.get_market_session(
            pkt_time, overrides=overrides, assume_utc=assume_utc
        )
        in_eod_window = (not is_open) and cls._evaluate_eod_window(pkt_time, ctx)
        should_run, collector_reason = cls.should_scheduled_collector_run(
            pkt_time, overrides=overrides, assume_utc=assume_utc
        )

        return {
            "trading_date_pkt": cur_date.isoformat(),
            "pkt_timestamp": pkt_time.isoformat(),
            "utc_timestamp": pkt_time.astimezone(timezone.utc).isoformat(),
            "weekday": pkt_time.strftime("%A"),
            "session": session_name,
            "is_open": is_open,
            "is_weekend": is_wknd,
            "is_holiday": ctx["is_holiday"],
            "is_ramadan": ctx["is_ramadan"],
            "override_applied": ctx["override_applied"],
            "override_details": {
                "holiday_added": ctx["holiday_added"],
                "holiday_removed": ctx["holiday_removed"],
                "holiday_reason": ctx["holiday_reason"],
                "ramadan_window": ctx["ramadan_window"],
            },
            "in_eod_window": in_eod_window,
            "should_collector_run": should_run,
            "collector_reason": collector_reason,
            "schedule": {
                "mon_thu": [t.strftime("%H:%M") for t in ctx["mon_thu"]],
                "friday_session_1": [t.strftime("%H:%M") for t in ctx["friday_session_1"]],
                "friday_prayer_break": [
                    ctx["friday_session_1"][1].strftime("%H:%M"),
                    ctx["friday_session_2"][0].strftime("%H:%M"),
                ],
                "friday_session_2": [t.strftime("%H:%M") for t in ctx["friday_session_2"]],
                "eod_mon_thu_end": ctx["eod_mon_thu_end"].strftime("%H:%M"),
                "eod_friday_end": ctx["eod_friday_end"].strftime("%H:%M"),
            },
        }

    @classmethod
    def get_market_session(
        cls,
        dt: Optional[datetime] = None,
        overrides: Optional[Dict[str, Any]] = None,
        assume_utc: bool = False,
    ) -> Tuple[str, bool]:
        """
        Returns (session_name, is_open).
        Session names:
          - CLOSED_WEEKEND
          - CLOSED_HOLIDAY
          - PRE_OPEN
          - REGULAR_SESSION
          - FRIDAY_SESSION_1
          - FRIDAY_PRAYER_BREAK
          - FRIDAY_SESSION_2
          - POST_CLOSE
        """
        pkt_time = cls.now_pkt() if dt is None else to_pkt(dt, assume_utc=assume_utc)
        cur_date = pkt_time.date()
        cur_time = pkt_time.time()
        weekday = pkt_time.weekday()
        norm_overrides = load_calendar_overrides(overrides)
        ctx = _resolve_day_context(cur_date, norm_overrides)

        if cls.is_weekend(cur_date):
            return "CLOSED_WEEKEND", False

        if ctx["is_holiday"]:
            return "CLOSED_HOLIDAY", False

        if weekday < 4:
            mon_open, mon_close = ctx["mon_thu"]
            if cur_time < mon_open:
                return "PRE_OPEN", False
            if cur_time <= mon_close:
                return "REGULAR_SESSION", True
            return "POST_CLOSE", False

        if weekday == 4:
            f1_open, f1_close = ctx["friday_session_1"]
            f2_open, f2_close = ctx["friday_session_2"]
            if cur_time < f1_open:
                return "PRE_OPEN", False
            if cur_time <= f1_close:
                return "FRIDAY_SESSION_1", True
            if cur_time < f2_open:
                return "FRIDAY_PRAYER_BREAK", False
            if cur_time <= f2_close:
                return "FRIDAY_SESSION_2", True
            return "POST_CLOSE", False

        return "CLOSED", False

    @classmethod
    def should_scheduled_collector_run(
        cls,
        dt: Optional[datetime] = None,
        overrides: Optional[Dict[str, Any]] = None,
        assume_utc: bool = False,
    ) -> Tuple[bool, str]:
        """
        Determines whether a scheduled collection job should execute against live PSX.
        Includes post-close EOD settlement reconciliation window.
        """
        session_name, is_open = cls.get_market_session(
            dt, overrides=overrides, assume_utc=assume_utc
        )
        if is_open:
            return True, f"Market active ({session_name})"

        pkt_time = cls.now_pkt() if dt is None else to_pkt(dt, assume_utc=assume_utc)
        norm_overrides = load_calendar_overrides(overrides)
        ctx = _resolve_day_context(pkt_time.date(), norm_overrides)
        if cls._evaluate_eod_window(pkt_time, ctx):
            return True, f"EOD reconciliation window ({session_name})"

        return False, f"Market closed ({session_name})"


def classify_session_response(
    dt_utc: Union[str, datetime],
    source_timestamp: Optional[Union[str, datetime]] = None,
    record_count: int = 0,
    overrides: Optional[Dict[str, Any]] = None,
    now_utc: Optional[Union[str, datetime]] = None,
    max_future_skew_seconds: float = 60.0,
    stale_after_seconds: float = 7200.0,
    allow_naive_utc: bool = False,
) -> Dict[str, Any]:
    """
    Classify an upstream market/intraday response using Karachi session state,
    UTC timestamp validity, and record count.

    Classifications:
      - `INVALID_TIMESTAMP`: unparseable or naive timestamp
      - `FUTURE_TIMESTAMP`: fetch or source timestamp ahead beyond allowed skew
      - `LIVE_SESSION_DATA`: market open, record_count > 0, and fresh
      - `OFF_SESSION_PRIOR_DATA`: market closed/break/post-close/weekend/holiday and record_count > 0
      - `NO_DATA_MARKET_CLOSED`: market closed and record_count == 0
      - `NO_DATA_MARKET_OPEN`: market open and record_count == 0
      - `STALE_DATA`: market open, record_count > 0, and source/fetch timestamp exceeds staleness threshold
    """
    if isinstance(record_count, bool) or not isinstance(record_count, int) or record_count < 0:
        raise ValueError("record_count must be a non-negative integer.")

    fetched_dt, fetched_err = _parse_utc_timestamp(
        dt_utc, "dt_utc", allow_naive_utc=allow_naive_utc
    )
    effective_now = now_utc if now_utc is not None else (fetched_dt if fetched_err is None else None)
    ts_eval = evaluate_timestamp_validity(
        fetched_at_utc=dt_utc,
        source_timestamp=source_timestamp,
        now_utc=effective_now,
        max_future_skew_seconds=max_future_skew_seconds,
        stale_after_seconds=stale_after_seconds,
        record_count=record_count,
        allow_naive_utc=allow_naive_utc,
    )

    if ts_eval["status"] in ("INVALID_TIMESTAMP", "FUTURE_TIMESTAMP"):
        classification = ts_eval["status"]
        return {
            "classification": classification,
            "status": classification,
            "session": None,
            "is_market_open": False,
            "is_live_session_data": False,
            "is_off_session_data": False,
            "is_stale": False,
            "is_ramadan": False,
            "override_applied": False,
            "trading_date_pkt": ts_eval["trading_date_pkt"],
            "fetched_at_utc": ts_eval["fetched_at_utc"],
            "source_timestamp_utc": ts_eval["source_timestamp_utc"],
            "timestamp_status": ts_eval["status"],
            "age_seconds": ts_eval["age_seconds"],
            "record_count": record_count,
            "provenance_label": classification,
            "reason": ts_eval["reason"],
        }

    assert fetched_dt is not None
    meta = MarketCalendar.get_session_metadata(fetched_dt, overrides=overrides)
    is_open = meta["is_open"]
    session_name = meta["session"]

    if record_count == 0:
        if is_open:
            classification = "NO_DATA_MARKET_OPEN"
            reason = f"Market is open ({session_name}) but upstream returned 0 records."
        else:
            classification = "NO_DATA_MARKET_CLOSED"
            reason = f"Market is closed ({session_name}); 0 records returned."
        provenance_label = classification
    elif not is_open:
        classification = "OFF_SESSION_PRIOR_DATA"
        reason = (
            f"Fetched during off-session ({session_name}); {record_count} records represent "
            "prior/cached session data, not live active-session trading."
        )
        provenance_label = f"OFF_SESSION_PRIOR_DATA ({session_name}; not live active-session)"
    elif ts_eval["is_stale"]:
        classification = "STALE_DATA"
        reason = (
            f"Market is open ({session_name}), but data age "
            f"{ts_eval['age_seconds']:.1f}s exceeds stale threshold {stale_after_seconds:.1f}s."
        )
        provenance_label = f"STALE_DATA ({session_name})"
    else:
        classification = "LIVE_SESSION_DATA"
        reason = f"Market is open ({session_name}) with {record_count} fresh records."
        provenance_label = f"LIVE_SESSION_DATA ({session_name})"

    return {
        "classification": classification,
        "status": classification,
        "session": session_name,
        "is_market_open": is_open,
        "is_live_session_data": classification == "LIVE_SESSION_DATA",
        "is_off_session_data": classification == "OFF_SESSION_PRIOR_DATA",
        "is_stale": ts_eval["is_stale"],
        "is_ramadan": meta["is_ramadan"],
        "override_applied": meta["override_applied"],
        "trading_date_pkt": meta["trading_date_pkt"],
        "fetched_at_utc": ts_eval["fetched_at_utc"],
        "source_timestamp_utc": ts_eval["source_timestamp_utc"],
        "timestamp_status": ts_eval["status"],
        "age_seconds": ts_eval["age_seconds"],
        "record_count": record_count,
        "provenance_label": provenance_label,
        "reason": reason,
    }


def label_intraday_response(
    dt_utc: Union[str, datetime],
    source_timestamp: Optional[Union[str, datetime]] = None,
    record_count: int = 0,
    overrides: Optional[Dict[str, Any]] = None,
    now_utc: Optional[Union[str, datetime]] = None,
    max_future_skew_seconds: float = 60.0,
    stale_after_seconds: float = 7200.0,
    allow_naive_utc: bool = False,
) -> Dict[str, Any]:
    """
    Label an intraday tick response with session context so off-session responses
    are never misattributed as live active-session data.
    """
    return classify_session_response(
        dt_utc=dt_utc,
        source_timestamp=source_timestamp,
        record_count=record_count,
        overrides=overrides,
        now_utc=now_utc,
        max_future_skew_seconds=max_future_skew_seconds,
        stale_after_seconds=stale_after_seconds,
        allow_naive_utc=allow_naive_utc,
    )

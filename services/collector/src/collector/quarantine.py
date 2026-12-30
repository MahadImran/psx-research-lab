"""
Data Validation and Quarantine Module.
Audits incoming records for data quality defects (negative prices, non-finite values,
booleans masquerading as numbers, missing fields, invalid ranges, duplicate keys).
Defines explicit DataQualityGrade (GRADE_A, GRADE_B, GRADE_C, QUARANTINE).
Quarantined records are isolated and excluded from active serving.
"""

from datetime import datetime
import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple

_YYYY_MM_DD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SUPPORTED_RECORD_TYPES = ("daily_bar", "snapshot", "index", "intraday_tick")


def _is_finite_number(value: Any) -> bool:
    """Return True iff value is a finite int/float and NOT a bool."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_nonnegative_int(value: Any) -> bool:
    """Return True iff value is a non-negative int and NOT a bool."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_symbol(value: Any) -> bool:
    """Return True iff value is a non-empty string within 20 chars after stripping."""
    return isinstance(value, str) and 1 <= len(value.strip()) <= 20


def _is_valid_trading_date(value: Any) -> bool:
    """Validate strict YYYY-MM-DD calendar dates."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not _YYYY_MM_DD_RE.fullmatch(text):
        return False
    try:
        datetime.strptime(text, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _is_valid_iso_datetime(value: Any) -> bool:
    """Validate an ISO-8601 datetime (requiring both date and time components)."""
    if isinstance(value, datetime):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or ("T" not in text and " " not in text) or ":" not in text:
        return False
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        datetime.fromisoformat(text)
        return True
    except ValueError:
        return False


def _first_present(record: Dict[str, Any], keys: Tuple[str, ...]) -> Tuple[bool, Any]:
    """Return (found, value) for the first matching key in record."""
    for key in keys:
        if key in record:
            return True, record[key]
    return False, None


def _parse_index_float(value: Any, *, allow_percent: bool = False) -> Tuple[bool, Optional[float]]:
    """
    Parse an index numeric field (accepting numeric types or comma-formatted strings).
    Returns (is_valid_syntax, parsed_float_or_none). None / '' yield (True, None).
    Booleans, NaN, +inf, -inf, and unparseable strings return (False, None).
    """
    if value is None:
        return True, None
    if isinstance(value, bool):
        return False, None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return False, None
        return True, float(value)
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if allow_percent and text.endswith("%"):
            text = text[:-1].strip()
        if not text:
            return True, None
        try:
            parsed = float(text)
        except ValueError:
            return False, None
        if not math.isfinite(parsed):
            return False, None
        return True, parsed
    return False, None


def _parse_index_int(value: Any) -> Tuple[bool, Optional[int]]:
    """
    Parse an index integer field (accepting int or comma-formatted integer strings).
    Returns (is_valid_syntax, parsed_int_or_none). Rejects booleans, floats, and negatives.
    """
    if value is None:
        return True, None
    if isinstance(value, bool):
        return False, None
    if isinstance(value, int):
        return (True, value) if value >= 0 else (False, None)
    if isinstance(value, float):
        return False, None
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if not text:
            return True, None
        try:
            parsed = int(text)
        except ValueError:
            return False, None
        return (True, parsed) if parsed >= 0 else (False, None)
    return False, None


def _validate_optional_timestamps(record: Dict[str, Any], *, require_date_if_key: bool = True) -> Optional[str]:
    """Validate optional tradingDate and fetchedAtUtc/timestamp keys if present."""
    if "tradingDate" in record:
        val = record["tradingDate"]
        if (val is not None or require_date_if_key) and not _is_valid_trading_date(val):
            return f"Invalid tradingDate: {val}"
    for ts_key in ("fetchedAtUtc", "timestamp"):
        if ts_key in record:
            val = record[ts_key]
            if (val is not None or require_date_if_key) and not _is_valid_iso_datetime(val):
                return f"Invalid {ts_key}: {val}"
    return None


class DataQualityGrade:
    GRADE_A = "GRADE_A"  # Complete official settlement bar: Symbol, Date, Open, High, Low, Close, Volume. High >= max(Open, Close) and Low <= min(Open, Close).
    GRADE_B = "GRADE_B"  # Intraday regular observation: Open, Close (current), Volume. High/Low nullable or partial (psx-dps eod ticker route).
    GRADE_C = "GRADE_C"  # Unverified historical seed or alternate source with missing depth.
    QUARANTINE = "QUARANTINE"  # Defective: negative price, NaN/Inf, bool, High < Low, duplicate key, or corrupt timestamps.


class QuarantineAuditor:
    @staticmethod
    def audit_daily_bar(bar: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """
        Validate a daily bar. Returns (is_valid, failure_reason).
        High/Low are nullable in psx-dps eod() responses.
        When either or both are present, positive finiteness and OHLC geometry are enforced.
        """
        symbol = bar.get("symbol")
        if not _is_valid_symbol(symbol):
            return False, "Missing or invalid symbol format"

        close = bar.get("close")
        if not _is_finite_number(close) or close <= 0:
            return False, f"Invalid close price: {close}"

        open_val = bar.get("open")
        if not _is_finite_number(open_val) or open_val <= 0:
            return False, f"Invalid open price: {open_val}"

        volume = bar.get("volume")
        if not _is_nonnegative_int(volume):
            return False, f"Invalid volume: {volume}"

        high = bar.get("high")
        low = bar.get("low")
        if high is not None:
            if not _is_finite_number(high) or high <= 0:
                return False, f"Invalid high price: {high}"
        if low is not None:
            if not _is_finite_number(low) or low <= 0:
                return False, f"Invalid low price: {low}"

        if high is not None and low is not None and high < low:
            return False, f"High ({high}) is lower than Low ({low})"
        if high is not None and (high < open_val or high < close):
            return False, f"High ({high}) is lower than Open ({open_val}) or Close ({close})"
        if low is not None and (low > open_val or low > close):
            return False, f"Low ({low}) is higher than Open ({open_val}) or Close ({close})"

        ts_err = _validate_optional_timestamps(bar)
        if ts_err:
            return False, ts_err

        return True, None

    @staticmethod
    def audit_snapshot_observation(obs: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Validate a market-watch / snapshot observation."""
        symbol = obs.get("symbol")
        if not _is_valid_symbol(symbol):
            return False, "Missing or invalid symbol"

        current = obs.get("current")
        if not _is_finite_number(current) or current <= 0:
            return False, f"Invalid current price: {current}"

        volume = obs.get("volume")
        if not _is_nonnegative_int(volume):
            return False, f"Invalid volume: {volume}"

        if "change" in obs and obs["change"] is not None:
            if not _is_finite_number(obs["change"]):
                return False, f"Invalid change: {obs['change']}"

        for pct_key in ("changePercent", "percentChange"):
            if pct_key in obs and obs[pct_key] is not None:
                if not _is_finite_number(obs[pct_key]):
                    return False, f"Invalid {pct_key}: {obs[pct_key]}"

        open_val = obs.get("open")
        high = obs.get("high")
        low = obs.get("low")

        if open_val is not None:
            if not _is_finite_number(open_val) or open_val <= 0:
                return False, f"Invalid open price: {open_val}"
        if high is not None:
            if not _is_finite_number(high) or high <= 0:
                return False, f"Invalid high price: {high}"
        if low is not None:
            if not _is_finite_number(low) or low <= 0:
                return False, f"Invalid low price: {low}"

        if high is not None and low is not None and high < low:
            return False, f"High ({high}) is lower than Low ({low})"
        if high is not None:
            if high < current:
                return False, f"High ({high}) is lower than Current ({current})"
            if open_val is not None and high < open_val:
                return False, f"High ({high}) is lower than Open ({open_val})"
        if low is not None:
            if low > current:
                return False, f"Low ({low}) is higher than Current ({current})"
            if open_val is not None and low > open_val:
                return False, f"Low ({low}) is higher than Open ({open_val})"

        ts_err = _validate_optional_timestamps(obs, require_date_if_key=False)
        if ts_err:
            return False, ts_err

        return True, None

    @staticmethod
    def audit_index_record(idx: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """
        Validate a market index record from either psx-dps HTML keys
        (Index, Current, High, Low, Change, % Change, Volume) or canonical keys
        (code/symbol, current, high, low, change, changePercent, volume).
        Never silently turns missing/invalid Current into 0.0.
        """
        _, code = _first_present(idx, ("code", "symbol", "Index", "index"))
        if not _is_valid_symbol(code):
            return False, "Missing or invalid index code"

        _, raw_current = _first_present(idx, ("current", "Current", "value"))
        ok_cur, current = _parse_index_float(raw_current)
        if not ok_cur or current is None or current <= 0:
            return False, f"Invalid index current value: {raw_current}"

        has_chg, raw_change = _first_present(idx, ("change", "Change"))
        if has_chg:
            ok_chg, _ = _parse_index_float(raw_change)
            if not ok_chg:
                return False, f"Invalid index change: {raw_change}"

        has_pct, raw_pct = _first_present(idx, ("changePercent", "percentChange", "% Change"))
        if has_pct:
            ok_pct, _ = _parse_index_float(raw_pct, allow_percent=True)
            if not ok_pct:
                return False, f"Invalid index changePercent: {raw_pct}"

        has_vol, raw_vol = _first_present(idx, ("volume", "Volume"))
        if has_vol:
            ok_vol, _ = _parse_index_int(raw_vol)
            if not ok_vol:
                return False, f"Invalid index volume: {raw_vol}"

        _, raw_high = _first_present(idx, ("high", "High"))
        ok_high, high = _parse_index_float(raw_high)
        if not ok_high or (high is not None and high <= 0):
            return False, f"Invalid index high: {raw_high}"

        _, raw_low = _first_present(idx, ("low", "Low"))
        ok_low, low = _parse_index_float(raw_low)
        if not ok_low or (low is not None and low <= 0):
            return False, f"Invalid index low: {raw_low}"

        if high is not None and low is not None and high < low:
            return False, f"Index High ({high}) is lower than Low ({low})"
        if high is not None and high < current:
            return False, f"Index High ({high}) is lower than Current ({current})"
        if low is not None and low > current:
            return False, f"Index Low ({low}) is higher than Current ({current})"

        ts_err = _validate_optional_timestamps(idx)
        if ts_err:
            return False, ts_err

        return True, None

    @staticmethod
    def audit_intraday_tick(tick: Dict[str, Any]) -> Tuple[bool, Optional[str]]:
        """Validate an intraday tick, preserving distinct sequenceId trades."""
        symbol = tick.get("symbol")
        if not _is_valid_symbol(symbol):
            return False, "Missing or invalid symbol"

        has_seq, seq_id = _first_present(tick, ("sequenceId", "sequence_id"))
        if not has_seq or not _is_nonnegative_int(seq_id):
            return False, f"Invalid sequenceId: {seq_id}"

        price = tick.get("price")
        if not _is_finite_number(price) or price <= 0:
            return False, f"Invalid tick price: {price}"

        volume = tick.get("volume")
        if not _is_nonnegative_int(volume):
            return False, f"Invalid tick volume: {volume}"

        has_ts, ts_val = _first_present(tick, ("timestampUtc", "time"))
        if not has_ts or not _is_valid_iso_datetime(ts_val):
            return False, f"Invalid tick timestamp: {ts_val}"

        return True, None

    @staticmethod
    def classify_bar_grade(bar: Dict[str, Any], is_valid: bool) -> str:
        """Classify bar into explicit research data quality grade."""
        if not is_valid:
            return DataQualityGrade.QUARANTINE
        source = str(bar.get("source", "")).lower()
        if "seed" in source or "unverified" in source:
            return DataQualityGrade.GRADE_C
        high = bar.get("high")
        low = bar.get("low")
        if high is not None and low is not None:
            return DataQualityGrade.GRADE_A
        return DataQualityGrade.GRADE_B

    @staticmethod
    def _classify_index_grade(idx: Dict[str, Any], is_valid: bool) -> str:
        if not is_valid:
            return DataQualityGrade.QUARANTINE
        _, raw_high = _first_present(idx, ("high", "High"))
        _, raw_low = _first_present(idx, ("low", "Low"))
        _, high = _parse_index_float(raw_high)
        _, low = _parse_index_float(raw_low)
        if high is not None and low is not None:
            return DataQualityGrade.GRADE_A
        return DataQualityGrade.GRADE_B

    @staticmethod
    def sanitize_and_flag(records: List[Dict[str, Any]], record_type: str = "daily_bar") -> List[Dict[str, Any]]:
        """Audit and tag records with is_quarantined, quarantine_reason, and data_grade."""
        if record_type not in SUPPORTED_RECORD_TYPES:
            raise ValueError(f"Unsupported record_type: {record_type!r}")

        result = []
        for rec in records:
            item = dict(rec)
            if record_type == "daily_bar":
                valid, reason = QuarantineAuditor.audit_daily_bar(item)
                item["data_grade"] = QuarantineAuditor.classify_bar_grade(item, valid)
            elif record_type == "snapshot":
                valid, reason = QuarantineAuditor.audit_snapshot_observation(item)
                item["data_grade"] = DataQualityGrade.GRADE_B if valid else DataQualityGrade.QUARANTINE
            elif record_type == "index":
                valid, reason = QuarantineAuditor.audit_index_record(item)
                item["data_grade"] = QuarantineAuditor._classify_index_grade(item, valid)
            else:  # intraday_tick
                valid, reason = QuarantineAuditor.audit_intraday_tick(item)
                item["data_grade"] = DataQualityGrade.GRADE_B if valid else DataQualityGrade.QUARANTINE

            item["is_quarantined"] = not valid
            item["quarantine_reason"] = reason
            result.append(item)
        return result

    @staticmethod
    def _extract_dedup_key(item: Dict[str, Any], record_type: str) -> Optional[Tuple[Any, ...]]:
        """Compute canonical uniqueness key for duplicate detection within a batch."""
        if record_type == "snapshot":
            sym = item.get("symbol")
            return (sym.strip().upper(),) if isinstance(sym, str) and sym.strip() else None
        if record_type == "index":
            _, code = _first_present(item, ("code", "symbol", "Index", "index"))
            return (code.strip().upper(),) if isinstance(code, str) and code.strip() else None
        if record_type == "daily_bar":
            sym = item.get("symbol")
            trading_date = item.get("tradingDate") if "tradingDate" in item else item.get("date")
            if isinstance(sym, str) and sym.strip() and isinstance(trading_date, str) and trading_date.strip():
                return (sym.strip().upper(), trading_date.strip())
            return None
        if record_type == "intraday_tick":
            sym = item.get("symbol")
            _, seq_id = _first_present(item, ("sequenceId", "sequence_id"))
            if isinstance(sym, str) and sym.strip() and _is_nonnegative_int(seq_id):
                return (sym.strip().upper(), seq_id)
            return None
        raise ValueError(f"Unsupported record_type: {record_type!r}")

    @staticmethod
    def flag_duplicates(records: List[Dict[str, Any]], record_type: str = "daily_bar") -> List[Dict[str, Any]]:
        """
        Flag duplicate natural keys in an already-audited (or raw) list of records.
        - snapshot: (symbol)
        - index: (code)
        - daily_bar: (symbol, tradingDate)
        - intraday_tick: (symbol, sequenceId) — preserves identical price/vol ticks with distinct sequenceId
        Already-quarantined records do not poison subsequent valid records.
        """
        if record_type not in SUPPORTED_RECORD_TYPES:
            raise ValueError(f"Unsupported record_type: {record_type!r}")

        seen: Set[Tuple[Any, ...]] = set()
        result: List[Dict[str, Any]] = []
        for rec in records:
            item = dict(rec)
            if item.get("is_quarantined"):
                result.append(item)
                continue

            key = QuarantineAuditor._extract_dedup_key(item, record_type)
            if key is not None:
                if key in seen:
                    item["is_quarantined"] = True
                    item["data_grade"] = DataQualityGrade.QUARANTINE
                    item["quarantine_reason"] = f"Duplicate {record_type} key: {key}"
                else:
                    seen.add(key)

            result.append(item)
        return result

    @staticmethod
    def deduplicate_and_quarantine(
        records: List[Dict[str, Any]], record_type: str = "daily_bar"
    ) -> List[Dict[str, Any]]:
        """Run full field/invariant quarantine followed by duplicate-key quarantine."""
        audited = QuarantineAuditor.sanitize_and_flag(records, record_type=record_type)
        return QuarantineAuditor.flag_duplicates(audited, record_type=record_type)

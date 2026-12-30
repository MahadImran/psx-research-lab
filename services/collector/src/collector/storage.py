"""
Raw Storage and Deduplication Manager.
Computes SHA-256, compresses responses, and detects duplicate polls.
"""

from datetime import date as date_cls, datetime, time as time_cls, timezone
import gzip
import hashlib
import json
import math
import os
from typing import Any, Dict, List, Optional, Tuple

from .calendar import PKT_ZONE, MarketCalendar
from .quarantine import QuarantineAuditor


def _coerce_optional_float(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else value
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if not text:
            return None
        try:
            parsed = float(text)
            return parsed if math.isfinite(parsed) else value
        except ValueError:
            return value
    return value


def _coerce_optional_int(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if isinstance(value, str):
        text = value.replace(",", "").strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return value
    return value


def _resolve_tick_timestamps(
    explicit_ts_utc: Any,
    explicit_mkt_time: Any,
    time_raw: Any,
    fallback_date: str,
    explicit_date_pkt: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if explicit_ts_utc is not None:
        if isinstance(explicit_ts_utc, datetime):
            dt_utc = (
                explicit_ts_utc.replace(tzinfo=timezone.utc)
                if explicit_ts_utc.tzinfo is None
                else explicit_ts_utc.astimezone(timezone.utc)
            )
        elif isinstance(explicit_ts_utc, str):
            text = explicit_ts_utc.strip()
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            dt_utc = (
                parsed.replace(tzinfo=timezone.utc)
                if parsed.tzinfo is None
                else parsed.astimezone(timezone.utc)
            )
        else:
            return None, explicit_mkt_time, explicit_date_pkt or fallback_date
        dt_pkt = dt_utc.astimezone(PKT_ZONE)
        return (
            dt_utc.isoformat().replace("+00:00", "Z"),
            str(explicit_mkt_time) if explicit_mkt_time else dt_pkt.strftime("%H:%M:%S"),
            explicit_date_pkt or dt_pkt.date().isoformat(),
        )

    if isinstance(time_raw, datetime):
        dt_pkt = (
            time_raw.replace(tzinfo=PKT_ZONE)
            if time_raw.tzinfo is None
            else time_raw.astimezone(PKT_ZONE)
        )
    elif isinstance(time_raw, (int, float)) and not isinstance(time_raw, bool):
        dt_pkt = datetime.fromtimestamp(time_raw, timezone.utc).replace(tzinfo=PKT_ZONE)
    elif isinstance(time_raw, str):
        text = time_raw.strip()
        if not text:
            return None, None, explicit_date_pkt or fallback_date
        if "T" not in text and " " not in text:
            t_obj = time_cls.fromisoformat(text)
            d_obj = date_cls.fromisoformat(fallback_date)
            dt_pkt = datetime.combine(d_obj, t_obj, tzinfo=PKT_ZONE)
        else:
            if text.endswith(("Z", "z")):
                text = text[:-1] + "+00:00"
            parsed = datetime.fromisoformat(text)
            dt_pkt = (
                parsed.replace(tzinfo=PKT_ZONE)
                if parsed.tzinfo is None
                else parsed.astimezone(PKT_ZONE)
            )
    else:
        return None, None, explicit_date_pkt or fallback_date

    dt_utc = dt_pkt.astimezone(timezone.utc)
    return (
        dt_utc.isoformat().replace("+00:00", "Z"),
        dt_pkt.strftime("%H:%M:%S"),
        explicit_date_pkt or dt_pkt.date().isoformat(),
    )


class StorageManager:
    @staticmethod
    def hash_payload(data: Any) -> str:
        if isinstance(data, (bytes, bytearray)):
            return hashlib.sha256(data).hexdigest()
        serialized = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(serialized).hexdigest()

    @staticmethod
    def compress_bytes(raw_bytes: bytes) -> bytes:
        return gzip.compress(raw_bytes, compresslevel=9)

    @staticmethod
    def decompress_bytes(compressed_bytes: bytes) -> bytes:
        return gzip.decompress(compressed_bytes)

    @staticmethod
    def stage_response(
        output_dir: str,
        source: str,
        endpoint: str,
        trading_date: str,
        data: Any
    ) -> Tuple[str, str, int]:
        """
        Stage raw response as compressed .json.gz file.
        Returns: (file_path, sha256_hash, compressed_byte_size)
        """
        os.makedirs(output_dir, exist_ok=True)
        raw_json = json.dumps(data, indent=2, default=str).encode("utf-8")
        sha256_hash = hashlib.sha256(raw_json).hexdigest()
        compressed = gzip.compress(raw_json, compresslevel=9)

        timestamp_str = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        filename = f"{source}_{endpoint}_{trading_date}_{timestamp_str}_{sha256_hash[:8]}.json.gz"
        file_path = os.path.join(output_dir, filename)

        with open(file_path, "wb") as f:
            f.write(compressed)

        return file_path, sha256_hash, len(compressed)

    @staticmethod
    def is_duplicate_poll(current_hash: str, last_known_hash: Optional[str]) -> bool:
        """Returns True if the current response hash matches the last known hash."""
        if not last_known_hash:
            return False
        return current_hash.lower() == last_known_hash.lower()

    @staticmethod
    def normalize_eod_bars(
        symbol: str,
        raw_bars: List[Any],
        source: str = "psx-dps",
        fetched_at_utc: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Normalize EOD daily bars while preserving nullable high/low (None when absent).
        psx-dps eod() returns open/close/volume without high/low; never fabricates highs/lows.
        """
        norm_symbol = str(symbol).strip().upper()
        fetched_ts = fetched_at_utc or datetime.now(timezone.utc).isoformat()
        normalized: List[Dict[str, Any]] = []

        for raw_bar in raw_bars:
            if isinstance(raw_bar, (list, tuple)) and len(raw_bar) >= 4:
                trading_date = str(raw_bar[0]).strip()
                open_raw, close_raw, volume_raw = raw_bar[1], raw_bar[2], raw_bar[3]
                high_raw = raw_bar[4] if len(raw_bar) >= 6 else None
                low_raw = raw_bar[5] if len(raw_bar) >= 6 else None
                revision = 0
            elif isinstance(raw_bar, dict):
                trading_date = (
                    raw_bar.get("tradingDate")
                    if "tradingDate" in raw_bar
                    else raw_bar.get("date")
                )
                open_raw = raw_bar.get("open")
                high_raw = raw_bar.get("high")
                low_raw = raw_bar.get("low")
                close_raw = (
                    raw_bar.get("close")
                    if "close" in raw_bar
                    else raw_bar.get("current")
                )
                volume_raw = raw_bar.get("volume")
                revision = raw_bar.get("revision", 0)
            else:
                raise ValueError(f"Unsupported raw EOD bar format: {type(raw_bar).__name__}")

            open_val = _coerce_optional_float(open_raw)
            high_val = _coerce_optional_float(high_raw)
            low_val = _coerce_optional_float(low_raw)
            close_val = _coerce_optional_float(close_raw)
            volume_val = _coerce_optional_int(volume_raw)

            candidate = {
                "source": source,
                "symbol": norm_symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": volume_val,
                "fetchedAtUtc": fetched_ts,
            }
            is_valid, failure_reason = QuarantineAuditor.audit_daily_bar(candidate)
            data_grade = QuarantineAuditor.classify_bar_grade(candidate, is_valid)
            bar_hash = StorageManager.hash_payload({
                "source": source,
                "symbol": norm_symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": volume_val,
                "revision": revision,
            })

            normalized.append({
                "source": source,
                "symbol": norm_symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": volume_val,
                "revision": revision,
                "dataGrade": data_grade,
                "isQuarantined": not is_valid,
                "quarantineReason": failure_reason,
                "is_unadjusted": True,
                "hash": bar_hash,
                "fetchedAtUtc": fetched_ts,
            })

        return normalized

    @staticmethod
    def normalize_intraday_ticks(
        symbol: str,
        raw_ticks: List[Any],
        trading_date_pkt: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Normalize intraday ticks and assign monotonic sequenceId (0, 1, 2, ...)
        so legitimate identical (time, price, volume) ticks are preserved in order.
        """
        norm_symbol = str(symbol).strip().upper()
        fallback_date = trading_date_pkt or MarketCalendar.trading_date_pkt()
        normalized: List[Dict[str, Any]] = []

        for seq_id, raw_tick in enumerate(raw_ticks):
            if isinstance(raw_tick, (list, tuple)) and len(raw_tick) >= 3:
                time_raw, price_raw, volume_raw = raw_tick[0], raw_tick[1], raw_tick[2]
                explicit_ts_utc, explicit_mkt_time = None, None
            elif isinstance(raw_tick, dict):
                explicit_ts_utc = raw_tick.get("timestampUtc")
                explicit_mkt_time = raw_tick.get("marketTimeKarachi")
                time_raw = raw_tick.get("time")
                price_raw = raw_tick.get("price")
                volume_raw = raw_tick.get("volume")
            else:
                raise ValueError(f"Unsupported raw intraday tick format: {type(raw_tick).__name__}")

            ts_utc_str, mkt_time_str, date_pkt_str = _resolve_tick_timestamps(
                explicit_ts_utc=explicit_ts_utc,
                explicit_mkt_time=explicit_mkt_time,
                time_raw=time_raw,
                fallback_date=fallback_date,
                explicit_date_pkt=trading_date_pkt,
            )

            normalized.append({
                "symbol": norm_symbol,
                "sequenceId": seq_id,
                "timestampUtc": ts_utc_str,
                "marketTimeKarachi": mkt_time_str,
                "tradingDatePkt": date_pkt_str,
                "price": _coerce_optional_float(price_raw),
                "volume": _coerce_optional_int(volume_raw),
            })

        return normalized


def normalize_eod_bars(
    symbol: str,
    raw_bars: List[Any],
    source: str = "psx-dps",
    fetched_at_utc: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Module-level delegate to StorageManager.normalize_eod_bars."""
    return StorageManager.normalize_eod_bars(
        symbol=symbol,
        raw_bars=raw_bars,
        source=source,
        fetched_at_utc=fetched_at_utc,
    )


def normalize_intraday_ticks(
    symbol: str,
    raw_ticks: List[Any],
    trading_date_pkt: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Module-level delegate to StorageManager.normalize_intraday_ticks."""
    return StorageManager.normalize_intraday_ticks(
        symbol=symbol,
        raw_ticks=raw_ticks,
        trading_date_pkt=trading_date_pkt,
    )

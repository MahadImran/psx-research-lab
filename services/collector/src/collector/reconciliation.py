"""
PSX End-Of-Day (EOD) Reconciliation Module.
Reconciles preliminary intraday observations and prior revisions with official PSX datewise settlement bars.
Flags price adjustments, revisions, and anomalies while preserving nullable high/low fields and revision history.
"""

from datetime import datetime, timezone
import hashlib
import json
import logging
import math
from typing import Any, Dict, List, Optional

from .quarantine import QuarantineAuditor
from .storage import _coerce_optional_float, _coerce_optional_int

logger = logging.getLogger(__name__)


def _is_valid_price(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _is_valid_volume(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


class EODReconciler:
    def __init__(self, source_name: str = "psx-dps"):
        self.source_name = source_name

    def reconcile_trading_day(
        self,
        trading_date: str,
        official_records: List[Dict[str, Any]],
        preliminary_snapshots: Optional[List[Dict[str, Any]]] = None,
        previous_bars: Optional[List[Dict[str, Any]]] = None,
        fetched_at_utc: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Reconciles official POST /historical records with preliminary snapshot observations
        and optional prior canonical bar revisions.
        Preserves nullable high/low (never fabricates missing OHLC bounds) and retains prior
        revisions in `revisionHistory` whenever a bar changes.
        """
        prelim_map: Dict[str, Dict[str, Any]] = {}
        if preliminary_snapshots:
            for obs in preliminary_snapshots:
                sym = str(obs.get("symbol", "") or "").strip().upper()
                if sym:
                    prelim_map[sym] = obs

        prev_map: Dict[str, Dict[str, Any]] = {}
        if previous_bars:
            for bar in previous_bars:
                sym = str(bar.get("symbol", "") or "").strip().upper()
                if sym:
                    prev_map[sym] = bar

        daily_bars: List[Dict[str, Any]] = []
        discrepancies: List[Dict[str, Any]] = []
        revision_history: List[Dict[str, Any]] = []
        quarantined_count = 0
        revisions_count = 0
        now_utc = fetched_at_utc or datetime.now(timezone.utc).isoformat()

        for raw_bar in official_records:
            symbol = str(raw_bar.get("symbol", "") or "").strip().upper()
            if not symbol:
                continue

            open_val = _coerce_optional_float(raw_bar.get("open"))
            high_val = _coerce_optional_float(raw_bar.get("high"))
            low_val = _coerce_optional_float(raw_bar.get("low"))
            close_raw = raw_bar.get("close") if "close" in raw_bar else raw_bar.get("current")
            close_val = _coerce_optional_float(close_raw)
            vol_val = _coerce_optional_int(raw_bar.get("volume"))

            # Audit through quarantine rules (including tradingDate and fetchedAtUtc)
            bar_candidate = {
                "source": self.source_name,
                "symbol": symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": vol_val,
                "fetchedAtUtc": now_utc,
            }
            is_valid, failure_reason = QuarantineAuditor.audit_daily_bar(bar_candidate)
            if not is_valid:
                quarantined_count += 1

            revision = 0
            prior_bar = prev_map.get(symbol)
            if prior_bar is not None:
                prev_rev = prior_bar.get("revision", 0)
                base_rev = int(prev_rev) if isinstance(prev_rev, int) and not isinstance(prev_rev, bool) and prev_rev >= 0 else 0
                prev_close = _coerce_optional_float(prior_bar.get("close"))
                prev_open = _coerce_optional_float(prior_bar.get("open"))
                prev_high = _coerce_optional_float(prior_bar.get("high"))
                prev_low = _coerce_optional_float(prior_bar.get("low"))
                prev_vol = _coerce_optional_int(prior_bar.get("volume"))
                changed = (
                    prev_open != open_val
                    or prev_high != high_val
                    or prev_low != low_val
                    or prev_close != close_val
                    or prev_vol != vol_val
                )
                if changed:
                    revision = base_rev + 1
                    revisions_count += 1
                    revision_history.append({
                        "symbol": symbol,
                        "tradingDate": trading_date,
                        "supersededRevision": base_rev,
                        "newRevision": revision,
                        "previousBar": dict(prior_bar),
                        "recordedAtUtc": now_utc,
                    })
                else:
                    revision = base_rev

            # Check comparison against preliminary snapshot when both sides are valid
            prelim = prelim_map.get(symbol)
            if prelim and is_valid:
                prelim_close_raw = prelim.get("current") if "current" in prelim else prelim.get("close")
                prelim_close = _coerce_optional_float(prelim_close_raw)
                prelim_vol = _coerce_optional_int(prelim.get("volume"))

                if _is_valid_price(prelim_close) and _is_valid_volume(prelim_vol):
                    diff_price = abs(close_val - prelim_close)
                    diff_vol = abs(vol_val - prelim_vol)

                    if diff_price > 0.01 or diff_vol > 0:
                        if revision == 0:
                            revision = 1
                            revisions_count += 1
                        discrepancies.append({
                            "symbol": symbol,
                            "prelim_close": prelim_close,
                            "settlement_close": close_val,
                            "diff_price": round(diff_price, 4),
                            "prelim_volume": prelim_vol,
                            "settlement_volume": vol_val,
                            "type": "SETTLEMENT_PRICE_ADJUSTMENT" if diff_price > 0.01 else "VOLUME_RECONCILIATION",
                        })
                        revision_history.append({
                            "symbol": symbol,
                            "tradingDate": trading_date,
                            "supersededRevision": max(0, revision - 1),
                            "newRevision": revision,
                            "preliminarySnapshot": dict(prelim),
                            "recordedAtUtc": now_utc,
                        })

            # Deterministic content hash excluding volatile fetch timestamp
            canonical_bar = {
                "source": self.source_name,
                "symbol": symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": vol_val,
                "revision": revision,
            }
            bar_hash = hashlib.sha256(
                json.dumps(canonical_bar, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
            ).hexdigest()

            daily_bars.append({
                "source": self.source_name,
                "symbol": symbol,
                "tradingDate": trading_date,
                "open": open_val,
                "high": high_val,
                "low": low_val,
                "close": close_val,
                "volume": vol_val,
                "revision": revision,
                "dataGrade": QuarantineAuditor.classify_bar_grade(bar_candidate, is_valid),
                "isQuarantined": not is_valid,
                "quarantineReason": failure_reason,
                "hash": bar_hash,
                "fetchedAtUtc": now_utc,
            })

        canonical_payload = [
            {k: v for k, v in bar.items() if k != "fetchedAtUtc"}
            for bar in daily_bars
        ]
        payload_bytes = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        payload_sha256 = hashlib.sha256(payload_bytes).hexdigest()

        return {
            "tradingDate": trading_date,
            "source": self.source_name,
            "generatedAtUtc": now_utc,
            "totalSymbols": len(daily_bars),
            "revisionsCount": revisions_count,
            "quarantinedCount": quarantined_count,
            "discrepanciesCount": len(discrepancies),
            "discrepancies": discrepancies,
            "revisionHistory": revision_history,
            "payloadSha256": payload_sha256,
            "bars": daily_bars,
        }

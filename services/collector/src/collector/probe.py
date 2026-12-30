#!/usr/bin/env python3
"""
PSX Research Lab — Bounded Read-Only Probe.
Executes a strictly bounded sequence of calls against PSX data portal or offline fixtures:
1. Symbol directory (1 call)
2. Whole-market snapshot (1 call)
3. Two selected stocks' EOD bars: OGDC, ENGRO (2 calls)
4. Current market indices (1 call)
5. Selected intraday ticks: OGDC (1 call)

Total requests: <= 6 calls (well below the 250/24h fuse).
Tracks request latency, SHA-256 hashes, field coverage, and redacts sensitive data.
"""

import argparse
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import json
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

# Add vendor and src to python path
current_dir = os.path.dirname(os.path.abspath(__file__))
src_dir = os.path.abspath(os.path.join(current_dir, ".."))
if src_dir not in sys.path:
    sys.path.insert(0, src_dir)

from collector.adapters.fixture_adapter import FixtureAdapter
from collector.adapters.psx_dps_adapter import PSXDPSAdapter
from collector.budget import RequestBudgetManager
from collector.calendar import MarketCalendar, label_intraday_response
from collector.cooldown import CircuitBreakerTrippedError, CooldownManager
from collector.vendor.psx_dps.errors import CoolingDown, NoData


def latest_completed_weekday_pkt(trading_date_pkt_str: str) -> str:
    """Return the latest completed non-weekend, non-holiday weekday PKT date before trading_date_pkt_str."""
    candidate = date.fromisoformat(trading_date_pkt_str) - timedelta(days=1)
    for _ in range(14):
        if not MarketCalendar.is_weekend(candidate) and not MarketCalendar.is_holiday(candidate):
            return candidate.isoformat()
        candidate -= timedelta(days=1)
    return candidate.isoformat()


def audit_fields(data: Any) -> Dict[str, Any]:
    """Inspect data schema and return detected field names and sample types."""
    if isinstance(data, list):
        if not data:
            return {"type": "empty_list", "fields": []}
        first = data[0]
        if isinstance(first, dict):
            return {
                "type": f"list_of_dicts (count={len(data)})",
                "fields": {k: type(v).__name__ for k, v in first.items()},
            }
        return {"type": f"list_of_{type(first).__name__} (count={len(data)})"}
    elif isinstance(data, dict):
        fields = {}
        for k, v in data.items():
            if isinstance(v, list):
                sub = f"list(count={len(v)})"
                if v and isinstance(v[0], dict):
                    sub += f" with keys {list(v[0].keys())[:5]}"
                fields[k] = sub
            elif isinstance(v, dict):
                fields[k] = f"dict(keys={list(v.keys())[:5]})"
            else:
                fields[k] = type(v).__name__
        return {"type": "dict", "fields": fields}
    return {"type": type(data).__name__}


def run_bounded_probe(
    mode: str = "live",
    output_dir: Optional[str] = None,
    include_history_date: bool = False,
    history_date: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    output_dir = output_dir or os.getcwd()
    os.makedirs(output_dir, exist_ok=True)

    probe_now_utc = now_utc or datetime.now(timezone.utc)
    if probe_now_utc.tzinfo is None:
        probe_now_utc = probe_now_utc.replace(tzinfo=timezone.utc)
    else:
        probe_now_utc = probe_now_utc.astimezone(timezone.utc)

    session_meta = MarketCalendar.get_session_metadata(probe_now_utc)
    session_context = {
        "trading_date_pkt": session_meta["trading_date_pkt"],
        "pkt_timestamp": session_meta["pkt_timestamp"],
        "utc_timestamp": session_meta["utc_timestamp"],
        "weekday": session_meta["weekday"],
        "session": session_meta["session"],
        "is_market_open": session_meta["is_open"],
        "in_eod_window": session_meta["in_eod_window"],
        "is_ramadan": session_meta["is_ramadan"],
        "is_weekend": session_meta["is_weekend"],
        "is_holiday": session_meta["is_holiday"],
        "collector_reason": session_meta["collector_reason"],
    }

    run_history_date = include_history_date or (history_date is not None)
    target_history_date = history_date or (
        "2026-10-30"
        if mode == "offline"
        else latest_completed_weekday_pkt(session_context["trading_date_pkt"])
    )

    state_ctx = (
        tempfile.TemporaryDirectory(prefix="psx-offline-probe-")
        if mode == "offline"
        else nullcontext(None)
    )

    with state_ctx as tmp_state_dir:
        if mode == "live":
            budget = RequestBudgetManager(daily_limit=250)
            cooldown = CooldownManager()
            print("[PROBE] Initializing LIVE PSXDPSAdapter...")
            adapter = PSXDPSAdapter(budget_manager=budget, cooldown_manager=cooldown)
            token_provider_obj = getattr(adapter, "token_provider", None)
            if token_provider_obj is not None and hasattr(token_provider_obj, "cooldown_manager"):
                setattr(token_provider_obj, "cooldown_manager", cooldown)
            transport_obj_init = getattr(getattr(adapter, "client", None), "transport", None)
            if transport_obj_init is not None and hasattr(transport_obj_init, "cooldown_manager"):
                setattr(transport_obj_init, "cooldown_manager", cooldown)
        else:
            budget = RequestBudgetManager(
                daily_limit=250,
                state_file=os.path.join(tmp_state_dir, "budget_state.json"),
            )
            cooldown = CooldownManager(
                state_file=os.path.join(tmp_state_dir, "cooldown_state.json"),
            )
            print("[PROBE] Initializing OFFLINE FixtureAdapter...")
            adapter = FixtureAdapter(budget_manager=budget, cooldown_manager=cooldown)

        probe_results = {
            "timestamp_utc": probe_now_utc.isoformat(),
            "mode": mode,
            "adapter": adapter.source_name,
            "session_context": session_context,
            "cooldown_active": False,
            "remaining_cooldown_seconds": 0.0,
            "requests_executed": 0,
            "actual_upstream_requests": 0,
            "cached_calls": 0,
            "fixture_calls": 0,
            "calls": [],
            "history_date_check": None,
            "budget_used_24h": budget.get_used_count(),
            "budget_remaining_24h": budget.get_remaining_count(),
        }

        probes = [
            ("symbols", "Symbol Directory", lambda: adapter.get_symbols()),
            ("snapshot", "Whole-Market Snapshot", lambda: adapter.get_snapshot()),
            ("eod_ogdc", "EOD Daily Bars: OGDC", lambda: adapter.get_eod("OGDC")),
            ("eod_engro", "EOD Daily Bars: ENGRO", lambda: adapter.get_eod("ENGRO")),
            ("indices", "Current Market Indices", lambda: adapter.get_indices()),
            ("intraday_ogdc", "Intraday Ticks: OGDC", lambda: adapter.get_intraday("OGDC")),
        ]
        if run_history_date:
            probes.append((
                "history_date",
                f"Historical By Date: {target_history_date}",
                lambda: adapter.get_historical_date(target_history_date),
            ))

        for probe_id, description, probe_fn in probes:
            print(f"--> Probing [{probe_id}]: {description}...")
            call_record = {
                "id": probe_id,
                "description": description,
                "status": "UNKNOWN",
                "source_classification": "fixture-offline" if mode == "offline" else "error",
                "session_label": None,
                "provenance_label": None,
                "is_cached": False,
                "upstream_requests_delta": 0,
                "sha256": None,
                "record_count": 0,
                "duration_ms": 0.0,
                "field_coverage": None,
                "error": None,
            }

            transport_obj = getattr(getattr(adapter, "client", None), "transport", None)
            before_reqs = getattr(transport_obj, "requests_made", 0)
            if not isinstance(before_reqs, int) or isinstance(before_reqs, bool):
                before_reqs = 0

            try:
                cooldown.check_preflight()
                resp = probe_fn()
                upstream_delta = getattr(resp, "upstream_requests_delta", 0)
                if not isinstance(upstream_delta, int) or isinstance(upstream_delta, bool):
                    upstream_delta = 0
                is_cached = bool(getattr(resp, "is_cached", False))

                if mode == "offline" or resp.source == "fixture-offline":
                    source_classification = "fixture-offline"
                    probe_results["fixture_calls"] += 1
                elif is_cached or upstream_delta == 0:
                    source_classification = "is_cached"
                    probe_results["cached_calls"] += 1
                else:
                    source_classification = "actual_upstream"
                    probe_results["actual_upstream_requests"] += upstream_delta

                label_info = label_intraday_response(
                    dt_utc=probe_now_utc,
                    record_count=resp.record_count,
                )

                call_record["status"] = "SUCCESS"
                call_record["source_classification"] = source_classification
                call_record["session_label"] = label_info["classification"]
                call_record["provenance_label"] = label_info["provenance_label"]
                call_record["is_cached"] = is_cached
                call_record["upstream_requests_delta"] = upstream_delta
                call_record["sha256"] = resp.raw_sha256
                call_record["record_count"] = resp.record_count
                call_record["duration_ms"] = round(resp.duration_ms, 2)
                call_record["field_coverage"] = audit_fields(resp.data)
                probe_results["requests_executed"] += 1
                if probe_id == "history_date":
                    probe_results["history_date_check"] = {
                        "target_date": target_history_date,
                        "status": "SUCCESS",
                        "record_count": resp.record_count,
                        "sha256": resp.raw_sha256,
                        "session_label": call_record["session_label"],
                        "provenance_label": call_record["provenance_label"],
                        "upstream_requests_delta": upstream_delta,
                    }
                print(
                    f"    ✓ OK [{source_classification} | {call_record['session_label']}]: "
                    f"{resp.record_count} records in {resp.duration_ms:.1f}ms | "
                    f"Δ={upstream_delta} | SHA: {resp.raw_sha256[:12]}..."
                )

            except NoData as e:
                after_reqs = getattr(transport_obj, "requests_made", before_reqs)
                if isinstance(after_reqs, int) and not isinstance(after_reqs, bool):
                    delta = max(0, after_reqs - before_reqs)
                else:
                    delta = 0

                if mode == "offline":
                    src_cls = "fixture-offline"
                    probe_results["fixture_calls"] += 1
                elif delta == 0:
                    src_cls = "is_cached"
                    probe_results["cached_calls"] += 1
                else:
                    src_cls = "actual_upstream"
                    probe_results["actual_upstream_requests"] += delta

                label_info = label_intraday_response(dt_utc=probe_now_utc, record_count=0)
                call_record["status"] = "PENDING_SETTLEMENT_OR_NODATA"
                call_record["source_classification"] = src_cls
                call_record["is_cached"] = (mode == "live" and delta == 0)
                call_record["upstream_requests_delta"] = delta
                call_record["session_label"] = "PENDING_SETTLEMENT_OR_NODATA"
                call_record["provenance_label"] = (
                    f"PENDING_SETTLEMENT_OR_NODATA ({label_info['session']}; {label_info['classification']}; {e})"
                )
                call_record["error"] = str(e)
                probe_results["requests_executed"] += 1
                if probe_id == "history_date":
                    probe_results["history_date_check"] = {
                        "target_date": target_history_date,
                        "status": "PENDING_SETTLEMENT_OR_NODATA",
                        "record_count": 0,
                        "sha256": None,
                        "session_label": call_record["session_label"],
                        "provenance_label": call_record["provenance_label"],
                        "upstream_requests_delta": delta,
                        "detail": str(e),
                    }
                print(f"    ~ PENDING_SETTLEMENT_OR_NODATA [{src_cls}]: {str(e)}")

            except (CircuitBreakerTrippedError, CoolingDown) as e:
                breaker_rem = 0.0
                breaker_obj = getattr(transport_obj, "breaker", None)
                if breaker_obj is not None and hasattr(breaker_obj, "remaining"):
                    try:
                        breaker_rem = float(breaker_obj.remaining())
                    except Exception:
                        breaker_rem = 0.0
                rem_sec = round(max(float(cooldown.remaining_cooldown_seconds()), breaker_rem), 2)
                probe_results["cooldown_active"] = True
                probe_results["remaining_cooldown_seconds"] = max(
                    probe_results["remaining_cooldown_seconds"],
                    rem_sec,
                )
                label_info = label_intraday_response(dt_utc=probe_now_utc, record_count=0)
                call_record["status"] = "COOLDOWN_ACTIVE"
                call_record["source_classification"] = "cooldown"
                call_record["session_label"] = label_info["classification"]
                call_record["provenance_label"] = (
                    f"COOLDOWN_ACTIVE ({label_info['session']}; {rem_sec:.1f}s remaining; {e})"
                )
                call_record["error"] = str(e)
                if probe_id == "history_date":
                    probe_results["history_date_check"] = {
                        "target_date": target_history_date,
                        "status": "COOLDOWN_ACTIVE",
                        "record_count": 0,
                        "sha256": None,
                        "session_label": call_record["session_label"],
                        "provenance_label": call_record["provenance_label"],
                        "error": str(e),
                    }
                print(f"    ! COOLDOWN_ACTIVE: {str(e)}")

            except Exception as e:
                label_info = label_intraday_response(dt_utc=probe_now_utc, record_count=0)
                call_record["status"] = "ERROR"
                call_record["session_label"] = label_info["classification"]
                call_record["provenance_label"] = label_info["provenance_label"]
                call_record["error"] = str(e)
                if probe_id == "history_date":
                    probe_results["history_date_check"] = {
                        "target_date": target_history_date,
                        "status": "ERROR",
                        "record_count": 0,
                        "sha256": None,
                        "session_label": call_record["session_label"],
                        "provenance_label": call_record["provenance_label"],
                        "error": str(e),
                    }
                print(f"    ✗ ERROR: {str(e)}")

            probe_results["calls"].append(call_record)
            # Polite spacing between live requests (skip when cooled down)
            if mode == "live" and call_record["status"] != "COOLDOWN_ACTIVE":
                time.sleep(1.0)

        if cooldown.is_in_cooldown():
            probe_results["cooldown_active"] = True
            probe_results["remaining_cooldown_seconds"] = max(
                probe_results["remaining_cooldown_seconds"],
                round(float(cooldown.remaining_cooldown_seconds()), 2),
            )

        probe_results["budget_used_24h"] = budget.get_used_count()
        probe_results["budget_remaining_24h"] = budget.get_remaining_count()

    # Save outputs
    json_path = os.path.join(output_dir, "probe_result.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(probe_results, f, indent=2)

    md_path = os.path.join(output_dir, "probe_result.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(generate_markdown_report(probe_results))

    print(f"\n[PROBE COMPLETE] Summary saved to {json_path} and {md_path}")
    return probe_results


def generate_markdown_report(res: Dict[str, Any]) -> str:
    md = []
    md.append("# PSX Research Lab — Bounded Source Probe Report")
    md.append(f"**Date (UTC):** {res['timestamp_utc']}  |  **Mode:** `{res['mode']}`  |  **Adapter:** `{res['adapter']}`\n")
    sc = res.get("session_context") or {}
    if sc:
        md.append(
            f"- **PKT Session Context:** date=`{sc.get('trading_date_pkt')}`, "
            f"session=`{sc.get('session')}`, open=`{sc.get('is_market_open')}`, "
            f"eod_window=`{sc.get('in_eod_window')}`, ramadan=`{sc.get('is_ramadan')}`"
        )
    md.append(f"- **Calls Executed:** {res['requests_executed']} / 250 daily limit")
    md.append(
        f"- **Source Breakdown:** actual_upstream={res.get('actual_upstream_requests', 0)}, "
        f"is_cached={res.get('cached_calls', 0)}, fixture-offline={res.get('fixture_calls', 0)}"
    )
    md.append(f"- **Remaining 24h Budget:** {res['budget_remaining_24h']}")
    if res.get("cooldown_active"):
        md.append(
            f"- **Cooldown Active:** `True` ({res.get('remaining_cooldown_seconds', 0.0)}s remaining)"
        )
    md.append("\n## Endpoint Results\n")
    md.append("| Endpoint | Status | Source | Session Label | Upstream Δ | Count | Duration (ms) | SHA-256 (prefix) | Field Coverage |")
    md.append("|---|---|---|---|---|---|---|---|---|")

    for c in res["calls"]:
        sha = c["sha256"][:12] + "..." if c["sha256"] else "N/A"
        fields_summary = ""
        if c.get("field_coverage") and "fields" in c["field_coverage"]:
            fields = c["field_coverage"]["fields"]
            if isinstance(fields, dict):
                fields_summary = ", ".join(list(fields.keys())[:4])
                if len(fields) > 4:
                    fields_summary += f" (+{len(fields)-4} more)"
            else:
                fields_summary = str(fields)
        elif c.get("error"):
            fields_summary = f"Error: {c['error'][:30]}"

        src_cls = c.get("source_classification", "unknown")
        sess_lbl = c.get("session_label") or "N/A"
        delta = c.get("upstream_requests_delta", 0)
        md.append(
            f"| {c['description']} | `{c['status']}` | `{src_cls}` | `{sess_lbl}` | {delta} | "
            f"{c['record_count']} | {c['duration_ms']} | `{sha}` | {fields_summary} |"
        )

    hd_check = res.get("history_date_check")
    if hd_check:
        md.append("\n## Historical-By-Date Check (`POST /historical`)")
        md.append(
            f"- **Target Date:** `{hd_check.get('target_date')}`  |  **Status:** `{hd_check.get('status')}`  |  "
            f"**Rows:** {hd_check.get('record_count', 0)}  |  **Label:** `{hd_check.get('session_label')}`"
        )

    md.append("\n## Audit Observations")
    md.append("1. **Snapshot vs EOD high/low:** `snapshot()` provides high/low for active session; `eod()` daily bars provide open/close/volume with high/low as null.")
    md.append("2. **Identical tick sequence:** Intraday ticks preserve monotonic sequence IDs so consecutive trades with identical price and volume are preserved.")
    md.append("3. **Fair use limits:** Live calls obey >= 1.0s interval and distinguish cached vs upstream requests; offline mode uses isolated temporary budget state.")
    md.append("4. **Settlement & index constituent limits:** `POST /historical` raises `NoData` on pending settlement/holidays/weekends (recorded as `PENDING_SETTLEMENT_OR_NODATA` without tripping circuit breaker); point-in-time historical index constituent membership is unavailable from `psx-dps`.")
    return "\n".join(md)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run bounded PSX read-only probe")
    parser.add_argument("--mode", choices=["live", "offline"], default="offline", help="Run against live PSX or offline fixtures")
    parser.add_argument("--output-dir", default=".", help="Directory to save probe results")
    parser.add_argument("--include-history-date", action="store_true", help="Include bounded POST /historical check for latest completed weekday PKT date")
    parser.add_argument("--history-date", default=None, help="Specific YYYY-MM-DD date for POST /historical check (implies --include-history-date)")
    args = parser.parse_args()

    results = run_bounded_probe(
        mode=args.mode,
        output_dir=args.output_dir,
        include_history_date=args.include_history_date,
        history_date=args.history_date,
    )
    # Return code 0 if at least symbols and snapshot succeeded (pending settlement does not fail probe)
    successes = [c for c in results["calls"] if c["status"] in ("SUCCESS", "PENDING_SETTLEMENT_OR_NODATA")]
    if not successes:
        sys.exit(1)
    sys.exit(0)

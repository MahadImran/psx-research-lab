"""
PSX DPS Source Adapter.
Wraps the pinned umairsandhu/psx-dps client with request budgeting,
session token extraction, circuit breaking, and SHA-256 raw hashing.
"""

from datetime import datetime, timezone
import math
import os
import time
from typing import Any, Dict, List, Optional
from .base import PSXSourceAdapter, UpstreamResponse
from ..budget import BudgetExceededError as LocalBudgetExceededError
from ..budget import RequestBudgetManager
from ..cooldown import CooldownManager, CircuitBreakerTrippedError
from ..persistent_budget import BudgetExceededError, LeaseConflictError, RemoteStateError
from ..session_token import PSXTokenProvider
from ..vendor.psx_dps.client import Client as DPSClient
from ..vendor.psx_dps.errors import NoData, UnknownSymbol, UpstreamError, RateLimited
from ..vendor.psx_dps import transport

# Ensure reliable health probe route across PSX infrastructure
transport.PROBE_PATH = os.environ.get("PSX_PROBE_PATH", "/indices")

# Canonical ticker aliases on PSX (e.g. corporate mergers/restructurings)
TICKER_ALIASES = {
    "ENGRO": "ENGROH",
}


def _parse_optional_float(value: Any) -> Optional[float]:
    """Parse a raw value to a finite float, returning None when missing or invalid."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).replace(",", "").strip()
    if not text:
        return None
    try:
        parsed = float(text)
    except (ValueError, TypeError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_optional_int(value: Any) -> Optional[int]:
    """Parse a raw value to an int, returning None when missing or invalid."""
    parsed = _parse_optional_float(value)
    if parsed is None:
        return None
    return int(parsed)


class PSXDPSAdapter(PSXSourceAdapter):
    ENDPOINT_INVENTORY: Dict[str, Dict[str, Any]] = {
        "get_symbols": {
            "method": "GET",
            "upstream_path": "/symbols",
            "fallback_path": "/indices/ALLSHR",
            "cache_ttl_seconds": 86400,
            "limitations": "Excludes debt instruments by default; ALLSHR fallback only covers ALLSHR constituents.",
        },
        "get_snapshot": {
            "method": "GET",
            "upstream_path": "/market-watch",
            "fallback_path": "/indices/ALLSHR",
            "cache_ttl_open_seconds": 60,
            "cache_ttl_closed_seconds": "until_next_open_max_21600",
            "limitations": "Active market-watch board; ALLSHR fallback omits open/high/low/ldcp and preserves None for unparseable fields.",
        },
        "get_eod": {
            "method": "GET",
            "upstream_path": "/timeseries/eod/{symbol}",
            "cache_ttl_open_seconds": 21600,
            "cache_ttl_closed_seconds": "until_next_open_max_21600",
            "limitations": "Returns date, open, close, volume (~5y); lacks high/low fields (GRADE_B).",
        },
        "get_indices": {
            "method": "GET",
            "upstream_path": "/indices",
            "cache_ttl_open_seconds": 60,
            "cache_ttl_closed_seconds": "until_next_open_max_21600",
            "limitations": "HTML table fragment; auxiliary rows may omit or zero High/Low strings.",
        },
        "get_intraday": {
            "method": "GET",
            "upstream_path": "/timeseries/int/{symbol}",
            "cache_ttl_open_seconds": 60,
            "cache_ttl_closed_seconds": "until_next_open_max_21600",
            "limitations": "Current-session ticks only; off-session returns prior session ticks; no per-tick turnover field.",
        },
        "get_historical_date": {
            "method": "POST",
            "upstream_path": "/historical",
            "cache_ttl_open_seconds": 300,
            "cache_ttl_closed_seconds": 86400,
            "limitations": "Market-wide daily settlement snapshot for a given date; raises NoData on pending settlement, holidays, or weekends.",
        },
        "get_index_constituents": {
            "method": "GET",
            "upstream_path": "/indices/{code}",
            "cache_ttl_open_seconds": 60,
            "cache_ttl_closed_seconds": "until_next_open_max_21600",
            "limitations": "Current index constituent snapshot table only; historical point-in-time constituent membership is UNAVAILABLE from psx-dps.",
        },
    }

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        budget_manager: Optional[RequestBudgetManager] = None,
        cooldown_manager: Optional[CooldownManager] = None,
        token_provider: Optional[PSXTokenProvider] = None,
        min_interval_seconds: float = 1.0,
        timeout_seconds: float = 15.0,
        single_response_limit: Optional[int] = None,
    ):
        super().__init__(source_name="psx-dps")
        self.budget_manager = budget_manager or RequestBudgetManager()
        self.cooldown_manager = cooldown_manager or CooldownManager(coordinator=self.budget_manager)
        self.token_provider = token_provider or PSXTokenProvider(
            budget_recorder=self.budget_manager, single_response_limit=single_response_limit,
        )
        self.min_interval_seconds = min_interval_seconds
        self.timeout_seconds = timeout_seconds

        # Initialize underlying DPS client with fair use settings
        self.client = DPSClient(
            cache_dir=cache_dir,
            min_interval=min_interval_seconds,
            daily_budget=250,
            timeout=timeout_seconds,
            retries=2,
            respect_cooldown=True,
        )
        self.client.transport.token_provider = self.token_provider
        self.client.transport.budget_recorder = self.budget_manager
        if single_response_limit is not None:
            self.client.transport.single_response_limit = single_response_limit
            self.client.transport.cooldown_manager = self.cooldown_manager
            self.token_provider.cooldown_manager = self.cooldown_manager
        self.token_provider.budget_recorder = self.budget_manager

    def describe_capabilities(self) -> Dict[str, Any]:
        """Document supported methods, caching TTLs, rate limits, and known limitations."""
        capabilities = super().describe_capabilities()
        capabilities.update({
            "mode": "live",
            "vendor_package": "umairsandhu/psx-dps",
            "vendor_commit_pin": "02001d8b744aeabe284513cd6a9898d7f7189561",
            "vendor_license": "MIT",
            "rate_limits": {
                "min_interval_seconds": self.min_interval_seconds,
                "daily_budget_24h": self.budget_manager.daily_limit,
                "timeout_seconds": self.timeout_seconds,
                "respect_cooldown": True,
            },
            "known_limitations": [
                "eod lacks high/low fields (GRADE_B daily bars); high and low remain None.",
                "intraday is current-session only; off-session returns prior session ticks without per-tick turnover.",
                "index_constituents returns current snapshot table only; historical point-in-time constituent membership and delisted symbols are UNAVAILABLE from psx-dps.",
                "history_by_date (POST /historical) raises NoData on pending settlement, holidays, or weekends.",
                "psxdata and PSXpert are NOT implemented or verified.",
            ],
            "unimplemented_sources": {
                "psxdata": "unimplemented/unaudited secondary candidate (github.com/psxdata/psxdata)",
                "PSXpert": "quarantined/unaudited historical seed (github.com/MuHamzaSheikh/PSXpert)",
            },
        })
        return capabilities

    def _clear_transport_response(self):
        transport_obj = getattr(self.client, "transport", None)
        if isinstance(transport_obj, transport.Transport):
            transport_obj.clear_response_body()

    def _execute_bounded_call(self, endpoint_name: str, call_fn) -> UpstreamResponse:
        # 1. Circuit breaker preflight
        self.cooldown_manager.check_preflight()

        # 2. Upstream persistent budget check & reservation
        self.budget_manager.record_request(endpoint_name)

        transport_obj = getattr(self.client, "transport", None)
        before_requests = getattr(transport_obj, "requests_made", 0)
        if not isinstance(before_requests, int) or isinstance(before_requests, bool):
            before_requests = 0

        self._clear_transport_response()
        start_time = time.time()
        try:
            data = call_fn()
            duration_ms = (time.time() - start_time) * 1000
            response_body = getattr(transport_obj, "last_response_body", None)
            raw_bytes = None
            headers = None
            if isinstance(response_body, transport.ResponseBody):
                raw_bytes = response_body.raw_bytes
                if response_body.content_type:
                    headers = {"Content-Type": response_body.content_type}

            after_requests = getattr(transport_obj, "requests_made", before_requests)
            if isinstance(after_requests, int) and not isinstance(after_requests, bool):
                upstream_requests_delta = max(0, after_requests - before_requests)
            else:
                upstream_requests_delta = 0
            is_cached = upstream_requests_delta == 0

            # Record success on circuit breaker
            self.cooldown_manager.record_success()

            # Record count
            if isinstance(data, list):
                count = len(data)
            elif isinstance(data, dict):
                count = len(data.get("rows", data.get("observations", [data])))
            else:
                count = 1

            # The snapshot wrapper adds a local capture time and session on every parse.
            semantic_data = data
            if endpoint_name == "snapshot" and isinstance(data, dict):
                semantic_data = data.get("rows", data)
            return UpstreamResponse(
                source=self.source_name,
                endpoint=endpoint_name,
                data=data,
                raw_sha256=self.compute_sha256(raw_bytes if raw_bytes is not None else data),
                record_count=count,
                duration_ms=duration_ms,
                is_cached=is_cached,
                status_code=200,
                headers=headers,
                upstream_requests_delta=upstream_requests_delta,
                raw_bytes=raw_bytes,
                semantic_sha256=self.compute_sha256(semantic_data),
            )

        except (BudgetExceededError, LocalBudgetExceededError, LeaseConflictError, RemoteStateError,
                CircuitBreakerTrippedError):
            # A denied reservation is not an upstream outage.
            raise

        except (NoData, UnknownSymbol):
            # Semantic empty/unknown responses (pending settlement, holidays, unknown ticker)
            # must NOT trip CooldownManager as 500 server errors; budget accounting remains recorded.
            raise

        except RateLimited as e:
            duration_ms = (time.time() - start_time) * 1000
            self.cooldown_manager.record_error(status_code=429, retry_after=300, reason=str(e))
            raise

        except UpstreamError as e:
            duration_ms = (time.time() - start_time) * 1000
            err_str = str(e)
            if "404" in err_str:
                self.cooldown_manager.record_error(status_code=404, reason=err_str)
            else:
                self.cooldown_manager.record_error(status_code=503, retry_after=120, reason=err_str)
            raise

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            self.cooldown_manager.record_error(status_code=500, reason=str(e))
            raise

    def get_symbols(self) -> UpstreamResponse:
        """Fetch symbols. If /symbols returns 404, fall back to /indices/ALLSHR."""
        def fetch():
            try:
                return self.client.symbols()
            except UpstreamError:
                self._clear_transport_response()
                constituents = self.client.index_constituents("ALLSHR")
                return [
                    {
                        "symbol": c.get("SYMBOL", ""),
                        "name": c.get("NAME", ""),
                        "sectorName": "ALLSHR",
                        "isETF": False,
                        "isDebt": False,
                    }
                    for c in constituents
                ]
        return self._execute_bounded_call("symbols", fetch)

    def get_snapshot(self) -> UpstreamResponse:
        """Fetch whole market snapshot. If /market-watch returns 404, fall back to ALLSHR."""
        def fetch():
            try:
                return self.client.snapshot()
            except UpstreamError:
                self._clear_transport_response()
                constituents = self.client.index_constituents("ALLSHR")
                rows = []
                for c in constituents:
                    rows.append({
                        "symbol": c.get("SYMBOL", ""),
                        "current": _parse_optional_float(c.get("CURRENT")),
                        "change": _parse_optional_float(c.get("CHANGE")),
                        "volume": _parse_optional_int(c.get("VOLUME")),
                        "name": c.get("NAME", ""),
                    })
                return {
                    "source": "psx-dps-allshr",
                    "captured_at": datetime.now(timezone.utc).isoformat(),
                    "session": "ACTIVE_ALLSHR",
                    "rows": rows,
                }
        return self._execute_bounded_call("snapshot", fetch)

    def get_eod(self, symbol: str) -> UpstreamResponse:
        target_symbol = TICKER_ALIASES.get(symbol.upper(), symbol.upper())
        return self._execute_bounded_call(f"eod/{target_symbol}", lambda: self.client.eod(target_symbol))

    def get_indices(self) -> UpstreamResponse:
        return self._execute_bounded_call("indices", lambda: self.client.indices())

    def get_intraday(self, symbol: str) -> UpstreamResponse:
        target_symbol = TICKER_ALIASES.get(symbol.upper(), symbol.upper())
        return self._execute_bounded_call(f"intraday/{target_symbol}", lambda: self.client.intraday(target_symbol))

    def get_historical_date(
        self,
        trading_date: str,
        *,
        max_data_rows: Optional[int] = None,
        max_columns: Optional[int] = None,
    ) -> UpstreamResponse:
        """Fetch market-wide historical daily bars for a specific date (POST /historical)."""
        return self._execute_bounded_call(
            f"history_date/{trading_date}",
            lambda: self.client.history_by_date(
                trading_date, max_data_rows=max_data_rows, max_columns=max_columns,
            ),
        )

    def get_index_constituents(self, code: str) -> UpstreamResponse:
        """Fetch current index constituent table snapshot (no point-in-time historical membership)."""
        target_code = code.strip().upper()
        return self._execute_bounded_call(
            f"index_constituents/{target_code}",
            lambda: self.client.index_constituents(target_code),
        )

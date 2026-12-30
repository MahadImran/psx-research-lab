"""
Offline Fixture Adapter.
Loads deterministic PSX responses from data/fixtures/ for testing without network requests.
Supports fault injection: 429 Retry-After, 503, duplicate responses, malformed records.
"""

from datetime import datetime, timezone
import json
import os
import tempfile
import time
from typing import Any, Dict, List, Optional
from .base import PSXSourceAdapter, UpstreamResponse
from ..budget import RequestBudgetManager
from ..cooldown import CooldownManager, CircuitBreakerTrippedError
from ..vendor.psx_dps.errors import NoData


class FixtureAdapter(PSXSourceAdapter):
    ENDPOINT_INVENTORY: Dict[str, Dict[str, Any]] = {
        "get_symbols": {
            "method": "FILE",
            "upstream_path": "data/fixtures/symbols.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; not live PSX market data.",
        },
        "get_snapshot": {
            "method": "FILE",
            "upstream_path": "data/fixtures/snapshot.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; not live PSX market data.",
        },
        "get_eod": {
            "method": "FILE",
            "upstream_path": "data/fixtures/eod_bars.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; eod bars omit high/low (GRADE_B).",
        },
        "get_indices": {
            "method": "FILE",
            "upstream_path": "data/fixtures/indices.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; not live PSX market data.",
        },
        "get_intraday": {
            "method": "FILE",
            "upstream_path": "data/fixtures/intraday_ticks.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; current-session shape only.",
        },
        "get_historical_date": {
            "method": "FILE",
            "upstream_path": "data/fixtures/eod_bars.json",
            "cache_ttl_seconds": 0,
            "limitations": "Synthetic offline fixture only; filters eod_bars.json by tradingDate and raises NoData when absent.",
        },
    }

    def __init__(
        self,
        fixtures_dir: Optional[str] = None,
        budget_manager: Optional[RequestBudgetManager] = None,
        cooldown_manager: Optional[CooldownManager] = None
    ):
        super().__init__(source_name="fixture-offline")
        if fixtures_dir:
            self.fixtures_dir = fixtures_dir
        else:
            # Default to monorepo data/fixtures
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../../data/fixtures"))
            self.fixtures_dir = base_dir

        self._temp_state_dir: Optional[tempfile.TemporaryDirectory] = None
        if budget_manager is None or cooldown_manager is None:
            self._temp_state_dir = tempfile.TemporaryDirectory(prefix="psx-fixture-state-")

        self.budget_manager = budget_manager or RequestBudgetManager(
            state_file=os.path.join(self._temp_state_dir.name, "budget_state.json")
        )
        self.cooldown_manager = cooldown_manager or CooldownManager(
            state_file=os.path.join(self._temp_state_dir.name, "cooldown_state.json")
        )
        self.simulate_429: bool = False
        self.simulate_503: bool = False
        self.simulate_malformed: bool = False
        self.simulate_delay_ms: float = 0.0

    def describe_capabilities(self) -> Dict[str, Any]:
        """Document offline fixture endpoints, limits, and non-live caveats."""
        capabilities = super().describe_capabilities()
        capabilities.update({
            "mode": "offline",
            "offline_only": True,
            "rate_limits": {
                "min_interval_seconds": 0.0,
                "daily_budget_24h": self.budget_manager.daily_limit,
                "respect_cooldown": True,
            },
            "known_limitations": [
                "Synthetic offline fixtures only; never use as live market data.",
                "eod fixture bars lack high/low fields (GRADE_B).",
                "psxdata and PSXpert are NOT implemented or verified.",
            ],
            "unimplemented_sources": {
                "psxdata": "unimplemented/unaudited secondary candidate (github.com/psxdata/psxdata)",
                "PSXpert": "quarantined/unaudited historical seed (github.com/MuHamzaSheikh/PSXpert)",
            },
        })
        return capabilities

    def _read_fixture(self, filename: str) -> Any:
        path = os.path.join(self.fixtures_dir, filename)
        if not os.path.exists(path):
            raise FileNotFoundError(f"Fixture file not found: {path}")
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _execute_mock_call(self, endpoint: str, filename: str, filter_fn=None) -> UpstreamResponse:
        # 1. Preflight check circuit breaker cooldown
        self.cooldown_manager.check_preflight()

        # 2. Reserve upstream budget
        self.budget_manager.record_request(endpoint)

        start_time = time.time()
        if self.simulate_delay_ms > 0:
            time.sleep(self.simulate_delay_ms / 1000.0)

        # 3. Fault injection checks
        if self.simulate_429:
            self.cooldown_manager.record_error(status_code=429, retry_after=300, reason="Rate limit simulated")
            data = self._read_fixture("error_429.json")
            duration = (time.time() - start_time) * 1000
            return UpstreamResponse(
                source=self.source_name,
                endpoint=endpoint,
                data=data,
                raw_sha256=self.compute_sha256(data),
                record_count=0,
                duration_ms=duration,
                status_code=429,
                headers={"Retry-After": "300"},
            )

        if self.simulate_503:
            self.cooldown_manager.record_error(status_code=503, retry_after=120, reason="Service unavailable simulated")
            data = self._read_fixture("error_503.json")
            duration = (time.time() - start_time) * 1000
            return UpstreamResponse(
                source=self.source_name,
                endpoint=endpoint,
                data=data,
                raw_sha256=self.compute_sha256(data),
                record_count=0,
                duration_ms=duration,
                status_code=503,
            )

        if self.simulate_malformed:
            data = self._read_fixture("malformed.json")
            duration = (time.time() - start_time) * 1000
            return UpstreamResponse(
                source=self.source_name,
                endpoint=endpoint,
                data=data,
                raw_sha256=self.compute_sha256(data),
                record_count=len(data.get("observations", [])),
                duration_ms=duration,
                status_code=200,
            )

        # Normal successful read
        data = self._read_fixture(filename)
        if filter_fn is not None:
            data = filter_fn(data)
            if not data:
                raise NoData(f"{endpoint}: no rows in offline fixture")
        self.cooldown_manager.record_success()
        duration = (time.time() - start_time) * 1000

        count = len(data) if isinstance(data, list) else len(data.get("observations", []))
        return UpstreamResponse(
            source=self.source_name,
            endpoint=endpoint,
            data=data,
            raw_sha256=self.compute_sha256(data),
            record_count=count,
            duration_ms=duration,
            status_code=200,
        )

    def get_symbols(self) -> UpstreamResponse:
        return self._execute_mock_call("symbols", "symbols.json")

    def get_snapshot(self) -> UpstreamResponse:
        return self._execute_mock_call("snapshot", "snapshot.json")

    def get_eod(self, symbol: str) -> UpstreamResponse:
        return self._execute_mock_call(f"eod/{symbol}", "eod_bars.json")

    def get_indices(self) -> UpstreamResponse:
        return self._execute_mock_call("indices", "indices.json")

    def get_intraday(self, symbol: str) -> UpstreamResponse:
        return self._execute_mock_call(f"intraday/{symbol}", "intraday_ticks.json")

    def get_historical_date(self, trading_date: str) -> UpstreamResponse:
        """Fetch synthetic market-wide historical bars for a specific date from offline fixtures."""
        target_date = str(trading_date).strip()
        return self._execute_mock_call(
            f"history_date/{target_date}",
            "eod_bars.json",
            filter_fn=lambda rows: [
                row for row in rows if isinstance(row, dict) and row.get("tradingDate") == target_date
            ],
        )

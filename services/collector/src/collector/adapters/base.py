"""
Abstract Base Adapter for PSX Data Sources.
Enforces typed output, raw payload hashing, and uniform error semantics.
"""

from abc import ABC, abstractmethod
import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
import hashlib
import json


@dataclass
class UpstreamResponse:
    """Parsed response with exact body bytes when the source made them available.

    With no raw_bytes, raw_sha256 may hold a legacy parsed-data digest.
    """

    source: str
    endpoint: str
    data: Any
    raw_sha256: str
    record_count: int
    duration_ms: float
    is_cached: bool = False
    status_code: int = 200
    headers: Optional[Dict[str, str]] = None
    upstream_requests_delta: int = 0
    raw_bytes: Optional[bytes] = field(default=None, repr=False)
    semantic_sha256: Optional[str] = None


class PSXSourceAdapter(ABC):
    """Abstract base class for all PSX market data adapters."""

    ENDPOINT_INVENTORY: Dict[str, Dict[str, Any]] = {}

    def __init__(self, source_name: str):
        self.source_name = source_name

    def describe_capabilities(self) -> Dict[str, Any]:
        """Return endpoint inventory, rate limits, caching policy, and caveats."""
        return {
            "source_name": self.source_name,
            "adapter_class": type(self).__name__,
            "endpoints": copy.deepcopy(self.ENDPOINT_INVENTORY),
        }

    @staticmethod
    def compute_sha256(data: Any) -> str:
        """Compute SHA-256 hash of data representation."""
        if isinstance(data, (bytes, bytearray)):
            return hashlib.sha256(data).hexdigest()
        serialized = json.dumps(data, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(serialized).hexdigest()

    @abstractmethod
    def get_symbols(self) -> UpstreamResponse:
        """Fetch directory of trading symbols."""
        pass

    @abstractmethod
    def get_snapshot(self) -> UpstreamResponse:
        """Fetch complete market-wide board snapshot."""
        pass

    @abstractmethod
    def get_eod(self, symbol: str) -> UpstreamResponse:
        """Fetch end-of-day daily bars for a given symbol."""
        pass

    @abstractmethod
    def get_indices(self) -> UpstreamResponse:
        """Fetch current index values (KSE100, KSE30, etc.)."""
        pass

    @abstractmethod
    def get_intraday(self, symbol: str) -> UpstreamResponse:
        """Fetch current-session intraday ticks for a given symbol."""
        pass

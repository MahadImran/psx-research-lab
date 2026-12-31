"""
PSX Session Token Provider.
Extracts and refreshes the mandatory window.__ps._k token embedded in PSX HTML pages.
Since 2026-09-24, PSX enforces X-Req-Id headers matching this token on data/XHR requests.
"""

from datetime import datetime, timezone
import json
import logging
import re
import ssl
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from .cooldown import CircuitBreakerTrippedError, parse_retry_after_seconds

logger = logging.getLogger(__name__)

_TOKEN_SCRIPT_RE = re.compile(r"window\.__ps\s*=\s*(\{.*?\})\s*(?:;|</script>)", re.DOTALL)
_TOKEN_VALID_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class PSXTokenProvider:
    def __init__(
        self,
        ttl_seconds: int = 3600,
        timeout_seconds: float = 10.0,
        budget_recorder: Optional[Any] = None,
        cooldown_manager: Optional[Any] = None,
        single_response_limit: Optional[int] = None,
    ):
        self.ttl_seconds = ttl_seconds
        self.timeout_seconds = timeout_seconds
        self.budget_recorder = budget_recorder
        self.cooldown_manager = cooldown_manager
        self.single_response_limit = single_response_limit
        self._cached_token: Optional[str] = None
        self._cached_at: Optional[datetime] = None

    def is_token_valid(self) -> bool:
        if not self._cached_token or not self._cached_at:
            return False
        return (datetime.now(timezone.utc) - self._cached_at).total_seconds() < self.ttl_seconds

    @staticmethod
    def _extract_retry_after(headers: Any) -> Optional[int]:
        if not headers or not hasattr(headers, "get"):
            return None
        raw = headers.get("Retry-After")
        if raw is None:
            raw = headers.get("retry-after")
        return parse_retry_after_seconds(raw)

    def get_token(self, force_refresh: bool = False) -> Optional[str]:
        if not force_refresh and self.is_token_valid():
            return self._cached_token

        if self.cooldown_manager is not None:
            self.cooldown_manager.check_preflight()

        if self.budget_recorder is not None:
            self.budget_recorder.record_request("GET / (session token)")

        try:
            ctx = ssl.create_default_context()
            req = urllib.request.Request(
                "https://dps.psx.com.pk/",
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
            )
            if self.single_response_limit is None:
                with urllib.request.urlopen(req, context=ctx, timeout=self.timeout_seconds) as res:
                    raw = res.read()
            else:
                opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=ctx))
                with opener.open(req, timeout=self.timeout_seconds) as res:
                    raw = res.read(self.single_response_limit + 1)
                if len(raw) > self.single_response_limit:
                    raise CircuitBreakerTrippedError("Bounded session response exceeds the byte limit")
            html = raw.decode("utf-8", errors="ignore")

            match = _TOKEN_SCRIPT_RE.search(html)
            if not match:
                logger.warning("Could not find window.__ps payload in PSX homepage HTML")
                if self.single_response_limit is not None:
                    raise CircuitBreakerTrippedError("Bounded session token missing")
                return None

            payload = json.loads(match.group(1))
            token = payload.get("_k")
            if token and _TOKEN_VALID_RE.match(token):
                self._cached_token = token
                self._cached_at = datetime.now(timezone.utc)
                return token
            else:
                logger.warning("Extracted token failed validation")
                if self.single_response_limit is not None:
                    raise CircuitBreakerTrippedError("Bounded session token invalid")
                return None
        except urllib.error.HTTPError as e:
            retry_after = self._extract_retry_after(getattr(e, "headers", None))
            reason = f"PSX session token HTTP {e.code}: {getattr(e, 'reason', None) or e}"
            if self.cooldown_manager is not None:
                self.cooldown_manager.record_error(
                    e.code,
                    retry_after=retry_after,
                    reason=reason,
                )
                if e.code in (429, 503) or self.cooldown_manager.is_in_cooldown():
                    raise CircuitBreakerTrippedError(
                        f"Session token fetch failed with HTTP {e.code}; failing closed."
                    ) from e
            elif e.code in (429, 503):
                raise CircuitBreakerTrippedError(
                    f"Session token fetch failed with HTTP {e.code}; failing closed."
                ) from e
            logger.warning("Failed to refresh PSX session token (HTTP %s)", e.code)
            if self.single_response_limit is not None:
                raise CircuitBreakerTrippedError("Bounded session token retrieval failed") from e
            return self._cached_token
        except CircuitBreakerTrippedError:
            raise
        except Exception as e:
            if self.cooldown_manager is not None:
                self.cooldown_manager.record_error(500, reason=str(e))
                self.cooldown_manager.check_preflight()
            logger.warning("Failed to refresh PSX session token (%s)", type(e).__name__)
            if self.single_response_limit is not None:
                raise CircuitBreakerTrippedError("Bounded session token retrieval failed") from e
            return self._cached_token  # Return last known token if available

    def get_authenticated_headers(self, referer_path: str = "/") -> Dict[str, str]:
        token = self.get_token()
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://dps.psx.com.pk{referer_path}",
            "Accept": "application/json, text/plain, text/javascript, */*",
        }
        if token:
            headers["X-Req-Id"] = token
        return headers

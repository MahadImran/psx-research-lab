"""
Healthchecks.io Heartbeat Integration.
Sends lifecycle pings (start, success, fail) to the Healthchecks Hobbyist monitor.
Fails open: if the monitoring ping fails, the core collection process is not aborted.
Security: Completely redacts secret ping URLs from all log messages and exception outputs.
"""

from typing import Optional
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class HealthchecksNotifier:
    def __init__(self, ping_url: Optional[str] = None):
        raw_url = os.environ.get("HEALTHCHECKS_PING_URL", "") if ping_url is None else ping_url
        self.ping_url = (raw_url or "").strip().rstrip("/")

    @property
    def is_enabled(self) -> bool:
        return bool(self.ping_url and self.ping_url.startswith("http"))

    def _redacted_url(self) -> str:
        if not self.is_enabled:
            return "[NOT_CONFIGURED]"
        try:
            parsed = urllib.parse.urlsplit(self.ping_url)
            if parsed.scheme and parsed.hostname:
                port = f":{parsed.port}" if parsed.port else ""
                return f"{parsed.scheme}://{parsed.hostname}{port}/[REDACTED]"
        except ValueError:
            pass
        return "[REDACTED]"

    def redact_secret(self, text: str) -> str:
        """Remove secret ping URL, path tokens, query tokens, and UUIDs from text."""
        if not text:
            return text
        sanitized = str(text)
        redacted = self._redacted_url()
        if self.ping_url:
            sanitized = sanitized.replace(self.ping_url, redacted)
            try:
                parsed = urllib.parse.urlsplit(self.ping_url)
                if parsed.password:
                    sanitized = sanitized.replace(parsed.password, "[REDACTED]")
                for segment in parsed.path.split("/"):
                    if len(segment) >= 8:
                        sanitized = sanitized.replace(segment, "[REDACTED]")
                if parsed.query:
                    sanitized = sanitized.replace(parsed.query, "[REDACTED]")
            except ValueError:
                pass
        sanitized = _UUID_RE.sub("[REDACTED]", sanitized)
        return sanitized

    def _ping(self, endpoint: str = "", body: Optional[bytes] = None) -> bool:
        if not self.is_enabled:
            return False
        target_url = f"{self.ping_url}/{endpoint}".rstrip("/")
        try:
            req = urllib.request.Request(
                target_url,
                data=body,
                headers={"User-Agent": "PSXResearchLabCollector/1.0"}
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= resp.status < 300
        except urllib.error.HTTPError as e:
            logger.warning(
                "Healthchecks ping failed (HTTP %d) to endpoint '%s' at %s",
                e.code, endpoint or "root", self._redacted_url()
            )
            return False
        except Exception as e:
            # Avoid leaking raw URL or secret UUID in exception string
            sanitized_err = self.redact_secret(str(e))
            logger.warning(
                "Healthchecks ping error for endpoint '%s' at %s: %s",
                endpoint or "root", self._redacted_url(), sanitized_err
            )
            return False

    def ping_start(self) -> bool:
        return self._ping("start")

    def ping_success(self, summary_msg: str = "") -> bool:
        sanitized = self.redact_secret(summary_msg) if summary_msg else ""
        body = sanitized.encode("utf-8") if sanitized else None
        return self._ping("", body=body)

    def ping_fail(self, error_msg: str) -> bool:
        # Sanitize error message to ensure no secrets embedded
        sanitized = self.redact_secret(error_msg)
        body = sanitized.encode("utf-8")
        return self._ping("fail", body=body)

    def ping_skip(self, reason: str) -> bool:
        # Pings with status message indicating market closed / skip
        sanitized = self.redact_secret(reason)
        body = f"SKIPPED: {sanitized}".encode("utf-8")
        return self._ping("", body=body)

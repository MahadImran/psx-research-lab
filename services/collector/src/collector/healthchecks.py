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

_PING_HOST = "hc-ping.com"
_PING_PATH_RE = re.compile(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?/?")
_PING_TIMEOUT_SECONDS = 5
_MAX_PING_BODY_BYTES = 1024
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HealthchecksNotifier:
    def __init__(self, ping_url: Optional[str] = None):
        raw_url = os.environ.get("HEALTHCHECKS_PING_URL", "") if ping_url is None else ping_url
        self.ping_url = (raw_url or "").strip().rstrip("/")

    @property
    def is_enabled(self) -> bool:
        try:
            parsed = urllib.parse.urlsplit(self.ping_url)
            return (
                parsed.scheme == "https"
                and parsed.netloc == _PING_HOST
                and _PING_PATH_RE.fullmatch(parsed.path) is not None
                and not parsed.fragment
                and "create" not in urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            )
        except ValueError:
            return False

    def _redacted_url(self) -> str:
        if not self.is_enabled:
            return "[NOT_CONFIGURED]"
        return f"https://{_PING_HOST}/[REDACTED]"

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
        for key in ("DATA_REPO_TOKEN", "INGEST_HMAC_SECRET", "CLOUDFLARE_CLIENT_SECRET", "CF_ACCESS_CLIENT_SECRET"):
            if secret := os.environ.get(key):
                sanitized = sanitized.replace(secret, "[REDACTED]")
        return _UUID_RE.sub("[REDACTED]", sanitized)

    def _ping(self, endpoint: str = "", body: Optional[bytes] = None) -> bool:
        if not self.is_enabled:
            return False
        parsed = urllib.parse.urlsplit(self.ping_url)
        path = parsed.path.rstrip("/")
        if endpoint:
            path = f"{path}/{endpoint}"
        target_url = parsed._replace(path=path).geturl()
        try:
            req = urllib.request.Request(
                target_url,
                data=(body or b"")[:_MAX_PING_BODY_BYTES],
                headers={"User-Agent": "PSXResearchLabCollector/1.0"},
                method="POST",
            )
            opener = urllib.request.build_opener(_NoRedirectHandler())
            with opener.open(req, timeout=_PING_TIMEOUT_SECONDS) as resp:
                if resp.status == 200 and resp.read(16).strip() == b"OK":
                    return True
                logger.warning("Healthchecks did not acknowledge '%s' at %s", endpoint or "root", self._redacted_url())
                return False
        except urllib.error.HTTPError as e:
            logger.warning(
                "Healthchecks ping failed (HTTP %d) to endpoint '%s' at %s",
                e.code, endpoint or "root", self._redacted_url()
            )
            return False
        except Exception as e:
            logger.warning(
                "Healthchecks ping error for endpoint '%s' at %s: %s",
                endpoint or "root", self._redacted_url(), type(e).__name__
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
        # A skipped run must not reset the last successful completion time.
        sanitized = self.redact_secret(reason)
        body = f"SKIPPED: {sanitized}".encode("utf-8")
        return self._ping("log", body=body)

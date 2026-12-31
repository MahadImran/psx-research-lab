"""
Cloudflare Worker API Ingestion Client.
Sends HMAC-SHA256 signed ingestion payloads to the PSX Research Lab API,
binding method, path, timestamp, nonce, and SHA-256 body digest,
and passing Cloudflare Access service token credentials.
"""

import hashlib
import hmac
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Optional, Tuple, Union

logger = logging.getLogger(__name__)

INGEST_PATH = "/v1/admin/ingest"
MAX_INGEST_BODY_BYTES = 5 * 1024 * 1024  # 5 MiB
INGEST_HMAC_MIN_SECRET_LENGTH = 32
_MAX_LOGGED_ERROR_CHARS = 300


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent forwarding Access credentials or signed bodies across HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({code})",
            headers,
            fp,
        )


def _is_allowed_api_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return False
    if parsed.scheme == "https" and parsed.netloc:
        return True
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


class IngestClient:
    def __init__(
        self,
        api_url: Optional[str] = None,
        hmac_secret: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        timeout_seconds: float = 15.0,
    ):
        self.api_url = (
            api_url
            or os.environ.get("API_BASE_URL", "")
            or os.environ.get("INGEST_API_URL", "")
        ).rstrip("/")
        self.hmac_secret = hmac_secret or os.environ.get("INGEST_HMAC_SECRET", "")
        self.client_id = (
            client_id
            or os.environ.get("CLOUDFLARE_CLIENT_ID")
            or os.environ.get("CF_ACCESS_CLIENT_ID", "")
        )
        self.client_secret = (
            client_secret
            or os.environ.get("CLOUDFLARE_CLIENT_SECRET")
            or os.environ.get("CF_ACCESS_CLIENT_SECRET", "")
        )
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def compute_body_sha256(raw_body: Union[str, bytes]) -> str:
        body_bytes = raw_body.encode("utf-8") if isinstance(raw_body, str) else raw_body
        return hashlib.sha256(body_bytes).hexdigest()

    @staticmethod
    def compute_hmac_signature(
        secret: str,
        timestamp: int,
        nonce: str,
        raw_body: Union[str, bytes],
        *,
        method: str = "POST",
        path: str = INGEST_PATH,
    ) -> str:
        """
        Computes HMAC-SHA256 over canonical v2 signing string:
            METHOD\\nPATH\\nTIMESTAMP\\nNONCE\\nBODY_SHA256_HEX
        """
        body_sha256 = IngestClient.compute_body_sha256(raw_body)
        message = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_sha256}".encode("utf-8")
        return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()

    def send_ingestion(
        self,
        payload: Dict[str, Any],
        *,
        timestamp: Optional[int] = None,
        nonce: Optional[str] = None,
        log_error_body: bool = True,
    ) -> Tuple[bool, int, Dict[str, Any]]:
        """
        Signs and delivers an IngestPayload to POST /v1/admin/ingest.
        Fails closed if URL, Access credentials, HMAC secret, or payload size are invalid.
        Always synchronizes envelope timestamp/nonce with request headers on a shallow copy.
        Returns: (success, status_code, response_data)
        """
        if not self.api_url or not _is_allowed_api_url(self.api_url):
            return False, 0, {"error": "Invalid or unconfigured API URL (https required; fail closed)"}
        if not self.client_id or not self.client_secret:
            return False, 0, {"error": "Cloudflare Access service token credentials missing (fail closed)"}
        if not self.hmac_secret or len(self.hmac_secret) < INGEST_HMAC_MIN_SECRET_LENGTH:
            return False, 0, {"error": "INGEST_HMAC_SECRET missing or too short (fail closed)"}
        if not isinstance(payload, dict):
            return False, 0, {"error": "Ingestion payload must be a JSON object"}

        req_timestamp = int(time.time()) if timestamp is None else int(timestamp)
        req_nonce = uuid.uuid4().hex if nonce is None else str(nonce)

        envelope = dict(payload)
        envelope["timestamp"] = req_timestamp
        envelope["nonce"] = req_nonce

        raw_body = json.dumps(envelope, indent=2, sort_keys=True, allow_nan=False)
        body_bytes = raw_body.encode("utf-8")
        if len(body_bytes) > MAX_INGEST_BODY_BYTES:
            return False, 0, {"error": f"Ingestion payload exceeds {MAX_INGEST_BODY_BYTES} byte limit"}

        body_sha256 = self.compute_body_sha256(body_bytes)
        signature = self.compute_hmac_signature(
            self.hmac_secret,
            req_timestamp,
            req_nonce,
            body_bytes,
            method="POST",
            path=INGEST_PATH,
        )

        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "PSXResearchLabCollector/1.0",
            "CF-Access-Client-Id": self.client_id,
            "CF-Access-Client-Secret": self.client_secret,
            "X-Ingest-Signature": signature,
            "X-Ingest-Timestamp": str(req_timestamp),
            "X-Ingest-Nonce": req_nonce,
            "X-Ingest-Body-SHA256": body_sha256,
        }

        target_url = f"{self.api_url}{INGEST_PATH}"
        logger.info(
            "Delivering ingestion payload to %s (bytes: %d, timestamp: %d, nonce: %s)",
            target_url,
            len(body_bytes),
            req_timestamp,
            req_nonce,
        )

        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            req = urllib.request.Request(
                target_url,
                data=body_bytes,
                headers=headers,
                method="POST",
            )
            with opener.open(req, timeout=self.timeout_seconds) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                return resp.status == 200, resp.status, resp_data
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")
            except Exception:
                pass
            if log_error_body:
                logger.warning("Ingest HTTP error %d: %s", e.code, err_body[:_MAX_LOGGED_ERROR_CHARS])
            else:
                logger.warning("Ingest HTTP error %d", e.code)
            try:
                err_data = json.loads(err_body)
            except Exception:
                err_data = {"error": f"HTTP {e.code}", "body": err_body[:_MAX_LOGGED_ERROR_CHARS]}
            return False, e.code, err_data
        except Exception as e:
            logger.warning("Ingest client connection error: %s", type(e).__name__)
            return False, 0, {"error": f"{type(e).__name__}: {str(e)[:_MAX_LOGGED_ERROR_CHARS]}"}

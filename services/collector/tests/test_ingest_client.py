import hashlib
import hmac
import json
import os
import sys
import urllib.error
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.ingest_client import IngestClient, INGEST_PATH, MAX_INGEST_BODY_BYTES, _NoRedirectHandler

STRONG_SECRET = "super-secret-hmac-key-for-test-32chars"


def test_hmac_v2_signature_binds_method_path_timestamp_nonce_and_body():
    timestamp = 1700000000
    nonce = "test-nonce-12345"
    raw_body = '{"test": true}'

    sig = IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp, nonce, raw_body)
    assert len(sig) == 64

    body_sha = hashlib.sha256(raw_body.encode("utf-8")).hexdigest()
    expected = hmac.new(
        STRONG_SECRET.encode("utf-8"),
        f"POST\n{INGEST_PATH}\n{timestamp}\n{nonce}\n{body_sha}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert sig == expected

    # Changing method, path, timestamp, nonce, or body MUST change signature
    assert IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp, nonce, raw_body, method="PUT") != sig
    assert IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp, nonce, raw_body, path="/v1/other") != sig
    assert IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp + 1, nonce, raw_body) != sig
    assert IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp, "other-nonce-999", raw_body) != sig
    assert IngestClient.compute_hmac_signature(STRONG_SECRET, timestamp, nonce, '{"test": false}') != sig


def test_ingest_client_attaches_canonical_headers_and_syncs_envelope_without_mutating_caller():
    client = IngestClient(
        api_url="https://api.psxresearchlab.com",
        hmac_secret=STRONG_SECRET,
        client_id="cf-client-id",
        client_secret="cf-client-secret",
    )

    mock_opener = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps({"status": "ACCEPTED"}).encode("utf-8")
    mock_opener.open.return_value.__enter__.return_value = mock_resp

    payload = {"collectorRunId": "test-run", "bars": [], "timestamp": 1, "nonce": "old-nonce"}
    with patch("urllib.request.build_opener", return_value=mock_opener):
        ok, status, resp_data = client.send_ingestion(
            payload, timestamp=1700000000, nonce="fresh_nonce_1234"
        )

    assert ok is True
    assert status == 200
    assert resp_data["status"] == "ACCEPTED"

    # Caller dict was NOT mutated
    assert payload["timestamp"] == 1
    assert payload["nonce"] == "old-nonce"

    req = mock_opener.open.call_args[0][0]
    assert req.full_url == "https://api.psxresearchlab.com/v1/admin/ingest"
    assert req.headers["Cf-access-client-id"] == "cf-client-id"
    assert req.headers["Cf-access-client-secret"] == "cf-client-secret"
    assert "X-cloudflare-client-id" not in req.headers
    assert req.headers["X-ingest-timestamp"] == "1700000000"
    assert req.headers["X-ingest-nonce"] == "fresh_nonce_1234"

    sent_body = json.loads(req.data.decode("utf-8"))
    assert sent_body["timestamp"] == 1700000000
    assert sent_body["nonce"] == "fresh_nonce_1234"

    expected_body_sha = IngestClient.compute_body_sha256(req.data)
    assert req.headers["X-ingest-body-sha256"] == expected_body_sha
    assert req.headers["X-ingest-signature"] == IngestClient.compute_hmac_signature(
        STRONG_SECRET, 1700000000, "fresh_nonce_1234", req.data
    )


def test_ingest_client_fails_closed_on_missing_or_unsafe_config():
    # Missing URL
    ok, code, err = IngestClient(
        api_url="", hmac_secret=STRONG_SECRET, client_id="id", client_secret="sec"
    ).send_ingestion({"collectorRunId": "r1"})
    assert (ok, code) == (False, 0)
    assert "fail closed" in err["error"]

    # Non-localhost HTTP URL disallowed
    ok, code, err = IngestClient(
        api_url="http://example.com", hmac_secret=STRONG_SECRET, client_id="id", client_secret="sec"
    ).send_ingestion({"collectorRunId": "r1"})
    assert (ok, code) == (False, 0)

    # URL with path/query/fragment disallowed
    ok, code, err = IngestClient(
        api_url="https://api.psxresearchlab.com/prefix?x=1",
        hmac_secret=STRONG_SECRET,
        client_id="id",
        client_secret="sec",
    ).send_ingestion({"collectorRunId": "r1"})
    assert (ok, code) == (False, 0)

    # Missing Access credentials
    ok, code, err = IngestClient(
        api_url="https://api.psxresearchlab.com", hmac_secret=STRONG_SECRET, client_id="", client_secret=""
    ).send_ingestion({"collectorRunId": "r1"})
    assert (ok, code) == (False, 0)
    assert "Access" in err["error"]

    # Short HMAC secret
    ok, code, err = IngestClient(
        api_url="https://api.psxresearchlab.com", hmac_secret="too-short", client_id="id", client_secret="sec"
    ).send_ingestion({"collectorRunId": "r1"})
    assert (ok, code) == (False, 0)
    assert "INGEST_HMAC_SECRET" in err["error"]


def test_ingest_client_rejects_oversized_payload_and_blocks_redirects():
    client = IngestClient(
        api_url="http://127.0.0.1:8787",
        hmac_secret=STRONG_SECRET,
        client_id="id",
        client_secret="sec",
    )
    ok, code, err = client.send_ingestion({"blob": "x" * (MAX_INGEST_BODY_BYTES + 100)})
    assert (ok, code) == (False, 0)
    assert "limit" in err["error"]

    handler = _NoRedirectHandler()
    fake_req = MagicMock(full_url="https://api.psxresearchlab.com/v1/admin/ingest")
    with pytest.raises(urllib.error.HTTPError, match="Redirect blocked"):
        handler.redirect_request(fake_req, None, 302, "Found", {}, "https://evil.example/")

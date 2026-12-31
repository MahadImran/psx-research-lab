import pytest
from unittest.mock import patch, MagicMock
import logging
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.healthchecks import HealthchecksNotifier


def test_healthchecks_disabled_without_url():
    hc = HealthchecksNotifier(ping_url="")
    assert hc.is_enabled is False
    assert hc.ping_start() is False
    assert hc.ping_success() is False
    assert hc.ping_fail("test error") is False
    assert hc.ping_skip("market closed") is False


def test_healthchecks_pings_lifecycle():
    secret_uuid = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
    hc = HealthchecksNotifier(ping_url=f"https://hc-ping.com/{secret_uuid}")
    assert hc.is_enabled is True

    with patch("urllib.request.OpenerDirector.open") as mock_urlopen:
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b"OK"
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        # 1. Start ping
        assert hc.ping_start() is True
        call_url = mock_urlopen.call_args[0][0].full_url
        assert call_url == f"https://hc-ping.com/{secret_uuid}/start"
        assert mock_urlopen.call_args[0][0].get_method() == "POST"

        # 2. Success ping
        assert hc.ping_success("run ok") is True
        req = mock_urlopen.call_args[0][0]
        assert req.full_url == f"https://hc-ping.com/{secret_uuid}"
        assert req.data == b"run ok"

        # 3. Fail ping
        assert hc.ping_fail("upstream error 503") is True
        req_fail = mock_urlopen.call_args[0][0]
        assert req_fail.full_url == f"https://hc-ping.com/{secret_uuid}/fail"
        assert req_fail.data == b"upstream error 503"

        # 4. Skip ping
        assert hc.ping_skip("weekend") is True
        req_skip = mock_urlopen.call_args[0][0]
        assert req_skip.full_url == f"https://hc-ping.com/{secret_uuid}/log"
        assert b"SKIPPED: weekend" in req_skip.data


def test_healthchecks_redacts_secret_url_on_errors(caplog):
    secret_uuid = "secret-token-super-private-uuid-12345"
    full_url = f"https://hc-ping.com/{secret_uuid}"
    hc = HealthchecksNotifier(ping_url=full_url)

    with caplog.at_level(logging.WARNING):
        with patch("urllib.request.OpenerDirector.open", side_effect=OSError(f"Connection failed to {full_url}")):
            hc.ping_start()
            hc.ping_fail(f"Failed at {full_url}")

    # Check logs for leak of secret UUID
    log_text = caplog.text
    assert secret_uuid not in log_text
    assert "[REDACTED]" in log_text


def test_healthchecks_fails_open_on_network_error():
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/12345-uuid")
    with patch("urllib.request.OpenerDirector.open", side_effect=OSError("Network unreachable")):
        # Must not throw, fails open returning False
        assert hc.ping_start() is False
        assert hc.ping_success("summary") is False
        assert hc.ping_fail("err") is False


def test_healthchecks_redacts_bare_uuid_and_slug_and_body(caplog):
    secret_uuid = "9f8e7d6c-5b4a-3210-fedc-ba9876543210"
    secret_key = "supersecretpingkey99"
    hc_uuid = HealthchecksNotifier(ping_url=f"https://hc-ping.com/{secret_uuid}")
    hc_slug = HealthchecksNotifier(ping_url=f"https://hc-ping.com/{secret_key}/psx-collector?token=abc123")

    with caplog.at_level(logging.WARNING):
        with patch("urllib.request.OpenerDirector.open", side_effect=OSError(f"bad token {secret_uuid}")):
            assert hc_uuid.ping_start() is False
        with patch("urllib.request.OpenerDirector.open", side_effect=OSError(f"bad key {secret_key} token=abc123")):
            assert hc_slug.ping_fail(f"error referencing {secret_key}") is False

    assert secret_uuid not in caplog.text
    assert secret_key not in caplog.text
    assert "abc123" not in caplog.text
    assert "[REDACTED]" in caplog.text

    # Verify outbound request bodies also redact embedded secrets
    with patch("urllib.request.OpenerDirector.open") as mock_urlopen:
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b"OK"
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        hc_uuid.ping_success(f"ok {secret_uuid}")
        assert secret_uuid.encode("utf-8") not in mock_urlopen.call_args[0][0].data

        hc_uuid.ping_skip(f"skipped {secret_uuid}")
        assert secret_uuid.encode("utf-8") not in mock_urlopen.call_args[0][0].data

        hc_slug.ping_fail(f"failed {secret_key}")
        assert secret_key.encode("utf-8") not in mock_urlopen.call_args[0][0].data


def test_healthchecks_handles_http_error_without_leaking_url(caplog):
    import urllib.error

    secret_uuid = "11112222-3333-4444-5555-666677778888"
    full_url = f"https://hc-ping.com/{secret_uuid}"
    hc = HealthchecksNotifier(ping_url=full_url)

    err = urllib.error.HTTPError(full_url, 503, "Service Unavailable", hdrs=None, fp=None)
    with caplog.at_level(logging.WARNING):
        with patch("urllib.request.OpenerDirector.open", side_effect=err):
            assert hc.ping_fail("upstream down") is False

    assert secret_uuid not in caplog.text
    assert "HTTP 503" in caplog.text
    assert "[REDACTED]" in caplog.text


def test_healthchecks_explicit_empty_string_overrides_env(monkeypatch):
    monkeypatch.setenv("HEALTHCHECKS_PING_URL", "https://hc-ping.com/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    hc = HealthchecksNotifier(ping_url="")
    assert hc.is_enabled is False
    assert hc.ping_start() is False


@pytest.mark.parametrize("url", [
    "http://hc-ping.com/fixture",
    "https://hc-ping.com.attacker.example/fixture",
    "https://hc-ping.com@attacker.example/fixture",
    "https://hc-ping.com/fixture/job?create=1",
])
def test_healthchecks_enforces_provider_origin_and_rejects_auto_provisioning(url):
    with patch("urllib.request.OpenerDirector.open") as opener:
        assert not HealthchecksNotifier(ping_url=url).ping_start()
    opener.assert_not_called()


def test_healthchecks_requires_provider_receipt_and_preserves_query():
    hc = HealthchecksNotifier(ping_url="https://hc-ping.com/fixture/job?token=example")
    with patch("urllib.request.OpenerDirector.open") as opener:
        response = opener.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"Generic proxy page"
        assert not hc.ping_start()
        assert opener.call_args.args[0].full_url == "https://hc-ping.com/fixture/job/start?token=example"

"""Fail-closed boundaries of a historical publication from the collector."""

from unittest.mock import Mock

import pytest

from collector.history_publication import PublicationError, check_d1_capacity, publish_one

BATCH_ID = "history-v1-" + "a" * 64
ARCHIVE = {"raw/synthetic.raw.gz": "b" * 64}
PAYLOAD = {
    "collectorRunId": BATCH_ID,
    "bars": [{"symbol": "FIXTURE"}],
    "manifest": {
        "tradingDate": "2026-12-21",
        "payloadSha256": "c" * 64,
        "fileHashes": ARCHIVE,
        "fileMetadata": {"raw/synthetic.raw.gz": {"compressed_sha256": "b" * 64}},
    },
}


@pytest.fixture
def protected_api(monkeypatch):
    client = Mock()
    client.send_ingestion.return_value = True, 200, {
        "status": "ACCEPTED", "batchId": BATCH_ID, "publishVersion": 2,
    }
    status = {
        "activeDataVersion": "2026-12-31-v1", "publishVersion": 1,
        "lastIngestUtc": "2026-12-31T12:00:00Z", "authorityMode": "D1_ACTIVE",
        "historyPublicationVersion": 1,
    }
    live = {"ingestionId": "live", "publishVersion": 1, "payloadSha256": "d" * 64}
    readback = {
        "batchId": BATCH_ID, "tradingDate": "2026-12-21", "activeRows": 1,
        "publishVersion": 2, "recordsCount": 1,
        "payloadSha256": "c" * 64, "contentSha256": "e" * 64,
    }
    replies = {
        "/v1/data/status": status,
        "/v1/health": {
            "activeDataVersion": status["activeDataVersion"],
            "lastSuccessfulIngestUtc": status["lastIngestUtc"],
        },
        "/v1/data/manifest": live,
        f"/v1/admin/ingest/history/{BATCH_ID}": readback,
        "/v1/data/manifest?version=2": {
            "ingestionId": BATCH_ID, "latestTradingDate": "2026-12-21",
            "publishVersion": 2, "recordsCount": 1, "payloadSha256": "c" * 64,
            "contentSha256": "e" * 64, "fileHashes": ARCHIVE,
            "fileMetadata": PAYLOAD["manifest"]["fileMetadata"],
        },
    }
    monkeypatch.setattr(
        "collector.history_publication.protected_read", lambda _, path: replies[path],
    )
    return client, replies


def test_publishes_only_after_protected_capability_and_confirms_readback(protected_api):
    client, _ = protected_api
    report = publish_one(client, PAYLOAD)
    client.send_ingestion.assert_called_once_with(PAYLOAD)
    assert report == {
        "status": "ACCEPTED", "publishVersion": 2, "activeRows": 1,
        "idempotent": False, "archiveDigestMatch": True, "liveFreshnessUnchanged": True,
    }


def test_old_deployment_is_refused_before_sending_history(protected_api):
    client, replies = protected_api
    del replies["/v1/data/status"]["historyPublicationVersion"]
    with pytest.raises(PublicationError, match="freshness-isolated"):
        publish_one(client, PAYLOAD)
    client.send_ingestion.assert_not_called()


def test_refuses_partial_d1_activation(protected_api):
    client, replies = protected_api
    replies[f"/v1/admin/ingest/history/{BATCH_ID}"]["activeRows"] = 0
    with pytest.raises(PublicationError, match="row count or digest"):
        publish_one(client, PAYLOAD)


def test_fails_when_publishing_changes_live_freshness(protected_api):
    client, replies = protected_api

    def ingest(_payload):
        replies["/v1/data/status"]["publishVersion"] = 2
        return True, 200, {"status": "ACCEPTED", "batchId": BATCH_ID, "publishVersion": 2}

    client.send_ingestion.side_effect = ingest
    with pytest.raises(PublicationError, match="freshness changed"):
        publish_one(client, PAYLOAD)


@pytest.mark.parametrize("writes,expected", [(1000, True), (41000, False)])
def test_capacity_uses_account_writes_and_reserves_regular_collection(monkeypatch, writes, expected):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "0" * 32)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "fixture")
    request = Mock(side_effect=[
        {"success": True, "result": [
            {"name": "psx-research-d1", "file_size": 50},
            {"name": "another-db", "file_size": 150},
        ]},
        {"errors": None, "data": {"viewer": {"accounts": [{"d1AnalyticsAdaptiveGroups": [
            {"sum": {"rowsRead": 250, "rowsWritten": writes}},
        ]}]}}},
    ])
    monkeypatch.setattr("collector.history_publication.request_json", request)
    if expected:
        assert check_d1_capacity() == {
            "d1DatabaseBytes": 50, "d1AccountBytes": 200,
            "d1RowsReadUtcToday": 250, "d1RowsWrittenUtcToday": writes,
        }
    else:
        with pytest.raises(PublicationError, match="daily row headroom"):
            check_d1_capacity()

import json
from unittest.mock import Mock, patch

import pytest

from collector.healthchecks import HealthchecksNotifier
from collector.ingest_client import IngestClient
from collector.persistent_budget import PersistentCoordinator, RemoteStateError
from collector.pipeline import CollectorPipeline


def test_health_heartbeat_uses_signed_scoped_request_and_requires_acknowledgment():
    transport = Mock(side_effect=[(200, '{"recorded":true}'), (200, '{"recorded":"true"}')])
    secret = "synthetic-signing-secret-for-test-only"
    coordinator = PersistentCoordinator(
        backend="d1",
        api_url="https://worker.example",
        hmac_secret=secret,
        client_id="fixture-id",
        client_secret="fixture-secret",
        d1_transport=transport,
    )
    run_id = "run-123456789abc"
    started_at = "2026-12-31T18:00:00.000Z"
    assert coordinator.record_health_heartbeat(run_id, started_at, "STARTED")
    assert not coordinator.record_health_heartbeat(run_id, started_at, "FULLY_SUCCESSFUL_CYCLE")

    url, headers, body, timeout = transport.call_args_list[0].args
    path = "/v1/admin/coord/health"
    assert url == f"https://worker.example{path}"
    assert timeout == 3.0
    envelope = json.loads(body)
    assert set(envelope) == {"timestamp", "nonce", "runId", "startedAtUtc", "outcome"}
    assert (envelope["runId"], envelope["startedAtUtc"], envelope["outcome"]) == (run_id, started_at, "STARTED")
    assert headers["X-Ingest-Signature"] == IngestClient.compute_hmac_signature(
        secret, envelope["timestamp"], envelope["nonce"], body, path=path
    )


def test_heartbeat_transport_failure_remains_best_effort_and_sanitized(caplog):
    secret_detail = "fake-sensitive-response"
    coordinator = PersistentCoordinator(
        backend="d1",
        api_url="https://worker.example",
        hmac_secret="synthetic-signing-secret-for-test-only",
        client_id="fixture-id",
        client_secret="fixture-secret",
        d1_transport=Mock(side_effect=OSError(secret_detail)),
    )
    assert not coordinator.record_health_heartbeat("run-123456789abc", "2026-12-31T18:00:00.000Z", "STARTED")
    assert "heartbeat could not be recorded" in caplog.text
    assert secret_detail not in caplog.text


def test_closed_and_dry_runs_keep_independent_heartbeat_truthful():
    coordinator = Mock(spec=PersistentCoordinator)
    healthchecks = Mock(spec=HealthchecksNotifier)
    pipeline = CollectorPipeline(coordinator=coordinator, healthchecks=healthchecks)

    with patch("collector.pipeline.MarketCalendar.should_scheduled_collector_run", return_value=(False, "weekend")):
        dry = pipeline.run(dry_run=True)
        assert dry["status"] == "MARKET_CLOSED"
        coordinator.record_health_heartbeat.assert_not_called()
        healthchecks.ping_skip.assert_not_called()

        result = pipeline.run()

    start, finish = coordinator.record_health_heartbeat.call_args_list
    assert start.args[:2] == finish.args[:2]
    assert start.args[0] == result["runId"]
    assert start.args[1].endswith("Z")
    assert start.args[2] == "STARTED"
    assert finish.args[2] == "MARKET_CLOSED"
    healthchecks.ping_skip.assert_called_once_with("MARKET_CLOSED")
    healthchecks.ping_start.assert_not_called()
    healthchecks.ping_success.assert_not_called()


def test_run_failure_is_propagated_with_generic_terminal_receipt():
    coordinator = Mock(spec=PersistentCoordinator)
    coordinator.acquire_lease_and_sync.side_effect = RemoteStateError("fixture")
    pipeline = CollectorPipeline(coordinator=coordinator, healthchecks=Mock(spec=HealthchecksNotifier))

    with pytest.raises(RemoteStateError, match="fixture"):
        pipeline.run(force=True)

    start, finish = coordinator.record_health_heartbeat.call_args_list
    assert start.args[:2] == finish.args[:2]
    assert finish.args[2] == "COLLECTOR_ERROR"


def test_unchanged_during_publication_pending_is_not_reported_as_healthy():
    coordinator = Mock(spec=PersistentCoordinator)
    pipeline = CollectorPipeline(coordinator=coordinator)

    with patch.object(pipeline, "_run_cycle", return_value={"status": "DATA_UNCHANGED", "ingestStatus": "PENDING"}):
        result = pipeline.run()

    assert result["status"] == "DATA_UNCHANGED"
    assert coordinator.record_health_heartbeat.call_args.args[2] == "ARCHIVE_COMMITTED_INGEST_PENDING"

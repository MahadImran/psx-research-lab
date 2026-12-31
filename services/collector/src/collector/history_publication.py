"""Verify capacity and publish one archive-backed historical settlement."""

from datetime import datetime, timezone
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .ingest_client import IngestClient, _NoRedirectHandler

D1_NAME = "psx-research-d1"
MAX_D1_DATABASE_BYTES = 300_000_000
MAX_D1_ACCOUNT_BYTES = 3_750_000_000
MAX_D1_DAILY_READS = 3_750_000
MAX_PROJECT_DAILY_WRITES = 60_000
D1_READ_RESERVATION = 100_000
D1_WRITE_RESERVATION = 20_000
D1_STORAGE_RESERVATION = 3_000_000
MAX_JSON_BYTES = 256 * 1024

D1_USAGE_QUERY = """
query BackfillCapacity($account: string!, $day: Date!) {
  viewer {
    accounts(filter: {accountTag: $account}) {
      d1AnalyticsAdaptiveGroups(limit: 2, filter: {date_geq: $day, date_leq: $day}) {
        sum {rowsRead rowsWritten}
      }
    }
  }
}
"""


class PublicationError(Exception):
    """Error message suitable for the public Actions log."""


def request_json(
    url: str, headers: dict[str, str], operation: str, data: bytes | None = None,
) -> dict[str, Any]:
    request = urllib.request.Request(url, headers=headers, data=data)
    try:
        with urllib.request.build_opener(_NoRedirectHandler()).open(request, timeout=15) as response:
            raw = response.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise PublicationError(f"{operation} exceeded the response size limit")
        result = json.loads(raw)
    except urllib.error.HTTPError as err:
        raise PublicationError(f"{operation} returned HTTP {err.code}") from None
    except (OSError, ValueError) as err:
        raise PublicationError(f"{operation} did not return verified JSON") from err
    if not isinstance(result, dict):
        raise PublicationError(f"{operation} did not return an object")
    return result


def nonnegative_integer(value: Any) -> bool:
    return type(value) is int and value >= 0


def check_d1_capacity() -> dict[str, int]:
    """Measure current account usage and reserve a conservative allowance for one job."""
    account = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")
    token = os.environ.get("CLOUDFLARE_API_TOKEN", "")
    if not re.fullmatch(r"[0-9a-f]{32}", account) or not token:
        raise PublicationError("Cloudflare D1 capacity credentials are unavailable")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    origin = "https://api.cloudflare.com/client/v4"
    inventory = request_json(
        f"{origin}/accounts/{account}/d1/database?per_page=50", headers, "D1 database inventory",
    )
    databases = inventory.get("result")
    if (
        inventory.get("success") is not True
        or not isinstance(databases, list)
        or not 1 <= len(databases) <= 10
        or any(
            not isinstance(db, dict) or not nonnegative_integer(db.get("file_size"))
            for db in databases
        )
    ):
        raise PublicationError("D1 inventory or measured database sizes are unavailable")
    target = [db["file_size"] for db in databases if db.get("name") == D1_NAME]
    if len(target) != 1:
        raise PublicationError("The protected project D1 database was not identified")
    total_bytes = sum(db["file_size"] for db in databases)
    if (
        target[0] + D1_STORAGE_RESERVATION > MAX_D1_DATABASE_BYTES
        or total_bytes + D1_STORAGE_RESERVATION > MAX_D1_ACCOUNT_BYTES
    ):
        raise PublicationError("D1 storage headroom is below the backfill reservation")
    day = datetime.now(timezone.utc).date().isoformat()
    analytics = request_json(
        f"{origin}/graphql", headers, "D1 account row metrics",
        json.dumps({"query": D1_USAGE_QUERY, "variables": {"account": account, "day": day}}).encode(),
    )
    try:
        accounts = analytics["data"]["viewer"]["accounts"]
        groups = accounts[0]["d1AnalyticsAdaptiveGroups"]
        if analytics.get("errors") or len(accounts) != 1 or len(groups) > 1:
            raise ValueError
        totals = groups[0]["sum"] if groups else {"rowsRead": 0, "rowsWritten": 0}
        reads, writes = totals["rowsRead"], totals["rowsWritten"]
        if not nonnegative_integer(reads) or not nonnegative_integer(writes):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError):
        raise PublicationError("D1 account row metrics are unavailable") from None
    if (
        reads + D1_READ_RESERVATION > MAX_D1_DAILY_READS
        or writes + D1_WRITE_RESERVATION > MAX_PROJECT_DAILY_WRITES
    ):
        raise PublicationError("D1 daily row headroom is below the backfill reservation")
    return {"d1DatabaseBytes": target[0], "d1AccountBytes": total_bytes,
            "d1RowsReadUtcToday": reads, "d1RowsWrittenUtcToday": writes}


def protected_read(client: IngestClient, path: str) -> dict[str, Any]:
    origin = urllib.parse.urlsplit(client.api_url)
    if (
        origin.scheme != "https" or not origin.hostname or origin.username is not None
        or origin.path or origin.query or origin.fragment or not client.client_id
        or not client.client_secret
    ):
        raise PublicationError("Protected history readback needs an HTTPS staging origin and Access credentials")
    return request_json(f"{client.api_url}{path}", {
        "CF-Access-Client-Id": client.client_id,
        "CF-Access-Client-Secret": client.client_secret,
    }, "Protected history readback")


def live_freshness(client: IngestClient) -> dict[str, Any]:
    paths = {
        "/v1/data/status": ("activeDataVersion", "publishVersion", "lastIngestUtc"),
        "/v1/health": ("activeDataVersion", "lastSuccessfulIngestUtc"),
        "/v1/data/manifest": ("ingestionId", "publishVersion", "payloadSha256"),
    }
    observed: dict[str, Any] = {}
    for path, keys in paths.items():
        result = protected_read(client, path)
        if any(result.get(key) is None for key in keys):
            raise PublicationError("Existing live publication could not be verified")
        if path == "/v1/data/status" and (
            result.get("historyPublicationVersion") != 1 or result.get("authorityMode") != "D1_ACTIVE"
        ):
            raise PublicationError("Staging has not enabled freshness-isolated historical publication")
        observed[path] = tuple(result[key] for key in keys)
    return observed


def publish_one(client: IngestClient, payload: dict[str, Any]) -> dict[str, Any]:
    manifest = payload["manifest"]
    batch_id = payload["collectorRunId"]
    expected_rows = len(payload["bars"])
    before = live_freshness(client)

    # The server may include validation details in an error body. Keep those out of public CI.
    log = logging.getLogger("collector.ingest_client")
    previous_level = log.level
    try:
        log.setLevel(logging.CRITICAL)
        success, code, receipt = client.send_ingestion(payload)
    finally:
        log.setLevel(previous_level)
    if not success or receipt.get("status") != "ACCEPTED":
        raise PublicationError(f"Historical ingestion was not accepted (HTTP {code})")
    version = receipt.get("publishVersion")
    if receipt.get("batchId") != batch_id or not nonnegative_integer(version) or version == 0:
        raise PublicationError("Historical ingestion receipt did not identify the submitted batch")

    readback = protected_read(client, f"/v1/admin/ingest/history/{batch_id}")
    expected = {
        "batchId": batch_id,
        "tradingDate": manifest["tradingDate"],
        "publishVersion": version,
        "activeRows": expected_rows,
        "recordsCount": expected_rows,
        "payloadSha256": manifest["payloadSha256"],
    }
    content_hash = readback.get("contentSha256")
    if (
        any(readback.get(key) != value for key, value in expected.items())
        or not isinstance(content_hash, str)
        or not re.fullmatch(r"[0-9a-f]{64}", content_hash)
    ):
        raise PublicationError("Protected D1 historical row count or digest did not match the archive candidate")

    versioned = protected_read(client, f"/v1/data/manifest?version={version}")
    if (
        versioned.get("ingestionId") != batch_id
        or versioned.get("publishVersion") != version
        or versioned.get("latestTradingDate") != manifest["tradingDate"]
        or versioned.get("recordsCount") != expected_rows
        or versioned.get("payloadSha256") != manifest["payloadSha256"]
        or versioned.get("contentSha256") != content_hash
        or versioned.get("fileHashes") != manifest["fileHashes"]
        or versioned.get("fileMetadata") != manifest["fileMetadata"]
    ):
        raise PublicationError("Versioned D1 manifest did not match the archived settlement")
    if live_freshness(client) != before:
        raise PublicationError("Live freshness changed during historical publication")
    return {"status": receipt["status"], "publishVersion": version, "activeRows": expected_rows,
            "idempotent": receipt.get("idempotent") is True,
            "archiveDigestMatch": True, "liveFreshnessUnchanged": True}

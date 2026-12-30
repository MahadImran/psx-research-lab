"""Provision fixed M3-02 storage resources and verify the D1 migration ledger."""

from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import UUID

D1 = "/d1/database"
KV = "/storage/kv/namespaces"
DB_NAME = "psx-research-d1"
KV_TITLE = "psx-research-kv"
MIGRATIONS = ("0001_initial_schema", "0002_coordination_cutover")
CREATE_LEDGER = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    checksum_sha256 TEXT NOT NULL,
    applied_at_utc TEXT NOT NULL
)
"""
LIST_SCHEMA = """
SELECT type, name FROM sqlite_schema
WHERE substr(name, 1, 7) != 'sqlite_' AND substr(name, 1, 4) != '_cf_'
"""
LIST_LEDGER = "SELECT version, checksum_sha256 FROM schema_migrations ORDER BY version"


class StorageError(Exception):
    """Only fixed, sanitized operation labels belong in this error."""


class HttpStatus(StorageError):
    def __init__(self, label, status):
        super().__init__(f"{label}: HTTP {status}")
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Cloudflare:
    def __init__(self, account_id, token):
        self.origin = f"https://api.cloudflare.com/client/v4/accounts/{account_id}"
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, label, path, body=None):
        request = Request(self.origin + path, headers=self.headers, method="GET")
        if body is not None:
            request = Request(
                self.origin + path,
                data=json.dumps(body).encode(),
                headers={**self.headers, "Content-Type": "application/json"},
                method="POST",
            )
        try:
            with self.opener.open(request, timeout=12) as response:
                raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                raise StorageError(f"{label}: Cloudflare response exceeded limit")
            result = json.loads(raw)
        except HTTPError as error:
            raise HttpStatus(label, error.code) from None
        except (URLError, OSError, ValueError):
            raise StorageError(f"{label}: invalid or unavailable Cloudflare response") from None

        if not isinstance(result, dict) or result.get("success") is not True:
            raise StorageError(f"{label}: Cloudflare rejected the request")
        return result

    def inventory(self, label, path, identifier, page_size, limit):
        resources = {}
        for page in range(1, limit // page_size + 2):
            envelope = self.request(label, f"{path}?page={page}&per_page={page_size}")
            rows = envelope.get("result")
            if not isinstance(rows, list) or len(rows) > page_size:
                raise StorageError(f"{label}: invalid inventory page")
            for row in rows:
                key = row.get(identifier) if isinstance(row, dict) else None
                if not isinstance(key, str) or not key or key in resources:
                    raise StorageError(f"{label}: invalid or duplicate inventory entry")
                resources[key] = row
            info = envelope.get("result_info") or {}
            total = info.get("total_count")
            if len(resources) > limit or (type(total) is int and total > limit):
                raise StorageError(f"{label}: inventory exceeds the Workers Free limit")
            if type(total) is int:
                if len(resources) == total:
                    return list(resources.values())
                if len(resources) > total or not rows:
                    raise StorageError(f"{label}: inventory changed during pagination")
            elif len(rows) < page_size:
                return list(resources.values())
        raise StorageError(f"{label}: inventory could not be verified")

    def query(self, database_id, label, statements):
        results = self.request(
            label, f"{D1}/{database_id}/query", {"batch": statements}
        ).get("result")
        if not isinstance(results, list) or len(results) != len(statements):
            raise StorageError(f"{label}: incomplete D1 batch result")
        if any(not isinstance(row, dict) or row.get("success") is not True for row in results):
            raise StorageError(f"{label}: D1 batch did not succeed")
        return results


def verify_free_plan(client, owner_confirmation):
    try:
        subscriptions = client.request("Cloudflare account subscriptions", "/subscriptions")
    except HttpStatus as error:
        if error.status not in {401, 403} or not owner_confirmation:
            raise
        print("Workers Free confirmed by FR-23 dashboard evidence; Billing Read unavailable.", flush=True)
        return

    rows = subscriptions.get("result")
    info = subscriptions.get("result_info") or {}
    if not isinstance(rows, list) or info.get("total_count", len(rows)) != len(rows):
        raise StorageError("Cloudflare subscription inventory did not reconcile")
    for row in rows:
        if not isinstance(row, dict):
            raise StorageError("Cloudflare returned invalid subscription metadata")
        if row.get("state") in {"Cancelled", "Expired", "Failed"}:
            continue
        price = row.get("price")
        plan = row.get("rate_plan") or {}
        if type(price) not in {int, float} or not isinstance(plan, dict):
            raise StorageError("Cloudflare subscription pricing could not be verified")
        if price != 0 or any(
            label in str(plan.get(field, "")).lower()
            for label in ("workers paid", "workers_unbound", "workers_bundle", "r2")
            for field in ("id", "public_name")
        ):
            raise StorageError("Cloudflare account returned an active paid or disallowed subscription")

    if not owner_confirmation:
        raise StorageError("Workers Free dashboard confirmation is required")
    print("Workers Free dashboard evidence and zero-cost subscription inventory verified.", flush=True)


def migration_plan():
    """Exercise the exact versioned batch SQL on a disposable SQLite database."""
    directory = Path(__file__).resolve().parents[1] / "migrations"
    plan = []
    with sqlite3.connect(":memory:") as db:
        for version in MIGRATIONS:
            raw = (directory / f"{version}.sql").read_bytes()
            statements = []
            pending = ""
            for line in raw.decode("utf-8").splitlines(keepends=True):
                pending += line
                if sqlite3.complete_statement(pending):
                    statements.append({"sql": pending.strip()})
                    pending = ""
            if not statements or pending.strip():
                raise StorageError("Migration has an incomplete statement")
            if not plan:
                statements.insert(0, {"sql": CREATE_LEDGER.strip()})
            checksum = sha256(raw).hexdigest()
            statements.append(
                {
                    "sql": "INSERT INTO schema_migrations VALUES (?, ?, ?)",
                    "params": [version, checksum, datetime.now(timezone.utc).isoformat()],
                }
            )
            with db:
                for statement in statements:
                    db.execute(statement["sql"], statement.get("params", []))
            expected_schema = set(db.execute(LIST_SCHEMA).fetchall())
            plan.append((version, checksum, statements, expected_schema))
        if db.execute("SELECT authority_mode, daily_limit FROM coordination_state").fetchall() != [
            ("LEGACY_GITHUB", 250)
        ]:
            raise StorageError("Disposable migration did not initialize legacy authority")
    print("Disposable SQLite migration and authority verification passed.", flush=True)
    return plan


def get_named(rows, key, name):
    matches = [row for row in rows if row.get(key) == name]
    if len(matches) > 1:
        raise StorageError("More than one resource matches the fixed project name")
    return matches[0] if matches else None


def verify_database_id(result):
    if not isinstance(result, dict) or result.get("name") != DB_NAME:
        raise StorageError("Cloudflare returned an unexpected D1 database")
    try:
        return str(UUID(result["uuid"]))
    except (AttributeError, KeyError, TypeError, ValueError):
        raise StorageError("Cloudflare returned an invalid D1 database identifier") from None


def provision(client, account_id, owner_confirmation, *, existing_only=False):
    account = client.request("Cloudflare account identity", "").get("result")
    if not isinstance(account, dict) or account.get("id") != account_id:
        raise StorageError("Cloudflare returned an unexpected account identity")
    verify_free_plan(client, owner_confirmation)

    databases = client.inventory("D1 inventory", D1, "uuid", 20, 10)
    namespaces = client.inventory("KV inventory", KV, "id", 100, 1_000)
    d1 = get_named(databases, "name", DB_NAME)
    kv = get_named(namespaces, "title", KV_TITLE)
    if existing_only and (d1 is None or kv is None):
        raise StorageError("Existing project storage is required")
    file_sizes = [row.get("file_size") for row in databases]
    if (
        any(type(size) is not int or size < 0 or size > 500_000_000 for size in file_sizes)
        or sum(file_sizes) > 5_000_000_000 - 1_000_000
        or (d1 and d1["file_size"] > 500_000_000 - 1_000_000)
        or (not d1 and len(databases) >= 10)
        or (not kv and len(namespaces) >= 1_000)
    ):
        raise StorageError("Account storage headroom could not be verified")
    print("Cloudflare account identity and Free D1/KV inventory headroom verified.", flush=True)

    if d1 is None:
        d1 = client.request("D1 create", D1, {"name": DB_NAME}).get("result")
    database_id = verify_database_id(d1)
    print("Project D1 database verified.", flush=True)

    if kv is None:
        kv = client.request("KV namespace create", KV, {"title": KV_TITLE}).get("result")
    if (
        not isinstance(kv, dict)
        or kv.get("title") != KV_TITLE
        or not re.fullmatch(r"[0-9a-fA-F]{32}", str(kv.get("id", "")))
    ):
        raise StorageError("Cloudflare returned an invalid project KV namespace")
    print("Project KV namespace verified.", flush=True)
    return database_id


def verify_and_apply(client, database_id, plan, *, existing_only=False):
    def rows(label, sql):
        result = client.query(database_id, label, [{"sql": sql}])[0].get("results")
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise StorageError(f"{label}: invalid D1 rows")
        return result

    def read_schema():
        return {(row["type"], row["name"]) for row in rows("D1 schema readback", LIST_SCHEMA)}

    def read_ledger():
        return [(row["version"], row["checksum_sha256"]) for row in rows("D1 migration ledger readback", LIST_LEDGER)]

    schema = read_schema()
    actual = read_ledger() if ("table", "schema_migrations") in schema else []
    expected = [(version, checksum) for version, checksum, _, _ in plan]
    if actual != expected[: len(actual)]:
        raise StorageError("Remote migration ledger has unknown, missing or mismatched checksums")
    if schema != (plan[len(actual) - 1][3] if actual else set()):
        raise StorageError("Remote database schema does not match its recorded migration stage")
    if existing_only and actual != expected:
        raise StorageError("Existing project storage is missing reviewed migrations")

    for index, (version, _, statements, expected_schema) in enumerate(plan[len(actual):], start=len(actual)):
        client.query(database_id, f"D1 migration {version}", statements)
        if read_ledger() != expected[: index + 1] or read_schema() != expected_schema:
            raise StorageError("D1 migration readback did not reconcile")
        print(f"D1 migration {version} applied and verified.", flush=True)

    authority = rows("D1 authority readback", "SELECT authority_mode, daily_limit FROM coordination_state")
    supported_modes = {"LEGACY_GITHUB", "FROZEN_FOR_CUTOVER", "D1_ACTIVE", "ROLLED_BACK"}
    if (
        len(authority) != 1
        or authority[0]["daily_limit"] != 250
        or authority[0]["authority_mode"] not in (supported_modes if existing_only else {"LEGACY_GITHUB"})
    ):
        raise StorageError("Remote D1 has unexpected authority state or request ceiling")
    print("Remote D1 schema, migration checksums and request ceiling verified.", flush=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--check-local", action="store_true")
    parser.add_argument("--verify-existing", action="store_true")
    parser.add_argument("--owner-workers-free-confirmed", action="store_true")
    args = parser.parse_args()
    try:
        plan = migration_plan()
        if args.check_local:
            return 0
        account = os.environ.pop("CLOUDFLARE_ACCOUNT_ID", "")
        token = os.environ.pop("CLOUDFLARE_API_TOKEN", "")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", account) or not re.fullmatch(r"[\x21-\x7e]+", token):
            raise StorageError("Cloudflare credentials are missing or malformed")
        client = Cloudflare(account, token)
        database_id = provision(client, account, args.owner_workers_free_confirmed, existing_only=args.verify_existing)
        verify_and_apply(client, database_id, plan, existing_only=args.verify_existing)
    except StorageError as error:
        print(f"Storage verification failed: {error}", flush=True)
        return 1
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print("Storage verification failed: unexpected schema or response format", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

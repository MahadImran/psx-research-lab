#!/usr/bin/env python3
"""
PSX Research Lab — Daily Encrypted D1 Export & Isolated Restore Engine (M3-07).

Guarantees:
- Uses authenticated encryption (AES-256-GCM + HKDF-SHA256 + gzip via aead.mjs)
  with BACKUP_ENCRYPTION_KEY sourced ONLY from approved secret storage / env.
- Fails closed on missing/invalid key, public archive repo, oversized repo/export,
  redirect responses, corrupt SQLite state, schema migration mismatch, readback
  SHA-256 mismatch, or any row/table digest mismatch on restore.
- Never prints secrets, tokens, account/DB IDs, raw rows, or plaintext hashes in
  logs or public sidecar manifests.
- Verifies isolated restore under an in-process socket guard (zero outbound network).
- Zero third-party dependencies (Python 3.11+ stdlib + Node.js >= 22 node:crypto).
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

BACKUP_FORMAT = "PSXBKUP1"
SNAPSHOT_FORMAT = "psx-d1-snapshot-v1"
MANIFEST_FORMAT = "psx-d1-backup-manifest-v1"
DEFAULT_DB_NAME = "psx-research-d1"
DEFAULT_ARCHIVE_REPO = "MahadImran/psx-research-data"
DEFAULT_MAX_REPO_SIZE_KB = 400_000  # ~400 MB soft cap (well under GitHub 1 GB soft limit)
DEFAULT_MAX_EXPORT_BYTES = 128 * 1024 * 1024  # 128 MiB uncompressed SQL/snapshot bound
DEFAULT_RPO_TARGET_HOURS = 24
DEFAULT_INLINE_CONTENT_LIMIT = 1024 * 1024  # GitHub Contents API inline limit (1 MiB)
SENSITIVE_AND_CORE_TABLES = (
    "experiments",
    "experiment_revisions",
    "chat_messages",
    "quota_days",
    "quota_visitors",
    "seen_nonces",
    "coordination_state",
    "data_publications",
    "raw_ingestions",
    "daily_bars",
    "index_history",
    "symbols",
)

_SCRIPT_DIR = Path(__file__).resolve().parent
AEAD_SCRIPT = _SCRIPT_DIR / "aead.mjs"
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_EXPORT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,80}$")
_ACCOUNT_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class BackupError(Exception):
    """Base sanitized error for backup/export/restore failures."""


class BackupSecurityError(BackupError):
    """Raised when encryption, repo privacy, path safety, or integrity checks fail."""


class NetworkBlockedError(BackupError):
    """Raised if code attempts outbound network access during isolated restore."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


@contextmanager
def block_network() -> Iterator[None]:
    """Fail-closed guard guaranteeing zero outbound network sockets during isolated restore."""
    orig_create_connection = socket.create_connection
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise NetworkBlockedError("Outbound network access is forbidden during isolated restore verification.")

    socket.create_connection = _deny  # type: ignore[assignment]
    socket.socket.connect = _deny  # type: ignore[assignment]
    socket.socket.connect_ex = _deny  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.create_connection = orig_create_connection  # type: ignore[assignment]
        socket.socket.connect = orig_connect  # type: ignore[assignment]
        socket.socket.connect_ex = orig_connect_ex  # type: ignore[assignment]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: Optional[datetime] = None) -> str:
    return (dt or _utc_now()).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_utc_iso(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _quote_ident(name: str) -> str:
    if not _SAFE_IDENT_RE.match(name):
        raise BackupSecurityError(f"Unsafe SQL identifier rejected: {name!r}")
    return f'"{name}"'


def _safe_rel_backup_path(path: str) -> str:
    if not path or path.startswith("/") or path.startswith("\\") or "\x00" in path or ".." in Path(path).parts:
        raise BackupSecurityError(f"Unsafe archive backup path rejected: {path!r}")
    return path.lstrip("/")


def _encode_sql_value(val: Any) -> Any:
    """Lossless JSON encoding preserving SQLite storage classes."""
    if val is None:
        return None
    if isinstance(val, bool):
        return {"t": "int", "v": int(val)}
    if isinstance(val, int):
        return {"t": "int", "v": val}
    if isinstance(val, float):
        if not math.isfinite(val):
            raise BackupError(f"Non-finite REAL value encountered during export: {val!r}")
        if val == 0.0 and math.copysign(1.0, val) < 0:
            return {"t": "real", "v": "-0.0"}
        return {"t": "real", "v": repr(val)}
    if isinstance(val, str):
        return {"t": "text", "v": val}
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return {"t": "blob", "v": base64.b64encode(raw).decode("ascii")}
    raise BackupError(f"Unsupported SQLite value type: {type(val).__name__}")


def _decode_sql_value(encoded: Any) -> Any:
    if encoded is None:
        return None
    if not isinstance(encoded, dict) or "t" not in encoded or "v" not in encoded:
        raise BackupError("Malformed encoded SQL cell value in snapshot")
    kind = encoded["t"]
    val = encoded["v"]
    if kind == "int":
        if type(val) is not int:
            raise BackupError("Malformed integer cell in snapshot")
        return val
    if kind == "real":
        parsed = float(val)
        if not math.isfinite(parsed):
            raise BackupError("Non-finite REAL cell in snapshot")
        return parsed
    if kind == "text":
        if not isinstance(val, str):
            raise BackupError("Malformed text cell in snapshot")
        return val
    if kind == "blob":
        if not isinstance(val, str):
            raise BackupError("Malformed blob cell in snapshot")
        return base64.b64decode(val.encode("ascii"), validate=True)
    raise BackupError(f"Unknown encoded SQL cell type: {kind!r}")


def _normalize_ddl_sql(sql: str) -> str:
    return "\n".join(line.rstrip() for line in sql.strip().splitlines()).strip()


def _is_internal_object(name: str) -> bool:
    return name.startswith("sqlite_") or name.startswith("_cf_")


def _row_sort_key(encoded_row: List[Any]) -> str:
    return json.dumps(encoded_row, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def export_sqlite_snapshot(
    db_path: str | Path,
    *,
    database_name: str = DEFAULT_DB_NAME,
    exported_at_utc: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Produce a deterministic, type-preserving canonical snapshot from a local SQLite DB,
    including per-table SHA-256 hashes, row counts, migration ledger, and integrityDigest.
    """
    db_file = Path(db_path)
    if not db_file.is_file():
        raise BackupError(f"Source SQLite database not found: {db_file}")

    conn = sqlite3.connect(f"{db_file.resolve().as_uri()}?mode=ro", uri=True)
    try:
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity_rows != [("ok",)]:
            raise BackupError("Source SQLite PRAGMA integrity_check failed")

        schema_rows = conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_schema
            WHERE type IN ('table', 'index', 'trigger', 'view')
              AND sql IS NOT NULL
            ORDER BY
              CASE type WHEN 'table' THEN 0 WHEN 'index' THEN 1 WHEN 'view' THEN 2 ELSE 3 END,
              name ASC
            """
        ).fetchall()

        schema_objects: List[Dict[str, str]] = []
        table_names: List[str] = []
        for obj_type, name, tbl_name, sql in schema_rows:
            if _is_internal_object(name) or (tbl_name and _is_internal_object(tbl_name)):
                continue
            _quote_ident(name)  # validate safe identifier
            norm_sql = _normalize_ddl_sql(sql)
            schema_objects.append(
                {
                    "type": str(obj_type),
                    "name": str(name),
                    "tblName": str(tbl_name or name),
                    "sql": norm_sql,
                }
            )
            if obj_type == "table":
                table_names.append(str(name))

        schema_sha256 = _sha256_bytes(_canonical_json_bytes(schema_objects))
        tables_data: Dict[str, Dict[str, Any]] = {}
        table_counts: Dict[str, int] = {}
        table_hashes: Dict[str, str] = {}

        for table in sorted(table_names):
            qtable = _quote_ident(table)
            info_rows = conn.execute(f"PRAGMA table_info({qtable})").fetchall()
            columns = [str(r[1]) for r in info_rows]
            for col in columns:
                _quote_ident(col)
            pk_cols = [str(r[1]) for r in sorted((r for r in info_rows if r[5] > 0), key=lambda r: r[5])]
            qcols = ", ".join(_quote_ident(c) for c in columns)
            raw_rows = conn.execute(f"SELECT {qcols} FROM {qtable}").fetchall()
            encoded_rows = [[_encode_sql_value(cell) for cell in row] for row in raw_rows]

            if pk_cols:
                pk_indices = [columns.index(c) for c in pk_cols]
                encoded_rows.sort(key=lambda r: _row_sort_key([r[i] for i in pk_indices]))
            else:
                encoded_rows.sort(key=_row_sort_key)

            table_payload = {"columns": columns, "rows": encoded_rows}
            table_sha = _sha256_bytes(_canonical_json_bytes(table_payload))
            tables_data[table] = table_payload
            table_counts[table] = len(encoded_rows)
            table_hashes[table] = table_sha

        schema_migrations: Dict[str, str] = {}
        if "schema_migrations" in tables_data:
            mig_rows = conn.execute(
                "SELECT version, checksum_sha256 FROM schema_migrations ORDER BY version ASC"
            ).fetchall()
            for version, checksum in mig_rows:
                schema_migrations[str(version)] = str(checksum)
        schema_version = max(schema_migrations.keys()) if schema_migrations else None

        # Preserve AUTOINCREMENT high-water marks so restored tables never reuse IDs.
        sqlite_sequence: Dict[str, int] = {}
        has_seq = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'sqlite_sequence'"
        ).fetchone()
        if has_seq is not None:
            for seq_name, seq_val in conn.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name ASC").fetchall():
                name_str = str(seq_name)
                if name_str in tables_data and type(seq_val) is int:
                    sqlite_sequence[name_str] = seq_val

        sensitive_present = [t for t in SENSITIVE_AND_CORE_TABLES if t in table_counts]
        integrity_input = {
            "format": SNAPSHOT_FORMAT,
            "schemaSha256": schema_sha256,
            "tableCounts": table_counts,
            "tableHashes": table_hashes,
            "schemaMigrations": schema_migrations,
            "sqliteSequence": sqlite_sequence,
        }
        integrity_digest = _sha256_bytes(_canonical_json_bytes(integrity_input))

        return {
            "format": SNAPSHOT_FORMAT,
            "databaseName": database_name,
            "exportedAtUtc": exported_at_utc or _utc_iso(),
            "schemaVersion": schema_version,
            "schemaMigrations": schema_migrations,
            "sqliteSequence": sqlite_sequence,
            "schemaSha256": schema_sha256,
            "schema": schema_objects,
            "tableCounts": table_counts,
            "tableHashes": table_hashes,
            "totalRows": sum(table_counts.values()),
            "sensitiveTablesPresent": sensitive_present,
            "integrityDigest": integrity_digest,
            "tables": tables_data,
        }
    finally:
        conn.close()


def restore_snapshot_to_sqlite(
    snapshot: Dict[str, Any],
    target_db_path: str | Path,
) -> Dict[str, Any]:
    """
    Restore a canonical snapshot into a fresh isolated local SQLite database under
    a fail-closed socket guard, then verify schema, row counts, per-table SHA-256
    hashes, migration ledger, FK integrity, PRAGMA integrity_check, and overall
    integrityDigest.
    """
    if not isinstance(snapshot, dict) or snapshot.get("format") != SNAPSHOT_FORMAT:
        raise BackupSecurityError("Invalid or unsupported backup snapshot format")

    target_path = Path(target_db_path)
    if target_path.exists():
        raise BackupError(f"Refusing to overwrite existing database at {target_path}; target must be isolated")
    target_path.parent.mkdir(parents=True, exist_ok=True)

    schema_objects = snapshot.get("schema")
    tables_data = snapshot.get("tables")
    if not isinstance(schema_objects, list) or not isinstance(tables_data, dict):
        raise BackupSecurityError("Snapshot missing schema or tables section")

    # Verify schemaSha256 before executing any DDL.
    actual_schema_sha = _sha256_bytes(_canonical_json_bytes(schema_objects))
    expected_schema_sha = snapshot.get("schemaSha256")
    if not isinstance(expected_schema_sha, str) or actual_schema_sha != expected_schema_sha:
        raise BackupSecurityError(
            f"Snapshot schema SHA-256 mismatch: expected={expected_schema_sha} actual={actual_schema_sha}"
        )

    t0 = time.monotonic()
    with block_network():
        conn = sqlite3.connect(str(target_path))
        try:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN")
            # 1. Create tables first.
            for obj in schema_objects:
                if obj.get("type") == "table":
                    conn.execute(str(obj["sql"]))

            # 2. Insert all rows with parameterized queries preserving SQLite types.
            for table_name in sorted(tables_data.keys()):
                qtable = _quote_ident(table_name)
                t_obj = tables_data[table_name]
                if not isinstance(t_obj, dict):
                    raise BackupSecurityError(f"Malformed table payload for {table_name}")
                columns = t_obj.get("columns")
                rows = t_obj.get("rows")
                if not isinstance(columns, list) or not isinstance(rows, list):
                    raise BackupSecurityError(f"Malformed columns/rows for {table_name}")
                expected_hash = (snapshot.get("tableHashes") or {}).get(table_name)
                actual_hash = _sha256_bytes(_canonical_json_bytes(t_obj))
                if actual_hash != expected_hash:
                    raise BackupSecurityError(f"Table SHA-256 mismatch for {table_name} before restore")
                if not columns:
                    continue
                qcols = ", ".join(_quote_ident(str(c)) for c in columns)
                placeholders = ", ".join("?" for _ in columns)
                sql = f"INSERT INTO {qtable} ({qcols}) VALUES ({placeholders})"
                decoded_rows = [tuple(_decode_sql_value(cell) for cell in row) for row in rows]
                if decoded_rows:
                    conn.executemany(sql, decoded_rows)

            # 3. Restore sqlite_sequence high-water marks for AUTOINCREMENT tables.
            seq_map = snapshot.get("sqliteSequence") or {}
            if seq_map:
                if not isinstance(seq_map, dict):
                    raise BackupSecurityError("Malformed sqliteSequence section in snapshot")
                has_seq = conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'sqlite_sequence'"
                ).fetchone()
                if has_seq is None:
                    raise BackupSecurityError("Snapshot contains sqliteSequence but target schema has no sqlite_sequence")
                for seq_name, seq_val in sorted(seq_map.items()):
                    if seq_name not in tables_data or type(seq_val) is not int or seq_val < 0:
                        raise BackupSecurityError(f"Invalid sqlite_sequence entry: {seq_name!r}")
                    conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (seq_name,))
                    conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (seq_name, seq_val))

            # 4. Restore non-internal secondary DDL: indexes, views, triggers.
            for obj in schema_objects:
                if obj.get("type") in ("index", "view", "trigger"):
                    conn.execute(str(obj["sql"]))

            conn.commit()

            # 4. Enforce foreign keys and structural integrity.
            conn.execute("PRAGMA foreign_keys = ON")
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_issues:
                raise BackupSecurityError(f"Restored database failed foreign_key_check ({len(fk_issues)} violations)")
            integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
            if integrity_rows != [("ok",)]:
                raise BackupSecurityError("Restored database failed PRAGMA integrity_check")
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            conn.close()
            try:
                target_path.unlink(missing_ok=True)
            except Exception:
                pass
            raise
        else:
            conn.close()

        # 5. Re-export the restored database and verify byte-for-byte digest parity.
        reexported = export_sqlite_snapshot(
            target_path,
            database_name=str(snapshot.get("databaseName") or DEFAULT_DB_NAME),
            exported_at_utc=str(snapshot.get("exportedAtUtc") or _utc_iso()),
        )

    if reexported["tableCounts"] != snapshot.get("tableCounts"):
        raise BackupSecurityError("Restored tableCounts do not match backup snapshot")
    if reexported["tableHashes"] != snapshot.get("tableHashes"):
        raise BackupSecurityError("Restored tableHashes do not match backup snapshot")
    if reexported["schemaMigrations"] != snapshot.get("schemaMigrations"):
        raise BackupSecurityError("Restored schema_migrations ledger does not match backup snapshot")
    if reexported["sqliteSequence"] != (snapshot.get("sqliteSequence") or {}):
        raise BackupSecurityError("Restored sqlite_sequence high-water marks do not match backup snapshot")
    if reexported["integrityDigest"] != snapshot.get("integrityDigest"):
        raise BackupSecurityError("Restored integrityDigest does not match backup snapshot")

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "status": "OK",
        "databaseName": reexported["databaseName"],
        "exportedAtUtc": reexported["exportedAtUtc"],
        "schemaVersion": reexported["schemaVersion"],
        "schemaMigrations": reexported["schemaMigrations"],
        "tableCount": len(reexported["tableCounts"]),
        "totalRows": reexported["totalRows"],
        "tableCounts": reexported["tableCounts"],
        "tableHashes": reexported["tableHashes"],
        "integrityDigest": reexported["integrityDigest"],
        "sensitiveTablesPresent": reexported["sensitiveTablesPresent"],
        "restoreElapsedMs": elapsed_ms,
        "networkCallsAttempted": 0,
    }


def _run_aead(
    action: str,
    args: Sequence[str],
    *,
    encryption_key: Optional[str] = None,
) -> Dict[str, Any]:
    if not AEAD_SCRIPT.is_file():
        raise BackupError(f"Encryption helper not found: {AEAD_SCRIPT}")
    env = dict(os.environ)
    if encryption_key is not None:
        env["BACKUP_ENCRYPTION_KEY"] = encryption_key
    elif action in ("encrypt", "decrypt") and not env.get("BACKUP_ENCRYPTION_KEY", "").strip():
        raise BackupSecurityError("BACKUP_ENCRYPTION_KEY secret is missing or empty")

    proc = subprocess.run(
        ["node", str(AEAD_SCRIPT), action, *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err_msg = "AEAD helper failed"
        if proc.stderr.strip():
            try:
                parsed = json.loads(proc.stderr.strip().splitlines()[-1])
                err_msg = str(parsed.get("error") or err_msg)
            except ValueError:
                err_msg = proc.stderr.strip().splitlines()[-1][:200]
        raise BackupSecurityError(err_msg)
    try:
        result = json.loads(proc.stdout.strip())
    except ValueError as exc:
        raise BackupSecurityError("AEAD helper returned invalid JSON metadata") from exc
    if not isinstance(result, dict) or result.get("status") != "OK":
        raise BackupSecurityError("AEAD helper reported failure")
    return result


def build_sidecar_manifest(
    *,
    export_id: str,
    database_name: str,
    exported_at_utc: str,
    backup_path: str,
    crypto_meta: Dict[str, Any],
    snapshot: Dict[str, Any],
    readback_verified_at_utc: Optional[str] = None,
    restore_verified_at_utc: Optional[str] = None,
    measured_rto_ms: Optional[float] = None,
    rpo_target_hours: int = DEFAULT_RPO_TARGET_HOURS,
) -> Dict[str, Any]:
    """
    Build strictly non-sensitive sidecar metadata committed beside the encrypted blob.
    Contains NO table rows, NO user/research content, and NO plaintext content hashes.
    """
    return {
        "format": MANIFEST_FORMAT,
        "exportId": export_id,
        "databaseName": database_name,
        "exportedAtUtc": exported_at_utc,
        "backupPath": _safe_rel_backup_path(backup_path),
        "ciphertextSha256": crypto_meta["ciphertextSha256"],
        "ciphertextBytes": int(crypto_meta["ciphertextBytes"]),
        "keyId": crypto_meta["keyId"],
        "algorithm": crypto_meta["algorithm"],
        "kdf": crypto_meta["kdf"],
        "formatVersion": int(crypto_meta["formatVersion"]),
        "schemaVersion": snapshot.get("schemaVersion"),
        "tableCount": len(snapshot.get("tableCounts") or {}),
        "totalRows": int(snapshot.get("totalRows") or 0),
        "rpoTargetHours": int(rpo_target_hours),
        "readbackVerifiedAtUtc": readback_verified_at_utc,
        "restoreVerifiedAtUtc": restore_verified_at_utc,
        "measuredRtoMs": measured_rto_ms,
    }


def make_export_id(now: Optional[datetime] = None) -> str:
    dt = now or _utc_now()
    return f"d1-{dt.strftime('%Y%m%dT%H%M%SZ')}"


def make_backup_paths(export_id: str, exported_at_utc: str) -> Tuple[str, str]:
    if not _EXPORT_ID_RE.match(export_id):
        raise BackupSecurityError(f"Invalid exportId: {export_id!r}")
    dt = _parse_utc_iso(exported_at_utc)
    prefix = f"backups/d1/{dt.strftime('%Y/%m')}/{export_id}"
    return f"{prefix}.enc", f"{prefix}.manifest.json"


def encrypt_snapshot_file(
    snapshot: Dict[str, Any],
    enc_out_path: str | Path,
    *,
    export_id: str,
    encryption_key: Optional[str] = None,
) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="psx-bkup-enc-") as tmp:
        raw_path = Path(tmp) / "snapshot.json"
        raw_bytes = _canonical_json_bytes(snapshot)
        raw_path.write_bytes(raw_bytes)
        os.chmod(raw_path, 0o600)
        return _run_aead(
            "encrypt",
            [
                "--in",
                str(raw_path),
                "--out",
                str(enc_out_path),
                "--export-id",
                export_id,
                "--created-at",
                str(snapshot["exportedAtUtc"]),
            ],
            encryption_key=encryption_key,
        )


def decrypt_and_verify_restore(
    enc_path: str | Path,
    *,
    expected_ciphertext_sha256: Optional[str] = None,
    target_db_path: Optional[str | Path] = None,
    encryption_key: Optional[str] = None,
    max_plaintext_bytes: int = DEFAULT_MAX_EXPORT_BYTES * 2,
) -> Dict[str, Any]:
    enc_file = Path(enc_path)
    if not enc_file.is_file():
        raise BackupError(f"Encrypted backup file not found: {enc_file}")

    actual_ct_sha = _sha256_bytes(enc_file.read_bytes())
    if expected_ciphertext_sha256 is not None:
        if not _HEX64_RE.match(expected_ciphertext_sha256):
            raise BackupSecurityError("Invalid expected ciphertext SHA-256")
        if actual_ct_sha.lower() != expected_ciphertext_sha256.lower():
            raise BackupSecurityError(
                f"Ciphertext SHA-256 mismatch before decrypt: expected={expected_ciphertext_sha256} actual={actual_ct_sha}"
            )

    with tempfile.TemporaryDirectory(prefix="psx-bkup-dec-") as tmp:
        plain_path = Path(tmp) / "snapshot.json"
        dec_meta = _run_aead(
            "decrypt",
            [
                "--in",
                str(enc_file),
                "--out",
                str(plain_path),
                "--max-plaintext-bytes",
                str(max_plaintext_bytes),
            ],
            encryption_key=encryption_key,
        )
        try:
            snapshot = json.loads(plain_path.read_bytes().decode("utf-8"))
        except Exception as exc:
            raise BackupSecurityError("Decrypted payload is not valid JSON") from exc

        if target_db_path is not None:
            restore_report = restore_snapshot_to_sqlite(snapshot, target_db_path)
        else:
            restore_report = restore_snapshot_to_sqlite(snapshot, Path(tmp) / "isolated-restore.sqlite")

    exported_dt = _parse_utc_iso(restore_report["exportedAtUtc"])
    rpo_seconds = max(0, int((_utc_now() - exported_dt).total_seconds()))
    return {
        **restore_report,
        "keyId": dec_meta["keyId"],
        "exportId": dec_meta["exportId"],
        "ciphertextSha256": actual_ct_sha,
        "ciphertextBytes": dec_meta["ciphertextBytes"],
        "rpoSeconds": rpo_seconds,
    }


def _split_sql_statements(sql_text: str) -> List[str]:
    """
    Split SQLite dump text into statements on top-level semicolons while respecting
    single/double/backtick/bracket quoting and `--` / `/* */` comments.
    """
    statements: List[str] = []
    buf: List[str] = []
    n = len(sql_text)
    i = 0
    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""

        # Line comment: -- ...\n
        if ch == "-" and nxt == "-":
            start = i
            i += 2
            while i < n and sql_text[i] != "\n":
                i += 1
            buf.append(sql_text[start:i])
            continue

        # Block comment: /* ... */
        if ch == "/" and nxt == "*":
            start = i
            end = sql_text.find("*/", i + 2)
            if end == -1:
                raise BackupSecurityError("Unterminated block comment in D1 SQL dump")
            i = end + 2
            buf.append(sql_text[start:i])
            continue

        # Quoted strings & identifiers: '...', "...", `...`
        if ch in ("'", '"', "`"):
            quote_ch = ch
            start = i
            i += 1
            closed = False
            while i < n:
                if sql_text[i] == quote_ch:
                    if i + 1 < n and sql_text[i + 1] == quote_ch:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise BackupSecurityError("Unterminated quoted token in D1 SQL dump")
            buf.append(sql_text[start:i])
            continue

        # Bracketed identifier: [...]
        if ch == "[":
            start = i
            end = sql_text.find("]", i + 1)
            if end == -1:
                raise BackupSecurityError("Unterminated bracketed identifier in D1 SQL dump")
            i = end + 1
            buf.append(sql_text[start:i])
            continue

        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    trailing = "".join(buf).strip()
    if trailing:
        statements.append(trailing)
    return statements


def _strip_sql_comments_leading(stmt: str) -> str:
    """Strip leading whitespace and SQL comments to inspect statement head safely."""
    n = len(stmt)
    i = 0
    while i < n:
        ch = stmt[i]
        if ch.isspace():
            i += 1
        elif ch == "-" and i + 1 < n and stmt[i + 1] == "-":
            i += 2
            while i < n and stmt[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and stmt[i + 1] == "*":
            end = stmt.find("*/", i + 2)
            if end == -1:
                break
            i = end + 2
        else:
            break
    return stmt[i:]


def _unquote_sql_ident(token: str) -> str:
    t = token.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "`"):
        return t[1:-1].replace(t[0] * 2, t[0])
    if len(t) >= 2 and t[0] == "[" and t[-1] == "]":
        return t[1:-1]
    return t


_IDENT_TOKEN = r'(?:"(?:""|[^"])*"|`(?:``|[^`])*`|\[[^\]]*\]|[A-Za-z_][A-Za-z0-9_]*)'
_CREATE_TARGET_RE = re.compile(
    rf"^CREATE\s+(?:TEMP(?:ORARY)?\s+)?(?:VIRTUAL\s+)?(?:UNIQUE\s+)?(?:TABLE|INDEX|VIEW|TRIGGER)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:{_IDENT_TOKEN}\.)?({_IDENT_TOKEN})",
    re.IGNORECASE,
)
_CREATE_INDEX_ON_RE = re.compile(
    rf"^CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:{_IDENT_TOKEN}\.)?{_IDENT_TOKEN}\s+ON\s+({_IDENT_TOKEN})",
    re.IGNORECASE,
)
_INSERT_TARGET_RE = re.compile(
    rf"^(?:INSERT|REPLACE)\s+(?:OR\s+(?:ABORT|FAIL|IGNORE|REPLACE|ROLLBACK)\s+)?INTO\s+(?:{_IDENT_TOKEN}\.)?({_IDENT_TOKEN})",
    re.IGNORECASE,
)
_PRAGMA_FK_ON_RE = re.compile(
    r"^PRAGMA\s+(?:main\.)?foreign_keys\s*=\s*(?:ON|TRUE|1)\s*$",
    re.IGNORECASE,
)


def _should_skip_d1_internal_stmt(stmt: str) -> bool:
    head = _strip_sql_comments_leading(stmt)
    if not head:
        return True
    if _PRAGMA_FK_ON_RE.match(head):
        return True
    for regex in (_CREATE_TARGET_RE, _CREATE_INDEX_ON_RE, _INSERT_TARGET_RE):
        m = regex.match(head)
        if m and _unquote_sql_ident(m.group(1)).lower().startswith("_cf_"):
            return True
    return False


def _load_sql_dump_to_sqlite(sql_bytes: bytes, target_db_path: Path) -> None:
    if len(sql_bytes) > DEFAULT_MAX_EXPORT_BYTES:
        raise BackupSecurityError("D1 SQL dump exceeds safety byte limit")
    sql_text = sql_bytes.decode("utf-8")
    statements = _split_sql_statements(sql_text)

    conn = sqlite3.connect(str(target_db_path))
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        for stmt in statements:
            if _should_skip_d1_internal_stmt(stmt):
                continue
            conn.execute(stmt)
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")
        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            raise BackupSecurityError(f"Exported D1 SQL dump failed foreign_key_check ({len(fk_issues)} violations)")
        integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
        if integrity_rows != [("ok",)]:
            raise BackupSecurityError("Exported D1 SQL dump failed PRAGMA integrity_check")
    finally:
        conn.close()


class CloudflareD1Exporter:
    """Bounded Cloudflare D1 REST API exporter using polling output format."""

    def __init__(
        self,
        account_id: str,
        api_token: str,
        *,
        api_base: str = "https://api.cloudflare.com/client/v4",
        allow_insecure_local: bool = False,
        max_export_bytes: int = DEFAULT_MAX_EXPORT_BYTES,
        max_polls: int = 20,
        poll_interval_sec: float = 2.0,
    ) -> None:
        if not _ACCOUNT_ID_RE.match(account_id):
            raise BackupSecurityError("Malformed CLOUDFLARE_ACCOUNT_ID")
        if not api_token.strip():
            raise BackupSecurityError("Missing CLOUDFLARE_API_TOKEN")
        self.origin = f"{api_base.rstrip('/')}/accounts/{account_id}"
        self.headers = {"Authorization": f"Bearer {api_token.strip()}", "Accept": "application/json"}
        self.allow_insecure_local = allow_insecure_local
        self.max_export_bytes = max_export_bytes
        self.max_polls = max_polls
        self.poll_interval_sec = poll_interval_sec
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request_json(self, label: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.origin + path, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with self.opener.open(req, timeout=20) as resp:
                raw = resp.read(2_000_001)
            if len(raw) > 2_000_000:
                raise BackupError(f"{label}: Cloudflare response exceeded limit")
            parsed = json.loads(raw.decode("utf-8"))
        except HTTPError as err:
            raise BackupError(f"{label}: HTTP {err.code}") from None
        except (URLError, OSError, ValueError):
            raise BackupError(f"{label}: Cloudflare API unavailable or malformed JSON") from None
        if not isinstance(parsed, dict) or parsed.get("success") is not True:
            raise BackupError(f"{label}: Cloudflare rejected request")
        return parsed

    def _download_signed_sql(self, signed_url: str) -> bytes:
        parsed = urlparse(signed_url)
        if parsed.scheme == "http" and self.allow_insecure_local and parsed.hostname in ("127.0.0.1", "localhost"):
            pass
        elif parsed.scheme != "https":
            raise BackupSecurityError("Refusing non-HTTPS D1 export download URL")
        req = Request(signed_url, headers={"Accept": "application/sql, text/plain, */*"}, method="GET")
        try:
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read(self.max_export_bytes + 1)
        except HTTPError as err:
            raise BackupError(f"D1 export download: HTTP {err.code}") from None
        except (URLError, OSError):
            raise BackupError("D1 export download failed") from None
        if len(raw) > self.max_export_bytes:
            raise BackupSecurityError("D1 export SQL dump exceeded safety limit")
        if not raw.strip():
            raise BackupError("D1 export SQL dump is empty")
        return raw

    def find_database_uuid(self, database_name: str = DEFAULT_DB_NAME) -> str:
        for page in range(1, 6):
            envelope = self._request_json("D1 database list", f"/d1/database?page={page}&per_page=20")
            rows = envelope.get("result")
            if not isinstance(rows, list):
                raise BackupError("D1 database list returned invalid format")
            for row in rows:
                if isinstance(row, dict) and row.get("name") == database_name:
                    uuid = row.get("uuid")
                    if isinstance(uuid, str) and _UUID_RE.match(uuid.strip()):
                        return uuid.strip()
                    raise BackupSecurityError("Malformed D1 database UUID returned by Cloudflare")
            if len(rows) < 20:
                break
        raise BackupError(f"D1 database not found: {database_name}")

    def export_canonical_snapshot(self, database_name: str = DEFAULT_DB_NAME) -> Dict[str, Any]:
        db_uuid = self.find_database_uuid(database_name)
        bookmark: Optional[str] = None
        signed_url: Optional[str] = None
        for _ in range(self.max_polls):
            payload: Dict[str, Any] = {"output_format": "polling"}
            if bookmark:
                payload["current_bookmark"] = bookmark
            envelope = self._request_json("D1 export", f"/d1/database/{db_uuid}/export", payload)
            result = envelope.get("result") or {}
            status = result.get("status")
            if status == "complete":
                res_obj = result.get("result") or {}
                signed_url = res_obj.get("signed_url") or result.get("signed_url")
                if not isinstance(signed_url, str) or not signed_url.strip():
                    raise BackupError("D1 export completed without signed_url")
                break
            if status == "error":
                raise BackupError("D1 export reported error status")
            next_bookmark = result.get("at_bookmark")
            if isinstance(next_bookmark, str) and next_bookmark:
                bookmark = next_bookmark
            if self.poll_interval_sec > 0:
                time.sleep(self.poll_interval_sec)

        if not signed_url:
            raise BackupError("D1 export polling timed out before completion")

        sql_bytes = self._download_signed_sql(signed_url)
        with tempfile.TemporaryDirectory(prefix="psx-d1-sql-") as tmp:
            temp_db = Path(tmp) / "exported.sqlite"
            _load_sql_dump_to_sqlite(sql_bytes, temp_db)
            return export_sqlite_snapshot(temp_db, database_name=database_name)


class GitHubBackupPublisher:
    """Private GitHub archive publisher with strict private-repo guard and readback check."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        api_base: str = "https://api.github.com",
        max_repo_size_kb: int = DEFAULT_MAX_REPO_SIZE_KB,
    ) -> None:
        if not _REPO_RE.match(repo):
            raise BackupSecurityError(f"Invalid archive repository identifier: {repo!r}")
        if not token.strip():
            raise BackupSecurityError("Missing DATA_REPO_TOKEN")
        self.repo = repo
        self.api_base = api_base.rstrip("/")
        self.max_repo_size_kb = max_repo_size_kb
        self.headers = {
            "Authorization": f"Bearer {token.strip()}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "PSXResearchLabBackup/1.0",
        }
        self.opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _request_json(
        self,
        label: str,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
        *,
        allow_404: bool = False,
    ) -> Optional[Dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = dict(self.headers)
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(f"{self.api_base}{path}", data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=30) as resp:
                raw = resp.read(150_000_001)
            if len(raw) > 150_000_000:
                raise BackupSecurityError(f"{label}: GitHub API response exceeded safety limit")
            parsed = json.loads(raw.decode("utf-8"))
        except HTTPError as err:
            if allow_404 and err.code == 404:
                return None
            raise BackupError(f"{label}: HTTP {err.code}") from None
        except (URLError, OSError, ValueError):
            raise BackupError(f"{label}: GitHub API unavailable or malformed JSON") from None
        if not isinstance(parsed, dict):
            raise BackupError(f"{label}: unexpected GitHub response shape")
        return parsed

    def verify_private_repo(self, *, check_size: bool = True) -> Dict[str, Any]:
        meta = self._request_json("Archive repo preflight", "GET", f"/repos/{self.repo}")
        if not meta or meta.get("private") is not True:
            raise BackupSecurityError(f"Refusing to commit encrypted backup to non-private repository {self.repo}")
        size_kb = meta.get("size")
        if check_size:
            if type(size_kb) is not int or size_kb < 0:
                raise BackupSecurityError("Archive repository size metadata missing or invalid")
            if size_kb > self.max_repo_size_kb:
                raise BackupSecurityError(
                    f"Archive repository size ({size_kb} KB) exceeds configured headroom cap ({self.max_repo_size_kb} KB)"
                )
        return {
            "private": True,
            "sizeKb": size_kb if type(size_kb) is int else 0,
            "defaultBranch": str(meta.get("default_branch") or "main"),
        }

    def get_file_bytes(self, rel_path: str) -> Tuple[bytes, str]:
        safe_path = _safe_rel_backup_path(rel_path)
        encoded_path = quote(safe_path, safe="/")
        meta = self._request_json("Archive readback", "GET", f"/repos/{self.repo}/contents/{encoded_path}")
        if not meta:
            raise BackupError(f"Archive file not found during readback: {safe_path}")
        blob_sha = str(meta.get("sha") or "")
        content_b64 = meta.get("content")
        encoding = meta.get("encoding")
        if isinstance(content_b64, str) and content_b64.strip() and encoding == "base64":
            data = base64.b64decode(content_b64.replace("\n", "").encode("ascii"), validate=True)
            return data, blob_sha
        # Files > 1 MiB omit inline `content`; fetch through Git Blobs API.
        if blob_sha:
            blob = self._request_json("Archive blob readback", "GET", f"/repos/{self.repo}/git/blobs/{blob_sha}")
            if blob and blob.get("encoding") == "base64" and isinstance(blob.get("content"), str):
                data = base64.b64decode(blob["content"].replace("\n", "").encode("ascii"), validate=True)
                return data, blob_sha
        raise BackupError(f"Could not read back bytes for archive path: {safe_path}")

    def put_file(
        self,
        rel_path: str,
        content: bytes,
        message: str,
        *,
        allow_overwrite: bool = False,
    ) -> str:
        safe_path = _safe_rel_backup_path(rel_path)
        encoded_path = quote(safe_path, safe="/")
        existing = self._request_json(
            "Archive existence check", "GET", f"/repos/{self.repo}/contents/{encoded_path}", allow_404=True
        )
        if existing and not allow_overwrite:
            raise BackupSecurityError(f"Refusing to overwrite immutable backup object: {safe_path}")
        payload: Dict[str, Any] = {
            "message": message,
            "content": base64.b64encode(content).decode("ascii"),
        }
        if existing and existing.get("sha"):
            payload["sha"] = existing["sha"]
        resp = self._request_json("Archive commit", "PUT", f"/repos/{self.repo}/contents/{encoded_path}", payload)
        commit_sha = str(((resp or {}).get("commit") or {}).get("sha") or "")
        if not commit_sha:
            raise BackupError(f"Archive commit returned no commit SHA for {safe_path}")
        return commit_sha


def run_backup_pipeline(
    *,
    snapshot: Dict[str, Any],
    publisher: GitHubBackupPublisher,
    export_id: Optional[str] = None,
    encryption_key: Optional[str] = None,
    rpo_target_hours: int = DEFAULT_RPO_TARGET_HOURS,
) -> Dict[str, Any]:
    """
    Encrypt snapshot -> verify private archive -> commit immutable .enc ->
    read back .enc bytes from archive -> verify ciphertext SHA-256 ->
    decrypt & restore into fresh isolated SQLite DB under socket guard ->
    commit sidecar manifest & update latest.json pointer.
    """
    exp_id = export_id or make_export_id(_parse_utc_iso(snapshot["exportedAtUtc"]))
    enc_rel, manifest_rel = make_backup_paths(exp_id, snapshot["exportedAtUtc"])
    repo_meta = publisher.verify_private_repo()

    with tempfile.TemporaryDirectory(prefix="psx-bkup-run-") as tmp:
        enc_path = Path(tmp) / f"{exp_id}.enc"
        crypto_meta = encrypt_snapshot_file(
            snapshot, enc_path, export_id=exp_id, encryption_key=encryption_key
        )
        enc_bytes = enc_path.read_bytes()
        expected_ct_sha = str(crypto_meta["ciphertextSha256"])

        enc_commit_sha = publisher.put_file(
            enc_rel,
            enc_bytes,
            f"backup(d1): add encrypted snapshot {exp_id}",
            allow_overwrite=False,
        )

        # Mandatory readback from remote private archive (never trust local file as proof).
        readback_bytes, _blob_sha = publisher.get_file_bytes(enc_rel)
        readback_sha = _sha256_bytes(readback_bytes)
        if readback_sha.lower() != expected_ct_sha.lower():
            raise BackupSecurityError(
                f"Remote archive readback SHA-256 mismatch: expected={expected_ct_sha} actual={readback_sha}"
            )
        readback_at = _utc_iso()

        readback_path = Path(tmp) / f"{exp_id}.readback.enc"
        readback_path.write_bytes(readback_bytes)
        os.chmod(readback_path, 0o600)

        restore_report = decrypt_and_verify_restore(
            readback_path,
            expected_ciphertext_sha256=expected_ct_sha,
            encryption_key=encryption_key,
        )
        if restore_report["integrityDigest"] != snapshot["integrityDigest"]:
            raise BackupSecurityError("Post-readback isolated restore integrityDigest mismatch")
        restore_at = _utc_iso()

        manifest = build_sidecar_manifest(
            export_id=exp_id,
            database_name=str(snapshot["databaseName"]),
            exported_at_utc=str(snapshot["exportedAtUtc"]),
            backup_path=enc_rel,
            crypto_meta=crypto_meta,
            snapshot=snapshot,
            readback_verified_at_utc=readback_at,
            restore_verified_at_utc=restore_at,
            measured_rto_ms=restore_report["restoreElapsedMs"],
            rpo_target_hours=rpo_target_hours,
        )
        manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        manifest_commit_sha = publisher.put_file(
            manifest_rel,
            manifest_bytes,
            f"backup(d1): add manifest for {exp_id}",
            allow_overwrite=False,
        )

        latest_pointer = {
            "format": MANIFEST_FORMAT,
            "exportId": exp_id,
            "manifestPath": manifest_rel,
            "backupPath": enc_rel,
            "ciphertextSha256": expected_ct_sha,
            "ciphertextBytes": int(crypto_meta["ciphertextBytes"]),
            "keyId": crypto_meta["keyId"],
            "exportedAtUtc": str(snapshot["exportedAtUtc"]),
            "updatedAtUtc": restore_at,
            "schemaVersion": snapshot.get("schemaVersion"),
            "measuredRtoMs": restore_report["restoreElapsedMs"],
            "rpoTargetHours": int(rpo_target_hours),
        }
        latest_bytes = json.dumps(latest_pointer, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        latest_commit_sha = publisher.put_file(
            "backups/d1/latest.json",
            latest_bytes,
            f"backup(d1): advance latest pointer to {exp_id}",
            allow_overwrite=True,
        )

    return {
        "status": "OK",
        "exportId": exp_id,
        "backupPath": enc_rel,
        "manifestPath": manifest_rel,
        "encCommitSha": enc_commit_sha,
        "manifestCommitSha": manifest_commit_sha,
        "latestCommitSha": latest_commit_sha,
        "repoPrivate": repo_meta["private"],
        "repoSizeKb": repo_meta["sizeKb"],
        "keyId": crypto_meta["keyId"],
        "algorithm": crypto_meta["algorithm"],
        "ciphertextSha256": expected_ct_sha,
        "ciphertextBytes": int(crypto_meta["ciphertextBytes"]),
        "schemaVersion": snapshot.get("schemaVersion"),
        "tableCount": len(snapshot.get("tableCounts") or {}),
        "totalRows": int(snapshot.get("totalRows") or 0),
        "sensitiveTablesPresent": restore_report["sensitiveTablesPresent"],
        "readbackVerified": True,
        "restoreVerified": True,
        "measuredRtoMs": restore_report["restoreElapsedMs"],
        "rpoTargetHours": int(rpo_target_hours),
        "networkCallsDuringRestore": 0,
    }


def restore_latest_from_archive(
    *,
    publisher: GitHubBackupPublisher,
    target_db_path: Optional[str | Path] = None,
    encryption_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch latest pointer + encrypted blob from private archive, verify SHA-256, and restore."""
    # Disaster recovery reads must remain usable even if repo hits the write-headroom cap.
    publisher.verify_private_repo(check_size=False)
    latest_bytes, _ = publisher.get_file_bytes("backups/d1/latest.json")
    try:
        latest = json.loads(latest_bytes.decode("utf-8"))
    except Exception as exc:
        raise BackupSecurityError("Invalid backups/d1/latest.json pointer") from exc
    if not isinstance(latest, dict) or latest.get("format") != MANIFEST_FORMAT:
        raise BackupSecurityError("Invalid latest.json pointer format")

    backup_path = _safe_rel_backup_path(str(latest.get("backupPath") or ""))
    expected_sha = str(latest.get("ciphertextSha256") or "")
    if not _HEX64_RE.match(expected_sha):
        raise BackupSecurityError("Invalid ciphertextSha256 in latest.json")

    enc_bytes, _ = publisher.get_file_bytes(backup_path)
    actual_sha = _sha256_bytes(enc_bytes)
    if actual_sha.lower() != expected_sha.lower():
        raise BackupSecurityError(
            f"Latest backup SHA-256 mismatch: expected={expected_sha} actual={actual_sha}"
        )

    with tempfile.TemporaryDirectory(prefix="psx-bkup-latest-") as tmp:
        enc_file = Path(tmp) / "latest.enc"
        enc_file.write_bytes(enc_bytes)
        os.chmod(enc_file, 0o600)
        report = decrypt_and_verify_restore(
            enc_file,
            expected_ciphertext_sha256=expected_sha,
            target_db_path=target_db_path,
            encryption_key=encryption_key,
        )
    return {
        **report,
        "backupPath": backup_path,
        "rpoTargetHours": int(latest.get("rpoTargetHours") or DEFAULT_RPO_TARGET_HOURS),
    }


def _public_restore_summary(report: Dict[str, Any]) -> Dict[str, Any]:
    """
    Strip plaintext table digests and per-table counts before printing to stdout /
    public GitHub Actions logs. Only aggregate metadata and ciphertext hashes appear.
    """
    allowed_keys = (
        "status",
        "databaseName",
        "exportedAtUtc",
        "exportId",
        "backupPath",
        "keyId",
        "algorithm",
        "ciphertextSha256",
        "ciphertextBytes",
        "schemaVersion",
        "tableCount",
        "totalRows",
        "sensitiveTablesPresent",
        "restoreElapsedMs",
        "rpoSeconds",
        "rpoTargetHours",
        "networkCallsAttempted",
    )
    return {k: report[k] for k in allowed_keys if k in report}


def _write_report(report: Dict[str, Any], report_out: Optional[str], *, redact_stdout: bool = False) -> None:
    if report_out:
        out_path = Path(report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    stdout_obj = _public_restore_summary(report) if redact_stdout else report
    print(json.dumps(stdout_obj, indent=2, sort_keys=True))


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PSX Research Lab encrypted D1 export & restore CLI (M3-07).")
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export-sqlite", help="Export local SQLite DB to encrypted .enc + sidecar manifest.")
    p_exp.add_argument("--db-path", required=True)
    p_exp.add_argument("--out-enc", required=True)
    p_exp.add_argument("--out-manifest", required=True)
    p_exp.add_argument("--database-name", default=DEFAULT_DB_NAME)
    p_exp.add_argument("--export-id")
    p_exp.add_argument("--report-out")

    p_ver = sub.add_parser("verify-restore", help="Decrypt .enc and verify isolated SQLite restore.")
    p_ver.add_argument("--in-enc", required=True)
    p_ver.add_argument("--expected-sha256")
    p_ver.add_argument("--target-db")
    p_ver.add_argument("--report-out")

    p_run = sub.add_parser("run-backup", help="Export live D1, encrypt, commit to private archive, readback & restore.")
    p_run.add_argument("--database-name", default=DEFAULT_DB_NAME)
    p_run.add_argument("--archive-repo", default=DEFAULT_ARCHIVE_REPO)
    p_run.add_argument("--max-repo-size-kb", type=int, default=DEFAULT_MAX_REPO_SIZE_KB)
    p_run.add_argument("--report-out")

    p_lat = sub.add_parser("restore-latest", help="Download latest encrypted backup, verify, and restore isolated DB.")
    p_lat.add_argument("--archive-repo", default=DEFAULT_ARCHIVE_REPO)
    p_lat.add_argument("--target-db")
    p_lat.add_argument("--report-out")

    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "export-sqlite":
            snapshot = export_sqlite_snapshot(args.db_path, database_name=args.database_name)
            exp_id = args.export_id or make_export_id(_parse_utc_iso(snapshot["exportedAtUtc"]))
            enc_rel, _ = make_backup_paths(exp_id, snapshot["exportedAtUtc"])
            crypto_meta = encrypt_snapshot_file(snapshot, args.out_enc, export_id=exp_id)
            manifest = build_sidecar_manifest(
                export_id=exp_id,
                database_name=args.database_name,
                exported_at_utc=snapshot["exportedAtUtc"],
                backup_path=enc_rel,
                crypto_meta=crypto_meta,
                snapshot=snapshot,
            )
            out_man = Path(args.out_manifest)
            out_man.parent.mkdir(parents=True, exist_ok=True)
            out_man.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            _write_report(
                {
                    "status": "OK",
                    "exportId": exp_id,
                    "keyId": crypto_meta["keyId"],
                    "ciphertextSha256": crypto_meta["ciphertextSha256"],
                    "ciphertextBytes": crypto_meta["ciphertextBytes"],
                    "tableCount": manifest["tableCount"],
                    "totalRows": manifest["totalRows"],
                    "schemaVersion": manifest["schemaVersion"],
                },
                args.report_out,
            )
            return 0

        if args.command == "verify-restore":
            report = decrypt_and_verify_restore(
                args.in_enc,
                expected_ciphertext_sha256=args.expected_sha256,
                target_db_path=args.target_db,
            )
            _write_report(report, args.report_out, redact_stdout=True)
            return 0

        if args.command == "run-backup":
            # Fail closed on missing encryption key BEFORE making any cloud API call.
            enc_key = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()
            if not enc_key:
                raise BackupSecurityError(
                    "BACKUP_ENCRYPTION_KEY secret is missing or empty; refusing unencrypted export"
                )
            account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
            api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
            data_token = os.environ.get("DATA_REPO_TOKEN", "").strip()
            if not account_id or not api_token or not data_token:
                raise BackupSecurityError("Missing required Cloudflare or DATA_REPO_TOKEN credentials")

            publisher = GitHubBackupPublisher(
                args.archive_repo, data_token, max_repo_size_kb=args.max_repo_size_kb
            )
            exporter = CloudflareD1Exporter(account_id, api_token)
            snapshot = exporter.export_canonical_snapshot(database_name=args.database_name)
            report = run_backup_pipeline(
                snapshot=snapshot,
                publisher=publisher,
                encryption_key=enc_key,
            )
            _write_report(report, args.report_out)
            return 0

        if args.command == "restore-latest":
            enc_key = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()
            if not enc_key:
                raise BackupSecurityError("BACKUP_ENCRYPTION_KEY secret is missing or empty")
            data_token = os.environ.get("DATA_REPO_TOKEN", "").strip()
            if not data_token:
                raise BackupSecurityError("Missing DATA_REPO_TOKEN credential")
            publisher = GitHubBackupPublisher(args.archive_repo, data_token)
            report = restore_latest_from_archive(
                publisher=publisher,
                target_db_path=args.target_db,
                encryption_key=enc_key,
            )
            _write_report(report, args.report_out, redact_stdout=True)
            return 0

        raise BackupError(f"Unsupported command: {args.command}")
    except BackupError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

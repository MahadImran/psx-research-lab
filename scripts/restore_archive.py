#!/usr/bin/env python3
"""
PSX Research Lab — Offline Archive Restore & Replay Engine (M2-10).

Reconstructs the canonical local SQLite store (matching apps/api/src/db/schema.sql)
from a verified local copy of the private market archive (MahadImran/psx-research-data)
with ZERO network / PSX upstream calls.

Guarantees:
- Enforces path traversal protection for every manifest and shard path.
- Verifies gzip integrity, exact `.raw.gz` embedded SHA-256 digests, and manifest
  `fileHashes` / `fileMetadata` checksums (fails closed on any mismatch).
- Preserves exact row lineage (`raw_ingestions`, `data_publications`, `archive_path`,
  `payload_sha256`, `row_hash`, `ingestion_id`).
- Handles idempotent replays and revisions without `INSERT OR REPLACE`
  (identical rows are skipped; changed observations append `revision + 1` and
  atomically deactivate prior revisions while preserving them immutably).
- Preserves nullable `high`/`low` daily bars and monotonic `sequence_id` intraday ticks.
- Runs strictly offline: never imports HTTP clients or contacts PSX / Cloudflare.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

# Ensure repository collector package is importable when executed from repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent
_COLLECTOR_SRC = _REPO_ROOT / "services" / "collector" / "src"
if _COLLECTOR_SRC.is_dir() and str(_COLLECTOR_SRC) not in sys.path:
    sys.path.insert(0, str(_COLLECTOR_SRC))

from collector.calendar import MarketCalendar  # noqa: E402
from collector.quarantine import (  # noqa: E402
    QuarantineAuditor,
    _first_present,
    _parse_index_float,
    _parse_index_int,
)
from collector.storage import StorageManager  # noqa: E402
from collector.vendor.psx_dps.parsing import table_records  # noqa: E402

DEFAULT_SCHEMA_PATH = _REPO_ROOT / "apps" / "api" / "src" / "db" / "schema.sql"
_RAW_GZ_SHA_RE = re.compile(r"_([0-9a-fA-F]{64})\.raw\.gz$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class RestoreError(Exception):
    """Base error for archive restore/replay failures."""


class RestoreIntegrityError(RestoreError):
    """Raised when manifest validation, path safety, gzip, or SHA-256 verification fails."""


class NetworkBlockedError(RestoreError):
    """Raised if any code attempts an outbound network connection during offline restore."""


@contextmanager
def _block_network() -> Iterator[None]:
    """Fail-closed guard guaranteeing zero outbound network/PSX sockets during restore."""
    orig_create_connection = socket.create_connection
    orig_connect = socket.socket.connect

    def _deny(*_args: Any, **_kwargs: Any) -> Any:
        raise NetworkBlockedError("Outbound network access is strictly forbidden during archive restore.")

    socket.create_connection = _deny  # type: ignore[assignment]
    socket.socket.connect = _deny  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.create_connection = orig_create_connection  # type: ignore[assignment]
        socket.socket.connect = orig_connect  # type: ignore[assignment]


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical_json_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return _sha256_hex(encoded)


def _safe_resolve_under(base_dir: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise RestoreIntegrityError(f"Invalid empty archive path: {rel_path!r}")
    if rel_path.startswith("/") or rel_path.startswith("\\") or "\x00" in rel_path:
        raise RestoreIntegrityError(f"Disallowed absolute or null archive path: {rel_path!r}")
    parts = Path(rel_path).parts
    if ".." in parts:
        raise RestoreIntegrityError(f"Path traversal detected in archive path: {rel_path!r}")
    base_resolved = base_dir.resolve()
    target = (base_resolved / rel_path).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise RestoreIntegrityError(f"Archive path escapes root directory: {rel_path!r}") from exc
    return target


def _infer_endpoint_from_filename(rel_path: str) -> Tuple[str, str]:
    """
    Extract (source, endpoint) from archive filenames such as:
    - raw/2026/11/02/psx-dps_eod_OGDC_<sha64>.raw.gz -> ('psx-dps', 'eod_OGDC')
    - raw/2026/11/02/psx-dps_indices_live_<sha64>.raw.gz -> ('psx-dps', 'indices_live')
    - raw/2026/11/02/dps_snapshot_20261102T040028Z_deadbeef.json.gz -> ('dps', 'snapshot')
    """
    name = Path(rel_path).name
    if name.endswith(".raw.gz"):
        stem = name[: -len(".raw.gz")]
        if "_" in stem:
            stem_no_sha, maybe_sha = stem.rsplit("_", 1)
            if _HEX64_RE.match(maybe_sha):
                stem = stem_no_sha
    elif name.endswith(".json.gz"):
        stem = name[: -len(".json.gz")]
        # Strip optional _<hash8>
        if "_" in stem:
            prefix, maybe_tail = stem.rsplit("_", 1)
            if re.match(r"^[0-9a-fA-F]{8}$", maybe_tail):
                stem = prefix
        # Strip optional _<YYYYMMDDTHHMMSSZ> or _<HHMMSSZ> or _gha-<digits>
        if "_" in stem:
            prefix, maybe_ts = stem.rsplit("_", 1)
            if re.match(r"^(\d{8}T\d{6}Z|\d{6}Z|gha-\d+)$", maybe_ts):
                stem = prefix
    else:
        stem = name

    if "_" in stem:
        source, endpoint = stem.split("_", 1)
        return source, endpoint
    return "psx-dps", stem


def _parse_raw_or_json(raw_bytes: bytes, endpoint: str) -> Any:
    """Decode decompressed bytes as JSON; for HTML-fragment endpoints fall back to table_records()."""
    text = raw_bytes.decode("utf-8")
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(text)
    if stripped.startswith("<") or "indices" in endpoint or "snapshot" in endpoint or "historical" in endpoint:
        return table_records(text)
    return json.loads(text)


def _pick(row: Dict[str, Any], *keys: str) -> Any:
    found, val = _first_present(row, keys)
    return val if found else None


def _to_float(val: Any, *, allow_percent: bool = False) -> Any:
    ok, parsed = _parse_index_float(val, allow_percent=allow_percent)
    return parsed if ok else val


def _to_int(val: Any) -> Any:
    ok, parsed = _parse_index_int(val)
    return parsed if ok else val


def _normalize_index_rows(raw_data: Any, default_source: str) -> List[Dict[str, Any]]:
    if isinstance(raw_data, dict):
        rows = raw_data.get("rows") if isinstance(raw_data.get("rows"), list) else raw_data.get("data", [])
    elif isinstance(raw_data, list):
        rows = raw_data
    else:
        raise RestoreIntegrityError(f"Unsupported index payload shape: {type(raw_data).__name__}")

    normalized: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        code = _pick(row, "code", "INDEX", "index", "symbol", "SYMBOL")
        if not code:
            continue
        current = _to_float(_pick(row, "current", "CURRENT", "close", "CLOSE"))
        change = _to_float(_pick(row, "change", "CHANGE"))
        change_pct = _to_float(
            _pick(row, "changePercent", "change_percent", "CHANGE (%)", "% CHANGE", "PERCENTCHANGE"),
            allow_percent=True,
        )
        volume = _to_int(_pick(row, "volume", "VOLUME"))
        candidate = {
            "source": default_source,
            "code": str(code).strip().upper(),
            "current": current,
            "change": 0.0 if change is None else change,
            "changePercent": 0.0 if change_pct is None else change_pct,
            "volume": 0 if volume is None else volume,
        }
        normalized.append(candidate)
    return QuarantineAuditor.deduplicate_and_quarantine(normalized, record_type="index")


def _normalize_snapshot_rows(raw_data: Any, default_source: str) -> List[Dict[str, Any]]:
    if isinstance(raw_data, dict):
        rows = raw_data.get("rows") if isinstance(raw_data.get("rows"), list) else raw_data.get("data", [])
    elif isinstance(raw_data, list):
        rows = raw_data
    else:
        raise RestoreIntegrityError(f"Unsupported snapshot payload shape: {type(raw_data).__name__}")

    normalized: List[Dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = _pick(row, "symbol", "SYMBOL")
        if not sym:
            continue
        current = _to_float(_pick(row, "current", "CURRENT", "close", "CLOSE"))
        change = _to_float(_pick(row, "change", "CHANGE"))
        change_pct = _to_float(
            _pick(row, "changePercent", "change_percent", "CHANGE (%)", "% CHANGE", "PERCENTCHANGE"),
            allow_percent=True,
        )
        volume = _to_int(_pick(row, "volume", "VOLUME"))
        high = _to_float(_pick(row, "high", "HIGH"))
        low = _to_float(_pick(row, "low", "LOW"))
        open_val = _to_float(_pick(row, "open", "OPEN"))
        entry: Dict[str, Any] = {
            "source": default_source,
            "symbol": str(sym).strip().upper(),
            "current": current,
            "change": 0.0 if change is None else change,
            "changePercent": 0.0 if change_pct is None else change_pct,
            "volume": 0 if volume is None else volume,
            "high": high,
            "low": low,
        }
        if open_val is not None:
            entry["open"] = open_val
        normalized.append(entry)
    return QuarantineAuditor.deduplicate_and_quarantine(normalized, record_type="snapshot")


def _extract_eod_list(raw_data: Any) -> List[Any]:
    if isinstance(raw_data, list):
        return raw_data
    if isinstance(raw_data, dict):
        if isinstance(raw_data.get("data"), list):
            return raw_data["data"]
        if isinstance(raw_data.get("bars"), list):
            return raw_data["bars"]
        if isinstance(raw_data.get("rows"), list):
            return raw_data["rows"]
    raise RestoreIntegrityError(f"Unsupported EOD payload shape: {type(raw_data).__name__}")


def _extract_ticks_list(raw_data: Any) -> List[Any]:
    if isinstance(raw_data, list):
        return raw_data
    if isinstance(raw_data, dict):
        if isinstance(raw_data.get("data"), list):
            return raw_data["data"]
        if isinstance(raw_data.get("ticks"), list):
            return raw_data["ticks"]
    raise RestoreIntegrityError(f"Unsupported intraday ticks payload shape: {type(raw_data).__name__}")


def _validate_manifest(manifest_path: Path, data: Any) -> Dict[str, Any]:
    if not isinstance(data, dict):
        raise RestoreIntegrityError(f"Manifest {manifest_path.name} must be a JSON object")
    trading_date = data.get("tradingDate")
    if not isinstance(trading_date, str) or not _DATE_RE.match(trading_date):
        raise RestoreIntegrityError(f"Manifest {manifest_path.name} has invalid tradingDate: {trading_date!r}")
    if trading_date != manifest_path.stem:
        raise RestoreIntegrityError(
            f"Manifest {manifest_path.name} tradingDate {trading_date!r} does not match filename stem {manifest_path.stem!r}"
        )
    files = data.get("verifiedArchiveFiles")
    if not isinstance(files, list) or not all(isinstance(f, str) and f.strip() for f in files):
        raise RestoreIntegrityError(f"Manifest {manifest_path.name} has invalid verifiedArchiveFiles")
    file_hashes = data.get("fileHashes", {})
    if file_hashes is not None and not isinstance(file_hashes, dict):
        raise RestoreIntegrityError(f"Manifest {manifest_path.name} has invalid fileHashes")
    file_metadata = data.get("fileMetadata", {})
    if file_metadata is not None and not isinstance(file_metadata, dict):
        raise RestoreIntegrityError(f"Manifest {manifest_path.name} has invalid fileMetadata")
    return data


def _verify_and_read_shard(
    archive_dir: Path,
    rel_path: str,
    file_hashes: Dict[str, Any],
    file_metadata: Dict[str, Any],
) -> Tuple[bytes, bytes, str, str]:
    """
    Returns (compressed_bytes, uncompressed_bytes, uncompressed_sha256, compressed_sha256).
    Fails closed on missing file, path traversal, corrupt gzip, missing required hash,
    or any digest mismatch.
    """
    full_path = _safe_resolve_under(archive_dir, rel_path)
    if not full_path.is_file():
        raise RestoreIntegrityError(f"Missing archived shard referenced by manifest: {rel_path}")

    comp_bytes = full_path.read_bytes()
    comp_sha = _sha256_hex(comp_bytes)
    try:
        if not comp_bytes:
            raise EOFError("empty gzip file")
        uncomp_bytes = gzip.decompress(comp_bytes)
    except Exception as exc:
        raise RestoreIntegrityError(f"Corrupt gzip shard {rel_path}: {exc}") from exc

    uncomp_sha = _sha256_hex(uncomp_bytes)
    verified_any_digest = False

    # Exact `.raw.gz` content-addressed filename verification
    match = _RAW_GZ_SHA_RE.search(rel_path)
    if match:
        expected_from_name = match.group(1).lower()
        if uncomp_sha.lower() != expected_from_name:
            raise RestoreIntegrityError(
                f"Exact raw SHA-256 mismatch for {rel_path}: "
                f"filename={expected_from_name}, actual={uncomp_sha}"
            )
        verified_any_digest = True

    # Manifest fileHashes verification (reject malformed/empty entries explicitly)
    if rel_path in file_hashes:
        expected_hash = file_hashes[rel_path]
        if not isinstance(expected_hash, str) or not _HEX64_RE.match(expected_hash.strip()):
            raise RestoreIntegrityError(f"Invalid manifest fileHashes entry for {rel_path}: {expected_hash!r}")
        if uncomp_sha.lower() != expected_hash.strip().lower():
            raise RestoreIntegrityError(
                f"Manifest fileHashes mismatch for {rel_path}: "
                f"expected={expected_hash}, actual={uncomp_sha}"
            )
        verified_any_digest = True

    # Manifest fileMetadata verification (rawSha256 / compressedSha256)
    if rel_path in file_metadata:
        meta = file_metadata[rel_path]
        if not isinstance(meta, dict):
            raise RestoreIntegrityError(f"Invalid manifest fileMetadata entry for {rel_path}: expected object")
        for key in ("rawSha256", "raw_sha256"):
            if key in meta and meta[key] is not None:
                expected_raw = meta[key]
                if not isinstance(expected_raw, str) or not _HEX64_RE.match(expected_raw.strip()):
                    raise RestoreIntegrityError(f"Invalid manifest {key} for {rel_path}: {expected_raw!r}")
                if uncomp_sha.lower() != expected_raw.strip().lower():
                    raise RestoreIntegrityError(
                        f"Manifest rawSha256 mismatch for {rel_path}: "
                        f"expected={expected_raw}, actual={uncomp_sha}"
                    )
                verified_any_digest = True
        for key in ("compressedSha256", "compressed_sha256"):
            if key in meta and meta[key] is not None:
                expected_comp = meta[key]
                if not isinstance(expected_comp, str) or not _HEX64_RE.match(expected_comp.strip()):
                    raise RestoreIntegrityError(f"Invalid manifest {key} for {rel_path}: {expected_comp!r}")
                if comp_sha.lower() != expected_comp.strip().lower():
                    raise RestoreIntegrityError(
                        f"Manifest compressedSha256 mismatch for {rel_path}: "
                        f"expected={expected_comp}, actual={comp_sha}"
                    )
                verified_any_digest = True

    if not verified_any_digest:
        raise RestoreIntegrityError(
            f"Unverified archive shard {rel_path}: no content-addressed SHA-256 or manifest hash provided"
        )

    return comp_bytes, uncomp_bytes, uncomp_sha, comp_sha


def _ensure_source(conn: sqlite3.Connection, source_id: str) -> None:
    conn.execute(
        """
        INSERT INTO sources (source_id, name, base_url, status)
        VALUES (?, ?, ?, 'ACTIVE')
        ON CONFLICT(source_id) DO NOTHING
        """,
        (source_id, source_id, "offline-archive://mahadimran/psx-research-data"),
    )


def _ensure_symbol(conn: sqlite3.Connection, symbol: str, trading_date: str, is_index: int = 0) -> None:
    existing = conn.execute(
        "SELECT first_seen_date, last_seen_date FROM symbols WHERE symbol = ?",
        (symbol,),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO symbols (symbol, name, is_index, is_active, first_seen_date, last_seen_date)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (symbol, symbol, is_index, trading_date, trading_date),
        )
    else:
        first_seen = min(existing[0], trading_date) if existing[0] else trading_date
        last_seen = max(existing[1], trading_date) if existing[1] else trading_date
        conn.execute(
            """
            UPDATE symbols
            SET first_seen_date = ?, last_seen_date = ?, is_active = 1
            WHERE symbol = ?
            """,
            (first_seen, last_seen, symbol),
        )


def _upsert_daily_bar_with_revision(
    conn: sqlite3.Connection,
    *,
    bar: Dict[str, Any],
    payload_sha256: str,
    ingestion_id: str,
    fetched_at_utc: str,
) -> Tuple[str, int]:
    """
    Insert a daily bar without INSERT OR REPLACE.
    Returns (outcome, revision) where outcome is 'inserted' | 'revised' | 'duplicate'.
    """
    source = bar["source"]
    symbol = bar["symbol"]
    trading_date = bar["tradingDate"]
    _ensure_symbol(conn, symbol, trading_date, is_index=0)

    existing_rows = conn.execute(
        """
        SELECT revision, open, high, low, close, volume, is_quarantined, quarantine_reason, data_grade, is_active
        FROM daily_bars
        WHERE source = ? AND symbol = ? AND trading_date = ?
        ORDER BY revision DESC
        """,
        (source, symbol, trading_date),
    ).fetchall()

    is_q = 1 if bar.get("isQuarantined") else 0
    q_reason = bar.get("quarantineReason")
    grade = bar.get("dataGrade") or ("QUARANTINE" if is_q else "GRADE_B")

    def _matches(row: Tuple[Any, ...]) -> bool:
        return (
            row[1] == bar["open"]
            and row[2] == bar["high"]
            and row[3] == bar["low"]
            and row[4] == bar["close"]
            and row[5] == bar["volume"]
            and row[6] == is_q
            and row[7] == q_reason
            and row[8] == grade
        )

    for row in existing_rows:
        if _matches(row):
            return "duplicate", int(row[0])

    if not existing_rows:
        rev = 0
        outcome = "inserted"
    else:
        rev = int(existing_rows[0][0]) + 1
        outcome = "revised"
        conn.execute(
            """
            UPDATE daily_bars
            SET is_active = 0
            WHERE source = ? AND symbol = ? AND trading_date = ? AND is_active = 1
            """,
            (source, symbol, trading_date),
        )

    row_hash = StorageManager.hash_payload(
        {
            "source": source,
            "symbol": symbol,
            "tradingDate": trading_date,
            "open": bar["open"],
            "high": bar["high"],
            "low": bar["low"],
            "close": bar["close"],
            "volume": bar["volume"],
            "revision": rev,
        }
    )
    conn.execute(
        """
        INSERT INTO daily_bars (
            source, symbol, trading_date, revision,
            open, high, low, close, volume,
            is_quarantined, quarantine_reason, data_grade,
            row_hash, payload_sha256, ingestion_id, fetched_at_utc, is_active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (
            source,
            symbol,
            trading_date,
            rev,
            bar["open"],
            bar["high"],
            bar["low"],
            bar["close"],
            bar["volume"],
            is_q,
            q_reason,
            grade,
            row_hash,
            payload_sha256,
            ingestion_id,
            fetched_at_utc,
        ),
    )
    return outcome, rev


def _upsert_index_with_revision(
    conn: sqlite3.Connection,
    *,
    idx_row: Dict[str, Any],
    trading_date: str,
    payload_sha256: str,
    ingestion_id: str,
    fetched_at_utc: str,
) -> Tuple[str, int]:
    """Insert an index row without INSERT OR REPLACE."""
    code = idx_row["code"]
    _ensure_symbol(conn, code, trading_date, is_index=1)

    existing_rows = conn.execute(
        """
        SELECT revision, current_value, change_value, change_percent, volume, is_active
        FROM index_history
        WHERE code = ? AND trading_date = ?
        ORDER BY revision DESC
        """,
        (code, trading_date),
    ).fetchall()

    cur_v = float(idx_row["current"])
    chg_v = float(idx_row["change"])
    chg_p = float(idx_row["changePercent"])
    vol_v = int(idx_row["volume"])

    for row in existing_rows:
        if row[1] == cur_v and row[2] == chg_v and row[3] == chg_p and row[4] == vol_v:
            return "duplicate", int(row[0])

    if not existing_rows:
        rev = 0
        outcome = "inserted"
    else:
        rev = int(existing_rows[0][0]) + 1
        outcome = "revised"
        conn.execute(
            """
            UPDATE index_history
            SET is_active = 0
            WHERE code = ? AND trading_date = ? AND is_active = 1
            """,
            (code, trading_date),
        )

    conn.execute(
        """
        INSERT INTO index_history (
            code, trading_date, revision,
            current_value, change_value, change_percent, volume,
            payload_sha256, ingestion_id, fetched_at_utc, is_active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (code, trading_date, rev, cur_v, chg_v, chg_p, vol_v, payload_sha256, ingestion_id, fetched_at_utc),
    )
    return outcome, rev


def _insert_snapshot_idempotent(
    conn: sqlite3.Connection,
    *,
    source: str,
    trading_date: str,
    raw_sha256: str,
    observations: List[Dict[str, Any]],
    ingestion_id: str,
    fetched_at_utc: str,
) -> Tuple[int, int]:
    """Insert snapshot header + observations idempotently. Returns (inserted_obs, duplicates_skipped)."""
    batch_id = f"snap_{trading_date}_{raw_sha256[:16]}"
    existing = conn.execute("SELECT 1 FROM snapshots WHERE batch_id = ?", (batch_id,)).fetchone()
    valid_obs = [o for o in observations if not o.get("is_quarantined")]
    if existing is not None:
        return 0, len(valid_obs)

    conn.execute(
        """
        INSERT INTO snapshots (
            batch_id, source, trading_date, raw_sha256,
            symbols_count, ingestion_id, fetched_at_utc, is_active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """,
        (batch_id, source, trading_date, raw_sha256, len(valid_obs), ingestion_id, fetched_at_utc),
    )
    inserted = 0
    for obs in valid_obs:
        _ensure_symbol(conn, obs["symbol"], trading_date, is_index=0)
        conn.execute(
            """
            INSERT INTO snapshot_observations (
                batch_id, symbol, current_price, change_value, change_percent,
                volume, high, low
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                batch_id,
                obs["symbol"],
                float(obs["current"]),
                float(obs.get("change") or 0.0),
                float(obs.get("changePercent") or 0.0),
                int(obs.get("volume") or 0),
                obs.get("high"),
                obs.get("low"),
            ),
        )
        inserted += 1
    return inserted, 0


def _insert_ticks_idempotent(
    conn: sqlite3.Connection,
    *,
    ticks: List[Dict[str, Any]],
) -> Tuple[int, int]:
    """Insert normalized intraday ticks preserving sequence_id. Returns (inserted, duplicates_skipped)."""
    inserted = 0
    skipped = 0
    for tick in ticks:
        if tick.get("is_quarantined"):
            continue
        ts_utc = tick.get("timestampUtc")
        mkt_time = tick.get("marketTimeKarachi")
        t_date = tick.get("tradingDatePkt")
        price = tick.get("price")
        vol = tick.get("volume")
        if ts_utc is None or mkt_time is None or t_date is None or price is None or vol is None:
            continue
        _ensure_symbol(conn, tick["symbol"], t_date, is_index=0)
        cur = conn.execute(
            """
            INSERT INTO intraday_ticks (
                symbol, trading_date, sequence_id, market_time_karachi,
                timestamp_utc, price, volume
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, trading_date, sequence_id) DO NOTHING
            """,
            (tick["symbol"], t_date, int(tick["sequenceId"]), mkt_time, ts_utc, float(price), int(vol)),
        )
        if cur.rowcount == 1:
            inserted += 1
        else:
            skipped += 1
    return inserted, skipped


def _compute_integrity_digest(conn: sqlite3.Connection) -> str:
    """Deterministic SHA-256 over canonical active rows and counts."""
    parts: Dict[str, Any] = {
        "raw_ingestions": conn.execute(
            "SELECT ingestion_id, sha256, content_sha256, trading_date, status FROM raw_ingestions ORDER BY ingestion_id"
        ).fetchall(),
        "daily_bars": conn.execute(
            "SELECT source, symbol, trading_date, revision, row_hash, is_active FROM daily_bars "
            "ORDER BY source, symbol, trading_date, revision"
        ).fetchall(),
        "snapshots": conn.execute(
            "SELECT batch_id, raw_sha256, symbols_count, is_active FROM snapshots ORDER BY batch_id"
        ).fetchall(),
        "index_history": conn.execute(
            "SELECT code, trading_date, revision, current_value, volume, is_active FROM index_history "
            "ORDER BY code, trading_date, revision"
        ).fetchall(),
        "intraday_ticks_count": conn.execute("SELECT COUNT(*) FROM intraday_ticks").fetchone()[0],
    }
    return _canonical_json_sha256(parts)


def restore_archive(
    archive_dir: str | Path,
    db_path: str | Path,
    *,
    schema_path: str | Path = DEFAULT_SCHEMA_PATH,
    dates: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """
    Restore verified archive manifests & shards into a local canonical SQLite store.
    Executes under a fail-closed socket guard to guarantee zero outbound network calls.
    """
    t0 = time.monotonic()
    archive_root = Path(archive_dir)
    if not archive_root.is_dir():
        raise RestoreError(f"Archive directory does not exist: {archive_root}")

    manifests_dir = archive_root / "manifests"
    if not manifests_dir.is_dir():
        raise RestoreError(f"Archive manifests directory not found: {manifests_dir}")

    schema_file = Path(schema_path)
    if not schema_file.is_file():
        raise RestoreError(f"Schema SQL file not found: {schema_file}")

    date_filter = set(dates) if dates else None
    manifest_paths = sorted(
        p for p in manifests_dir.iterdir()
        if p.is_file() and _DATE_RE.match(p.stem) and p.suffix == ".json"
        and (date_filter is None or p.stem in date_filter)
    )
    if not manifest_paths:
        raise RestoreError(f"No matching daily manifests found under {manifests_dir}")

    db_file = Path(db_path)
    db_file.parent.mkdir(parents=True, exist_ok=True)

    stats = {
        "manifestsProcessed": 0,
        "manifestsSkipped": 0,
        "filesVerified": 0,
        "bytesCompressed": 0,
        "bytesUncompressed": 0,
        "revisionsCreated": 0,
        "duplicatesSkipped": 0,
        "quarantinedRows": 0,
    }

    with _block_network():
        conn = sqlite3.connect(str(db_file))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(schema_file.read_text(encoding="utf-8"))
            conn.commit()

            for manifest_path in manifest_paths:
                manifest_bytes = manifest_path.read_bytes()
                manifest_sha = _sha256_hex(manifest_bytes)
                try:
                    raw_manifest = json.loads(manifest_bytes.decode("utf-8"))
                except Exception as exc:
                    raise RestoreIntegrityError(f"Corrupt manifest JSON {manifest_path.name}: {exc}") from exc

                manifest = _validate_manifest(manifest_path, raw_manifest)
                trading_date = manifest["tradingDate"]
                default_source = str(manifest.get("source") or "psx-dps")
                fetched_at_utc = str(
                    manifest.get("generatedAtUtc")
                    or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                file_hashes = manifest.get("fileHashes") or {}
                file_metadata = manifest.get("fileMetadata") or {}
                verified_files: List[str] = list(manifest["verifiedArchiveFiles"])

                ingestion_id = f"restore-{trading_date}-{manifest_sha[:16]}"
                existing_ing = conn.execute(
                    "SELECT sha256 FROM raw_ingestions WHERE ingestion_id = ?",
                    (ingestion_id,),
                ).fetchone()
                if existing_ing is not None:
                    if existing_ing[0] != manifest_sha:
                        raise RestoreIntegrityError(
                            f"Ingestion ID collision for {ingestion_id}: existing sha256 != {manifest_sha}"
                        )
                    stats["manifestsSkipped"] += 1
                    continue

                # Verify ALL referenced shards BEFORE starting the DB transaction
                verified_shards: List[Tuple[str, bytes, bytes, str, str]] = []
                for rel_path in verified_files:
                    comp_bytes, uncomp_bytes, uncomp_sha, comp_sha = _verify_and_read_shard(
                        archive_root, rel_path, file_hashes, file_metadata
                    )
                    verified_shards.append((rel_path, comp_bytes, uncomp_bytes, uncomp_sha, comp_sha))
                    stats["filesVerified"] += 1
                    stats["bytesCompressed"] += len(comp_bytes)
                    stats["bytesUncompressed"] += len(uncomp_bytes)

                content_sha = _canonical_json_sha256(
                    [{"path": s[0], "sha256": s[3]} for s in verified_shards]
                )
                manifest_json_str = json.dumps(manifest, sort_keys=True)
                published_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

                records_written = 0
                try:
                    conn.execute("BEGIN")
                    _ensure_source(conn, default_source)
                    conn.execute(
                        """
                        INSERT INTO raw_ingestions (
                            ingestion_id, source, trading_date, sha256, content_sha256,
                            archive_path, status, records_count, manifest_json,
                            fetched_at_utc, accepted_at_utc
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'ACCEPTED', 0, ?, ?, ?)
                        """,
                        (
                            ingestion_id,
                            default_source,
                            trading_date,
                            manifest_sha,
                            content_sha,
                            f"manifests/{manifest_path.name}",
                            manifest_json_str,
                            fetched_at_utc,
                            published_at,
                        ),
                    )

                    for rel_path, _comp, uncomp_bytes, uncomp_sha, _comp_sha in verified_shards:
                        shard_source, endpoint = _infer_endpoint_from_filename(rel_path)
                        _ensure_source(conn, shard_source)
                        ep_lower = endpoint.lower()
                        parsed = _parse_raw_or_json(uncomp_bytes, ep_lower)

                        if ep_lower.startswith("eod_"):
                            sym = endpoint.split("_", 1)[1].strip().upper()
                            raw_bars = _extract_eod_list(parsed)
                            bars = StorageManager.normalize_eod_bars(
                                sym, raw_bars, source=shard_source, fetched_at_utc=fetched_at_utc
                            )
                            for bar in bars:
                                if not bar.get("tradingDate") or bar.get("isQuarantined"):
                                    stats["quarantinedRows"] += 1
                                    continue
                                outcome, _rev = _upsert_daily_bar_with_revision(
                                    conn,
                                    bar=bar,
                                    payload_sha256=uncomp_sha,
                                    ingestion_id=ingestion_id,
                                    fetched_at_utc=fetched_at_utc,
                                )
                                if outcome == "duplicate":
                                    stats["duplicatesSkipped"] += 1
                                else:
                                    records_written += 1
                                    if outcome == "revised":
                                        stats["revisionsCreated"] += 1

                        elif ep_lower.startswith("intraday_"):
                            sym = endpoint.split("_", 1)[1].strip().upper()
                            raw_ticks = _extract_ticks_list(parsed)
                            ticks = StorageManager.normalize_intraday_ticks(
                                sym, raw_ticks, trading_date_pkt=trading_date
                            )
                            audited = QuarantineAuditor.deduplicate_and_quarantine(
                                ticks, record_type="intraday_tick"
                            )
                            stats["quarantinedRows"] += sum(1 for t in audited if t.get("is_quarantined"))
                            ins, dup = _insert_ticks_idempotent(conn, ticks=audited)
                            records_written += ins
                            stats["duplicatesSkipped"] += dup

                        elif "indices" in ep_lower or ep_lower.startswith("index_"):
                            audited = _normalize_index_rows(parsed, shard_source)
                            for idx_row in audited:
                                if idx_row.get("is_quarantined"):
                                    stats["quarantinedRows"] += 1
                                    continue
                                outcome, _rev = _upsert_index_with_revision(
                                    conn,
                                    idx_row=idx_row,
                                    trading_date=trading_date,
                                    payload_sha256=uncomp_sha,
                                    ingestion_id=ingestion_id,
                                    fetched_at_utc=fetched_at_utc,
                                )
                                if outcome == "duplicate":
                                    stats["duplicatesSkipped"] += 1
                                else:
                                    records_written += 1
                                    if outcome == "revised":
                                        stats["revisionsCreated"] += 1

                        elif "snapshot" in ep_lower:
                            audited = _normalize_snapshot_rows(parsed, shard_source)
                            stats["quarantinedRows"] += sum(1 for r in audited if r.get("is_quarantined"))
                            ins, dup = _insert_snapshot_idempotent(
                                conn,
                                source=shard_source,
                                trading_date=trading_date,
                                raw_sha256=uncomp_sha,
                                observations=audited,
                                ingestion_id=ingestion_id,
                                fetched_at_utc=fetched_at_utc,
                            )
                            records_written += ins
                            stats["duplicatesSkipped"] += dup

                        elif "historical" in ep_lower:
                            raw_rows = _extract_eod_list(parsed)
                            for raw_row in raw_rows:
                                if not isinstance(raw_row, dict):
                                    continue
                                sym = _pick(raw_row, "symbol", "SYMBOL")
                                if not sym:
                                    continue
                                bars = StorageManager.normalize_eod_bars(
                                    str(sym).strip().upper(),
                                    [raw_row],
                                    source=shard_source,
                                    fetched_at_utc=fetched_at_utc,
                                )
                                for bar in bars:
                                    if not bar.get("tradingDate"):
                                        bar["tradingDate"] = trading_date
                                    if bar.get("isQuarantined"):
                                        stats["quarantinedRows"] += 1
                                        continue
                                    outcome, _rev = _upsert_daily_bar_with_revision(
                                        conn,
                                        bar=bar,
                                        payload_sha256=uncomp_sha,
                                        ingestion_id=ingestion_id,
                                        fetched_at_utc=fetched_at_utc,
                                    )
                                    if outcome == "duplicate":
                                        stats["duplicatesSkipped"] += 1
                                    else:
                                        records_written += 1
                                        if outcome == "revised":
                                            stats["revisionsCreated"] += 1

                    cur = conn.execute(
                        """
                        INSERT INTO data_publications (
                            ingestion_id, manifest_json, payload_sha256, content_sha256,
                            trading_date, source, records_count, fetched_at_utc, published_at_utc
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ingestion_id,
                            manifest_json_str,
                            manifest_sha,
                            content_sha,
                            trading_date,
                            default_source,
                            records_written,
                            fetched_at_utc,
                            published_at,
                        ),
                    )
                    pub_version = cur.lastrowid
                    conn.execute(
                        "UPDATE raw_ingestions SET records_count = ?, publish_version = ? WHERE ingestion_id = ?",
                        (records_written, pub_version, ingestion_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO health_logs (source, event_type, details_json, recorded_at_utc)
                        VALUES (?, 'INGEST_SUCCESS', ?, ?)
                        """,
                        (
                            default_source,
                            json.dumps(
                                {
                                    "mode": "offline_archive_restore",
                                    "ingestionId": ingestion_id,
                                    "tradingDate": trading_date,
                                    "recordsWritten": records_written,
                                    "publishVersion": pub_version,
                                }
                            ),
                            published_at,
                        ),
                    )
                    conn.commit()
                    stats["manifestsProcessed"] += 1
                except Exception:
                    conn.rollback()
                    raise

            counts = {
                "raw_ingestions": conn.execute("SELECT COUNT(*) FROM raw_ingestions").fetchone()[0],
                "data_publications": conn.execute("SELECT COUNT(*) FROM data_publications").fetchone()[0],
                "symbols": conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0],
                "daily_bars": conn.execute("SELECT COUNT(*) FROM daily_bars").fetchone()[0],
                "daily_bars_active": conn.execute(
                    "SELECT COUNT(*) FROM daily_bars WHERE is_active = 1"
                ).fetchone()[0],
                "snapshots": conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
                "snapshot_observations": conn.execute(
                    "SELECT COUNT(*) FROM snapshot_observations"
                ).fetchone()[0],
                "intraday_ticks": conn.execute("SELECT COUNT(*) FROM intraday_ticks").fetchone()[0],
                "index_history": conn.execute("SELECT COUNT(*) FROM index_history").fetchone()[0],
                "index_history_active": conn.execute(
                    "SELECT COUNT(*) FROM index_history WHERE is_active = 1"
                ).fetchone()[0],
            }
            integrity_digest = _compute_integrity_digest(conn)
        finally:
            conn.close()

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "status": "OK",
        "archiveDir": str(archive_root.resolve()),
        "dbPath": str(db_file.resolve()),
        "schemaPath": str(schema_file.resolve()),
        **stats,
        "counts": counts,
        "integrityDigest": integrity_digest,
        "elapsedMs": elapsed_ms,
        "networkCallsAttempted": 0,
    }


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Offline restore/replay of verified PSX archive into a local canonical SQLite store."
    )
    parser.add_argument("--archive-dir", required=True, help="Path to local archive root containing manifests/ and raw/")
    parser.add_argument("--db-path", required=True, help="Target local SQLite database path")
    parser.add_argument(
        "--schema-path",
        default=str(DEFAULT_SCHEMA_PATH),
        help="Path to canonical schema.sql (default: apps/api/src/db/schema.sql)",
    )
    parser.add_argument(
        "--date",
        action="append",
        dest="dates",
        help="Optional YYYY-MM-DD trading date filter (repeatable)",
    )
    parser.add_argument("--report-out", help="Optional path to write JSON restore verification report")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        report = restore_archive(
            archive_dir=args.archive_dir,
            db_path=args.db_path,
            schema_path=args.schema_path,
            dates=args.dates,
        )
    except RestoreError as exc:
        print(json.dumps({"status": "ERROR", "error": str(exc)}, indent=2), file=sys.stderr)
        return 1

    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

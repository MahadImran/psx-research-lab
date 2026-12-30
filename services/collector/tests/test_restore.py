"""
Tests for M2-10 offline archive restore & replay (scripts/restore_archive.py).
Uses synthetic representative fixtures only — zero PSX or network calls.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import restore_archive  # noqa: E402


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_raw_shard(
    archive_dir: Path,
    *,
    date_path: str,
    source: str,
    endpoint: str,
    raw_bytes: bytes,
) -> tuple[str, str, str]:
    raw_sha = _sha256(raw_bytes)
    comp = gzip.compress(raw_bytes, compresslevel=9, mtime=0)
    comp_sha = _sha256(comp)
    rel_path = f"raw/{date_path}/{source}_{endpoint}_{raw_sha}.raw.gz"
    target = archive_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(comp)
    return rel_path, raw_sha, comp_sha


def _write_legacy_json_shard(
    archive_dir: Path,
    *,
    date_path: str,
    source: str,
    endpoint: str,
    ts_slug: str,
    payload: object,
) -> tuple[str, str, str]:
    raw_bytes = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    raw_sha = _sha256(raw_bytes)
    comp = gzip.compress(raw_bytes, compresslevel=9, mtime=0)
    comp_sha = _sha256(comp)
    rel_path = f"raw/{date_path}/{source}_{endpoint}_{ts_slug}_{raw_sha[:8]}.json.gz"
    target = archive_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(comp)
    return rel_path, raw_sha, comp_sha


def _write_manifest(
    archive_dir: Path,
    *,
    trading_date: str,
    files: list[str],
    file_hashes: dict[str, str],
    file_metadata: dict[str, dict[str, str]],
    source: str = "psx-dps",
    generated_at_utc: str = "2026-11-02T12:00:00Z",
) -> Path:
    manifest = {
        "manifestVersion": "1.0.0",
        "tradingDate": trading_date,
        "generatedAtUtc": generated_at_utc,
        "source": source,
        "verifiedArchiveFiles": sorted(files),
        "fileHashes": file_hashes,
        "fileMetadata": file_metadata,
        "cycles": [
            {
                "cycleId": f"cycle-{trading_date}",
                "generatedAtUtc": generated_at_utc,
                "files": sorted(files),
            }
        ],
    }
    mpath = archive_dir / "manifests" / f"{trading_date}.json"
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return mpath


def _build_representative_archive(archive_dir: Path) -> None:
    files: list[str] = []
    hashes: dict[str, str] = {}
    meta: dict[str, dict[str, str]] = {}

    def _add(rel: str, raw_sha: str, comp_sha: str) -> None:
        files.append(rel)
        hashes[rel] = raw_sha
        meta[rel] = {"rawSha256": raw_sha, "compressedSha256": comp_sha}

    # 1. Indices
    indices_bytes = json.dumps(
        [
            {"code": "KSE100", "current": 91000.5, "change": 450.25, "changePercent": 0.50, "volume": 120000000},
            {"code": "KMI30", "current": 139000.0, "change": -120.0, "changePercent": -0.09, "volume": 55000000},
        ]
    ).encode("utf-8")
    _add(*_write_raw_shard(archive_dir, date_path="2026/11/02", source="psx-dps", endpoint="indices_live", raw_bytes=indices_bytes))

    # 2. Whole-market snapshot (includes one bad row to verify quarantine handling)
    snap_bytes = json.dumps(
        {
            "captured_at": "2026-11-02T11:30:00Z",
            "rows": [
                {"symbol": "OGDC", "current": 185.5, "change": 2.5, "changePercent": 1.37, "volume": 2500000, "high": 187.0, "low": 183.0},
                {"symbol": "ENGROH", "current": 220.0, "change": -1.0, "changePercent": -0.45, "volume": 900000, "high": 222.0, "low": 219.0},
                {"symbol": "BAD", "current": -5.0, "change": 0.0, "changePercent": 0.0, "volume": 100},
            ],
        }
    ).encode("utf-8")
    _add(*_write_raw_shard(archive_dir, date_path="2026/11/02", source="psx-dps", endpoint="market_snapshot_live", raw_bytes=snap_bytes))

    # 3. EOD OGDC (nullable high/low preserved)
    ogdc_eod = json.dumps(
        [
            {"date": "2026-10-30", "open": 180.0, "close": 182.5, "volume": 1500000},
            {"date": "2026-11-02", "open": 183.0, "close": 185.5, "volume": 2500000},
        ]
    ).encode("utf-8")
    _add(*_write_raw_shard(archive_dir, date_path="2026/11/02", source="psx-dps", endpoint="eod_OGDC", raw_bytes=ogdc_eod))

    # 4. EOD ENGROH
    engroh_eod = json.dumps(
        [
            {"date": "2026-11-02", "open": 221.0, "close": 220.0, "volume": 900000},
        ]
    ).encode("utf-8")
    _add(*_write_raw_shard(archive_dir, date_path="2026/11/02", source="psx-dps", endpoint="eod_ENGROH", raw_bytes=engroh_eod))

    # 5. Intraday ticks with legitimate identical consecutive ticks
    ogdc_ticks = json.dumps(
        [
            {"time": "09:30:00", "price": 183.5, "volume": 100},
            {"time": "09:30:00", "price": 183.5, "volume": 100},
            {"time": "09:30:05", "price": 184.0, "volume": 500},
        ]
    ).encode("utf-8")
    _add(*_write_raw_shard(archive_dir, date_path="2026/11/02", source="psx-dps", endpoint="intraday_OGDC", raw_bytes=ogdc_ticks))

    _write_manifest(
        archive_dir,
        trading_date="2026-11-02",
        files=files,
        file_hashes=hashes,
        file_metadata=meta,
    )


class TestArchiveRestore(unittest.TestCase):
    def test_representative_restore_lineage_and_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "restored.sqlite"
            _build_representative_archive(archive_dir)

            report1 = restore_archive.restore_archive(archive_dir, db_path)
            self.assertEqual(report1["status"], "OK")
            self.assertEqual(report1["manifestsProcessed"], 1)
            self.assertEqual(report1["manifestsSkipped"], 0)
            self.assertEqual(report1["filesVerified"], 5)
            self.assertEqual(report1["networkCallsAttempted"], 0)
            self.assertEqual(report1["counts"]["raw_ingestions"], 1)
            self.assertEqual(report1["counts"]["data_publications"], 1)
            self.assertEqual(report1["counts"]["daily_bars"], 3)
            self.assertEqual(report1["counts"]["daily_bars_active"], 3)
            self.assertEqual(report1["counts"]["snapshots"], 1)
            self.assertEqual(report1["counts"]["snapshot_observations"], 2)  # BAD quarantined
            self.assertEqual(report1["counts"]["intraday_ticks"], 3)  # identical ticks preserved
            self.assertEqual(report1["counts"]["index_history"], 2)
            self.assertEqual(report1["counts"]["index_history_active"], 2)
            self.assertGreaterEqual(report1["quarantinedRows"], 1)

            conn = sqlite3.connect(str(db_path))
            try:
                # Verify nullable high/low preserved as NULL (never fabricated 0.0)
                row = conn.execute(
                    "SELECT high, low, data_grade, row_hash, payload_sha256, ingestion_id "
                    "FROM daily_bars WHERE symbol='OGDC' AND trading_date='2026-11-02'"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertIsNone(row[0])
                self.assertIsNone(row[1])
                self.assertEqual(row[2], "GRADE_B")
                self.assertEqual(len(row[3]), 64)
                self.assertEqual(len(row[4]), 64)
                self.assertTrue(row[5].startswith("restore-2026-11-02-"))

                # Verify identical ticks kept distinct by monotonic sequence_id
                seq_ids = [
                    r[0]
                    for r in conn.execute(
                        "SELECT sequence_id FROM intraday_ticks WHERE symbol='OGDC' ORDER BY sequence_id"
                    ).fetchall()
                ]
                self.assertEqual(seq_ids, [0, 1, 2])
            finally:
                conn.close()

            # Second replay must be completely idempotent
            report2 = restore_archive.restore_archive(archive_dir, db_path)
            self.assertEqual(report2["manifestsProcessed"], 0)
            self.assertEqual(report2["manifestsSkipped"], 1)
            self.assertEqual(report2["counts"], report1["counts"])
            self.assertEqual(report2["integrityDigest"], report1["integrityDigest"])

    def test_revision_handling_preserves_prior_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "revisions.sqlite"
            _build_representative_archive(archive_dir)
            restore_archive.restore_archive(archive_dir, db_path)

            # Second manifest revises OGDC 2026-11-02 bar with settled high/low + revised close
            rev_eod = json.dumps(
                [
                    {"date": "2026-11-02", "open": 183.0, "high": 187.0, "low": 182.5, "close": 186.0, "volume": 2550000},
                ]
            ).encode("utf-8")
            rel_eod, sha_eod, comp_eod = _write_raw_shard(
                archive_dir, date_path="2026/11/03", source="psx-dps", endpoint="eod_OGDC", raw_bytes=rev_eod
            )

            rev_idx = json.dumps(
                [
                    {"code": "KSE100", "current": 91000.5, "change": 450.25, "changePercent": 0.50, "volume": 120000000},
                    {"code": "KMI30", "current": 139100.0, "change": -20.0, "changePercent": -0.01, "volume": 56000000},
                ]
            ).encode("utf-8")
            rel_idx, sha_idx, comp_idx = _write_raw_shard(
                archive_dir, date_path="2026/11/03", source="psx-dps", endpoint="indices_live", raw_bytes=rev_idx
            )

            _write_manifest(
                archive_dir,
                trading_date="2026-11-03",
                files=[rel_eod, rel_idx],
                file_hashes={rel_eod: sha_eod, rel_idx: sha_idx},
                file_metadata={
                    rel_eod: {"rawSha256": sha_eod, "compressedSha256": comp_eod},
                    rel_idx: {"rawSha256": sha_idx, "compressedSha256": comp_idx},
                },
                generated_at_utc="2026-11-03T12:00:00Z",
            )

            report = restore_archive.restore_archive(archive_dir, db_path)
            self.assertEqual(report["manifestsProcessed"], 1)
            self.assertEqual(report["revisionsCreated"], 1)
            self.assertEqual(report["duplicatesSkipped"], 0)

            conn = sqlite3.connect(str(db_path))
            try:
                revs = conn.execute(
                    "SELECT revision, close, high, low, data_grade, is_active "
                    "FROM daily_bars WHERE symbol='OGDC' AND trading_date='2026-11-02' ORDER BY revision"
                ).fetchall()
                self.assertEqual(len(revs), 2)
                self.assertEqual(revs[0], (0, 185.5, None, None, "GRADE_B", 0))
                self.assertEqual(revs[1], (1, 186.0, 187.0, 182.5, "GRADE_A", 1))
            finally:
                conn.close()

    def test_html_fragment_and_legacy_json_gz_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "legacy.sqlite"

            html_indices = (
                "<table><thead><tr><th>INDEX</th><th>CURRENT</th><th>CHANGE</th>"
                "<th>CHANGE (%)</th><th>VOLUME</th></tr></thead>"
                "<tbody><tr><td>KSE100</td><td>92,000.0</td><td>500.0</td><td>0.55%</td><td>100,000</td></tr></tbody></table>"
            ).encode("utf-8")
            rel_html, sha_html, comp_html = _write_raw_shard(
                archive_dir, date_path="2026/11/04", source="psx-dps", endpoint="indices_live", raw_bytes=html_indices
            )

            rel_leg, sha_leg, comp_leg = _write_legacy_json_shard(
                archive_dir,
                date_path="2026/11/04",
                source="dps",
                endpoint="eod_HBL",
                ts_slug="20261104T100000Z",
                payload=[{"date": "2026-11-04", "open": 150.0, "close": 152.0, "volume": 400000}],
            )

            _write_manifest(
                archive_dir,
                trading_date="2026-11-04",
                files=[rel_html, rel_leg],
                file_hashes={rel_html: sha_html, rel_leg: sha_leg},
                file_metadata={
                    rel_html: {"rawSha256": sha_html, "compressedSha256": comp_html},
                    rel_leg: {"compressedSha256": comp_leg},
                },
                generated_at_utc="2026-11-04T12:00:00Z",
            )

            report = restore_archive.restore_archive(archive_dir, db_path)
            self.assertEqual(report["counts"]["index_history"], 1)
            self.assertEqual(report["counts"]["daily_bars"], 1)

    def test_checksum_mismatch_missing_shard_and_path_traversal_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "fail.sqlite"
            _build_representative_archive(archive_dir)

            # Tamper with manifest fileHashes
            mpath = archive_dir / "manifests" / "2026-11-02.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            first_file = mdata["verifiedArchiveFiles"][0]
            mdata["fileHashes"][first_file] = "0" * 64
            mpath.write_text(json.dumps(mdata), encoding="utf-8")

            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

            # Path traversal
            mdata["verifiedArchiveFiles"] = ["../outside.raw.gz"]
            mdata["fileHashes"] = {}
            mdata["fileMetadata"] = {}
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

            # Missing file
            mdata["verifiedArchiveFiles"] = ["raw/2026/11/02/missing.raw.gz"]
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

    def test_corrupt_raw_gz_bytes_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "corrupt.sqlite"
            _build_representative_archive(archive_dir)

            shard = next((archive_dir / "raw").rglob("*.raw.gz"))
            shard.write_bytes(b"not-valid-gzip")
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

    def test_network_guard_blocks_outbound_sockets(self) -> None:
        import socket

        with restore_archive._block_network():
            with self.assertRaises(restore_archive.NetworkBlockedError):
                socket.create_connection(("dps.psx.com.pk", 443), timeout=1)

    def test_shell_wrapper_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "cli.sqlite"
            report_path = root / "report.json"
            _build_representative_archive(archive_dir)

            proc = subprocess.run(
                [
                    "bash",
                    str(REPO_ROOT / "scripts" / "restore_archive.sh"),
                    "--archive-dir",
                    str(archive_dir),
                    "--db-path",
                    str(db_path),
                    "--report-out",
                    str(report_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["counts"]["daily_bars"], 3)

    def test_quarantined_daily_bars_are_skipped_and_preserve_prior_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "q.sqlite"
            _build_representative_archive(archive_dir)
            restore_archive.restore_archive(archive_dir, db_path)

            bad_eod = json.dumps(
                [
                    {"date": "2026-11-02", "open": None, "close": 185.0, "volume": 1000},
                    {"date": "2026-11-02", "open": 180.0, "close": -5.0, "volume": 1000},
                    {"date": "2026-11-02", "open": 180.0, "close": 185.0, "volume": "N/A"},
                ]
            ).encode("utf-8")
            rel, sha, comp = _write_raw_shard(
                archive_dir, date_path="2026/11/03", source="psx-dps", endpoint="eod_OGDC", raw_bytes=bad_eod
            )
            _write_manifest(
                archive_dir,
                trading_date="2026-11-03",
                files=[rel],
                file_hashes={rel: sha},
                file_metadata={rel: {"rawSha256": sha, "compressedSha256": comp}},
                generated_at_utc="2026-11-03T12:00:00Z",
            )

            report = restore_archive.restore_archive(archive_dir, db_path)
            self.assertEqual(report["quarantinedRows"], 3)
            self.assertEqual(report["revisionsCreated"], 0)

            conn = sqlite3.connect(str(db_path))
            try:
                rows = conn.execute(
                    "SELECT revision, close, is_active FROM daily_bars "
                    "WHERE symbol='OGDC' AND trading_date='2026-11-02' ORDER BY revision"
                ).fetchall()
                self.assertEqual(rows, [(0, 185.5, 1)])
            finally:
                conn.close()

    def test_unverified_legacy_shard_and_empty_hash_and_date_mismatch_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive_dir = root / "archive"
            db_path = root / "unverified.sqlite"

            rel_leg, _sha_leg, _comp_leg = _write_legacy_json_shard(
                archive_dir,
                date_path="2026/11/04",
                source="dps",
                endpoint="eod_HBL",
                ts_slug="20261104T100000Z",
                payload=[{"date": "2026-11-04", "open": 150.0, "close": 152.0, "volume": 400000}],
            )
            # No hash anywhere -> must fail closed
            mpath = _write_manifest(
                archive_dir,
                trading_date="2026-11-04",
                files=[rel_leg],
                file_hashes={},
                file_metadata={},
                generated_at_utc="2026-11-04T12:00:00Z",
            )
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

            # Empty hash entry -> must fail closed
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["fileHashes"] = {rel_leg: ""}
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)

            # Mismatched tradingDate vs filename stem -> must fail closed
            mdata["tradingDate"] = "2026-11-05"
            mdata["fileHashes"] = {}
            mpath.write_text(json.dumps(mdata), encoding="utf-8")
            with self.assertRaises(restore_archive.RestoreIntegrityError):
                restore_archive.restore_archive(archive_dir, db_path)


if __name__ == "__main__":
    unittest.main()

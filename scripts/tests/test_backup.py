"""Tests for M3-07 encrypted D1 export, archive publishing, and isolated restore."""

from __future__ import annotations

import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.backup import d1_backup  # noqa: E402

SCHEMA_PATH = REPO_ROOT / "apps" / "api" / "src" / "db" / "schema.sql"
AEAD_SCRIPT = REPO_ROOT / "scripts" / "backup" / "aead.mjs"
TEST_KEY_B64 = base64.b64encode(bytes(range(1, 33))).decode("ascii")
TEST_KEY_HEX = bytes(range(1, 33)).hex()
WRONG_KEY_B64 = base64.b64encode(bytes(range(33, 65))).decode("ascii")
FAKE_ACCOUNT_ID = "0123456789abcdef0123456789abcdef"
FAKE_DB_UUID = "11111111-2222-3333-4444-555555555555"


def _seed_representative_db(db_path: Path) -> None:
    """Create a canonical DB with market data, migration ledger, and sensitive research rows."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        # Also include future M4/M5 sensitive research tables to verify schema-agnostic coverage.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS experiment_revisions (
                revision_id TEXT PRIMARY KEY,
                experiment_id TEXT NOT NULL,
                patch_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                FOREIGN KEY (experiment_id) REFERENCES experiments (experiment_id)
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                message_id TEXT PRIMARY KEY,
                experiment_id TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blob_probe (
                id INTEGER PRIMARY KEY,
                raw_bytes BLOB,
                signed_zero REAL,
                note TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, checksum_sha256, applied_at_utc) VALUES (?, ?, ?)",
            ("0001_initial_schema", "a" * 64, "2026-12-30T10:00:00Z"),
        )
        conn.execute(
            "INSERT INTO schema_migrations (version, checksum_sha256, applied_at_utc) VALUES (?, ?, ?)",
            ("0002_coordination_cutover", "b" * 64, "2026-12-30T10:05:00Z"),
        )
        conn.execute(
            "INSERT INTO sources (source_id, name, base_url, status) VALUES (?, ?, ?, 'ACTIVE')",
            ("psx-dps", "PSX DPS", "https://dps.psx.com.pk"),
        )
        conn.execute(
            "INSERT INTO symbols (symbol, name, sector, is_index, is_active, first_seen_date, last_seen_date) "
            "VALUES (?, ?, ?, 0, 1, '2026-12-01', '2026-12-31')",
            ("OGDC", "Oil & Gas Development", "OIL & GAS"),
        )
        conn.execute(
            """
            INSERT INTO raw_ingestions (
                ingestion_id, source, trading_date, sha256, content_sha256,
                archive_path, status, records_count, manifest_json, fetched_at_utc, accepted_at_utc, publish_version
            ) VALUES (?, ?, ?, ?, ?, ?, 'ACCEPTED', 1, '{}', ?, ?, 1)
            """,
            (
                "ing-1",
                "psx-dps",
                "2026-12-31",
                "c" * 64,
                "d" * 64,
                "manifests/2026-12-31.json",
                "2026-12-31T10:30:00Z",
                "2026-12-31T10:31:00Z",
            ),
        )
        conn.execute(
            """
            INSERT INTO data_publications (
                publish_version, ingestion_id, manifest_json, payload_sha256, content_sha256,
                trading_date, source, records_count, fetched_at_utc, published_at_utc
            ) VALUES (1, 'ing-1', '{}', ?, ?, '2026-12-31', 'psx-dps', 1, '2026-12-31T10:30:00Z', '2026-12-31T10:31:00Z')
            """,
            ("c" * 64, "d" * 64),
        )
        # Nullable high/low preserved on daily_bars.
        conn.execute(
            """
            INSERT INTO daily_bars (
                source, symbol, trading_date, revision, open, high, low, close, volume,
                is_quarantined, data_grade, row_hash, payload_sha256, ingestion_id, fetched_at_utc, is_active
            ) VALUES ('psx-dps', 'OGDC', '2026-12-31', 0, 100.5, NULL, NULL, 102.25, 150000, 0, 'GRADE_B', ?, ?, 'ing-1', '2026-12-31T10:30:00Z', 1)
            """,
            ("e" * 64, "f" * 64),
        )
        # Identical consecutive intraday ticks preserved by sequence_id.
        for seq in (1, 2):
            conn.execute(
                """
                INSERT INTO intraday_ticks (symbol, trading_date, sequence_id, market_time_karachi, timestamp_utc, price, volume)
                VALUES ('OGDC', '2026-12-31', ?, '10:00:00', '2026-12-31T05:00:00Z', 101.0, 500)
                """,
                (seq,),
            )
        # Sensitive self-referencing experiments + revisions + chat messages.
        conn.execute(
            "INSERT INTO experiments (experiment_id, parent_id, name, spec_json, spec_hash) VALUES (?, NULL, ?, ?, ?)",
            ("exp-root", "Private DCA Strategy", '{"kind":"DCA","amountPkr":10000}', "1" * 64),
        )
        conn.execute(
            "INSERT INTO experiments (experiment_id, parent_id, name, spec_json, spec_hash) VALUES (?, ?, ?, ?, ?)",
            ("exp-child", "exp-root", "Quarterly Variant", '{"kind":"DCA","cadence":"Q"}', "2" * 64),
        )
        conn.execute(
            "INSERT INTO experiment_revisions (revision_id, experiment_id, patch_json, created_at_utc) VALUES (?, ?, ?, ?)",
            ("rev-1", "exp-child", '{"op":"replace","path":"/cadence","value":"Q"}', "2026-12-31T11:00:00Z"),
        )
        conn.execute(
            "INSERT INTO chat_messages (message_id, experiment_id, role, content, created_at_utc) VALUES (?, ?, ?, ?, ?)",
            ("msg-1", "exp-root", "user", "SENSITIVE_RESEARCH_NOTE_DO_NOT_LEAK", "2026-12-31T11:01:00Z"),
        )
        conn.execute(
            "INSERT INTO quota_days (quota_date, global_calls_used, global_limit) VALUES ('2026-12-31', 3, 50)"
        )
        conn.execute(
            "INSERT INTO quota_visitors (visitor_token_hash, quota_date, calls_used, last_called_at_utc) "
            "VALUES ('tokhash123', '2026-12-31', 2, '2026-12-31T11:02:00Z')"
        )
        conn.execute(
            "INSERT INTO blob_probe (id, raw_bytes, signed_zero, note) VALUES (1, ?, ?, ?)",
            (b"\x00\x01\xfe\xff", -0.0, "unicode-pk-\u20a8-test"),
        )
        conn.execute(
            "UPDATE coordination_state SET authority_mode='D1_ACTIVE', lease_epoch=7 WHERE id=1"
        )
        conn.commit()
    finally:
        conn.close()


class AeadCryptoTests(unittest.TestCase):
    def _run_aead(self, args: list[str], key: str | None = TEST_KEY_B64) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.pop("BACKUP_ENCRYPTION_KEY", None)
        if key is not None:
            env["BACKUP_ENCRYPTION_KEY"] = key
        return subprocess.run(
            ["node", str(AEAD_SCRIPT), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_roundtrip_base64_and_hex_and_ind_cpa(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            plain = t / "plain.bin"
            plain.write_bytes(b"PSX secret research \x00\xff " * 200)
            enc1 = t / "e1.enc"
            enc2 = t / "e2.enc"
            dec = t / "dec.bin"

            r1 = self._run_aead(["encrypt", "--in", str(plain), "--out", str(enc1), "--export-id", "d1-test-1"], TEST_KEY_B64)
            r2 = self._run_aead(["encrypt", "--in", str(plain), "--out", str(enc2), "--export-id", "d1-test-1"], TEST_KEY_HEX)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r2.returncode, 0, r2.stderr)

            m1 = json.loads(r1.stdout)
            m2 = json.loads(r2.stdout)
            self.assertEqual(m1["keyId"], m2["keyId"])
            self.assertNotEqual(enc1.read_bytes(), enc2.read_bytes())  # fresh salt & IV
            self.assertNotEqual(m1["ciphertextSha256"], m2["ciphertextSha256"])

            # Header inspect works without decryption key.
            insp = self._run_aead(["inspect", "--in", str(enc1)], key=None)
            self.assertEqual(insp.returncode, 0, insp.stderr)
            insp_meta = json.loads(insp.stdout)
            self.assertEqual(insp_meta["keyId"], m1["keyId"])
            self.assertNotIn("plaintextBytes", insp_meta)

            rd = self._run_aead(["decrypt", "--in", str(enc1), "--out", str(dec)], TEST_KEY_HEX)
            self.assertEqual(rd.returncode, 0, rd.stderr)
            self.assertEqual(dec.read_bytes(), plain.read_bytes())

    def test_rejects_missing_short_zero_and_invalid_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            plain = t / "p.txt"
            plain.write_text("hello")
            out = t / "o.enc"
            for bad_key in (
                None,
                "",
                "too-short",
                base64.b64encode(b"x" * 16).decode(),
                "0" * 64,
                "not!base64",
                TEST_KEY_B64 + "====",  # excess padding rejected
            ):
                res = self._run_aead(["encrypt", "--in", str(plain), "--out", str(out), "--export-id", "bad-k"], bad_key)
                self.assertNotEqual(res.returncode, 0)
                self.assertFalse(out.exists())

    def test_detects_tampering_and_wrong_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            plain = t / "p.txt"
            plain.write_text("sensitive-experiment-data")
            enc = t / "e.enc"
            dec = t / "d.txt"
            self.assertEqual(
                self._run_aead(["encrypt", "--in", str(plain), "--out", str(enc), "--export-id", "tamp-1"]).returncode,
                0,
            )
            original = bytearray(enc.read_bytes())

            # Wrong key fails closed.
            bad_k = self._run_aead(["decrypt", "--in", str(enc), "--out", str(dec)], WRONG_KEY_B64)
            self.assertNotEqual(bad_k.returncode, 0)
            self.assertFalse(dec.exists())

            # Flip 1 bit in magic, header JSON (AAD), ciphertext, and GCM auth tag.
            header_len = int.from_bytes(original[10:14], "big")
            for idx in (0, 15, 14 + header_len, len(original) - 1):
                tampered = bytearray(original)
                tampered[idx] ^= 0x01
                t_file = t / f"tamp-{idx}.enc"
                t_file.write_bytes(bytes(tampered))
                res = self._run_aead(["decrypt", "--in", str(t_file), "--out", str(dec)])
                self.assertNotEqual(res.returncode, 0, f"Tamper at byte {idx} was not rejected!")
                self.assertFalse(dec.exists())

    def test_enforces_max_decompressed_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            plain = t / "big.txt"
            plain.write_bytes(b"A" * 50_000)
            enc = t / "big.enc"
            dec = t / "dec.txt"
            self.assertEqual(
                self._run_aead(["encrypt", "--in", str(plain), "--out", str(enc), "--export-id", "bomb-1"]).returncode,
                0,
            )
            res = self._run_aead(["decrypt", "--in", str(enc), "--out", str(dec), "--max-plaintext-bytes", "1024"])
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("safety bound", res.stderr)
            self.assertFalse(dec.exists())
            # Trailing garbage in numeric bound rejected.
            bad_num = self._run_aead(["decrypt", "--in", str(enc), "--out", str(dec), "--max-plaintext-bytes", "1024abc"])
            self.assertNotEqual(bad_num.returncode, 0)
            self.assertFalse(dec.exists())

    def test_keygen_produces_valid_key(self) -> None:
        res = self._run_aead(["keygen"], key=None)
        self.assertEqual(res.returncode, 0, res.stderr)
        meta = json.loads(res.stdout)
        raw = base64.b64decode(meta["keyBase64"], validate=True)
        self.assertEqual(len(raw), 32)
        self.assertEqual(len(meta["keyId"]), 16)


class SnapshotAndRestoreTests(unittest.TestCase):
    def test_sqlite_export_encrypt_restore_roundtrip_and_type_fidelity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_db = t / "source.sqlite"
            restored_db = t / "restored.sqlite"
            enc_path = t / "backup.enc"
            manifest_path = t / "backup.manifest.json"
            _seed_representative_db(src_db)

            snap = d1_backup.export_sqlite_snapshot(src_db, exported_at_utc="2027-01-01T18:30:00Z")
            self.assertEqual(snap["schemaVersion"], "0002_coordination_cutover")
            self.assertIn("experiments", snap["sensitiveTablesPresent"])
            self.assertIn("chat_messages", snap["sensitiveTablesPresent"])
            self.assertIn("experiment_revisions", snap["sensitiveTablesPresent"])

            crypto_meta = d1_backup.encrypt_snapshot_file(
                snap, enc_path, export_id="d1-20270101T183000Z", encryption_key=TEST_KEY_B64
            )
            # Ciphertext must NOT contain plaintext sensitive note.
            self.assertNotIn(b"SENSITIVE_RESEARCH_NOTE_DO_NOT_LEAK", enc_path.read_bytes())

            manifest = d1_backup.build_sidecar_manifest(
                export_id="d1-20270101T183000Z",
                database_name="psx-research-d1",
                exported_at_utc="2027-01-01T18:30:00Z",
                backup_path="backups/d1/2027/01/d1-20270101T183000Z.enc",
                crypto_meta=crypto_meta,
                snapshot=snap,
            )
            manifest_text = json.dumps(manifest)
            self.assertNotIn("SENSITIVE_RESEARCH_NOTE_DO_NOT_LEAK", manifest_text)
            self.assertNotIn("integrityDigest", manifest_text)
            self.assertNotIn("tableHashes", manifest_text)
            manifest_path.write_text(manifest_text, encoding="utf-8")

            report = d1_backup.decrypt_and_verify_restore(
                enc_path,
                expected_ciphertext_sha256=crypto_meta["ciphertextSha256"],
                target_db_path=restored_db,
                encryption_key=TEST_KEY_B64,
            )
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["networkCallsAttempted"], 0)
            self.assertEqual(report["integrityDigest"], snap["integrityDigest"])
            self.assertEqual(report["tableCounts"], snap["tableCounts"])
            self.assertEqual(report["tableHashes"], snap["tableHashes"])
            self.assertEqual(report["schemaMigrations"], snap["schemaMigrations"])

            # Directly inspect restored DB values for NULL/BLOB/REAL/FK/tick fidelity.
            conn = sqlite3.connect(str(restored_db))
            try:
                bar = conn.execute(
                    "SELECT high, low, close, data_grade FROM daily_bars WHERE symbol='OGDC'"
                ).fetchone()
                self.assertEqual(bar, (None, None, 102.25, "GRADE_B"))

                ticks = conn.execute(
                    "SELECT sequence_id, price, volume FROM intraday_ticks ORDER BY sequence_id"
                ).fetchall()
                self.assertEqual(ticks, [(1, 101.0, 500), (2, 101.0, 500)])

                msg = conn.execute("SELECT content FROM chat_messages WHERE message_id='msg-1'").fetchone()
                self.assertEqual(msg, ("SENSITIVE_RESEARCH_NOTE_DO_NOT_LEAK",))

                blob_row = conn.execute("SELECT raw_bytes, signed_zero, note FROM blob_probe WHERE id=1").fetchone()
                self.assertEqual(blob_row[0], b"\x00\x01\xfe\xff")
                self.assertEqual(blob_row[2], "unicode-pk-\u20a8-test")

                coord = conn.execute("SELECT authority_mode, lease_epoch FROM coordination_state WHERE id=1").fetchone()
                self.assertEqual(coord, ("D1_ACTIVE", 7))
            finally:
                conn.close()

    def test_refuses_overwrite_and_detects_tampered_snapshot_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_db = t / "src.sqlite"
            _seed_representative_db(src_db)
            # Create AUTOINCREMENT gap (B3): insert 3 rows, delete highest row (id=3) -> seq must remain 3.
            conn = sqlite3.connect(str(src_db))
            try:
                for i in (1, 2, 3):
                    conn.execute(
                        "INSERT INTO health_logs (source, event_type, details_json) VALUES ('psx-dps', 'CHECK', ?)",
                        (f'{{"i":{i}}}',),
                    )
                conn.execute("DELETE FROM health_logs WHERE id = 3")
                conn.commit()
                orig_seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='health_logs'").fetchone()[0]
                self.assertEqual(orig_seq, 3)
            finally:
                conn.close()

            snap = d1_backup.export_sqlite_snapshot(src_db)
            self.assertEqual(snap["sqliteSequence"]["health_logs"], 3)

            restored_db = t / "seq-restored.sqlite"
            report = d1_backup.restore_snapshot_to_sqlite(snap, restored_db)
            self.assertEqual(report["status"], "OK")

            conn = sqlite3.connect(str(restored_db))
            try:
                restored_seq = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='health_logs'").fetchone()[0]
                self.assertEqual(restored_seq, 3)
                cur = conn.execute(
                    "INSERT INTO health_logs (source, event_type, details_json) VALUES ('psx-dps', 'CHECK', '{}')"
                )
                self.assertEqual(cur.lastrowid, 4)
            finally:
                conn.close()

            # Refuses existing target DB.
            with self.assertRaises(d1_backup.BackupError):
                d1_backup.restore_snapshot_to_sqlite(snap, src_db)

            # Tampered table row without updating tableHashes fails closed.
            bad_snap = json.loads(json.dumps(snap))
            bad_snap["tables"]["chat_messages"]["rows"][0][3]["v"] = "TAMPERED"
            with self.assertRaises(d1_backup.BackupSecurityError):
                d1_backup.restore_snapshot_to_sqlite(bad_snap, t / "fresh.sqlite")
            self.assertFalse((t / "fresh.sqlite").exists())

    def test_sql_dump_tokenizer_handles_cf_tables_multiline_quotes_and_fk_pragma(self) -> None:
        # B2 regression: verify all 5 cases that break line-based filtering.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dump.sqlite"
            sql_dump = "\n".join(
                [
                    "PRAGMA foreign_keys=ON;",
                    "CREATE TABLE _cf_KV (key TEXT PRIMARY KEY, value BLOB); CREATE TABLE parent (id TEXT PRIMARY KEY);",
                    "INSERT OR REPLACE INTO `_cf_KV` VALUES ('a;\n', X'01');",
                    "INSERT INTO [_cf_metadata] VALUES ('k', 'v');",
                    "CREATE TABLE child (id TEXT PRIMARY KEY, parent_id TEXT, FOREIGN KEY(parent_id) REFERENCES parent(id));",
                    "INSERT INTO child VALUES ('c1', 'p1');",
                    "INSERT INTO parent VALUES ('p1');",
                    "CREATE TABLE notes (id TEXT PRIMARY KEY, content TEXT);",
                    "INSERT INTO notes VALUES ('n1', 'debug:\nCREATE TABLE _cf_KV (k TEXT, v BLOB);\nThanks!');",
                ]
            ).encode("utf-8")
            d1_backup._load_sql_dump_to_sqlite(sql_dump, db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()}
                self.assertIn("parent", tables)
                self.assertIn("child", tables)
                self.assertIn("notes", tables)
                self.assertNotIn("_cf_KV", tables)
                note = conn.execute("SELECT content FROM notes WHERE id='n1'").fetchone()[0]
                self.assertEqual(note, "debug:\nCREATE TABLE _cf_KV (k TEXT, v BLOB);\nThanks!")
            finally:
                conn.close()


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._buf = BytesIO(body)
        self.status = status

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeOpener:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state

    def open(self, req: object, timeout: float = 0) -> _FakeHTTPResponse:  # noqa: ARG002
        url = urlparse(req.full_url)  # type: ignore[attr-defined]
        path = url.path
        if url.query:
            full_path = f"{path}?{url.query}"
        else:
            full_path = path
        method = req.get_method()  # type: ignore[attr-defined]
        data = req.data  # type: ignore[attr-defined]
        state = self.state

        def json_resp(code: int, obj: object) -> _FakeHTTPResponse:
            body = json.dumps(obj).encode("utf-8")
            if code >= 400:
                raise HTTPError(req.full_url, code, "err", {}, BytesIO(body))  # type: ignore[attr-defined]
            return _FakeHTTPResponse(body, code)

        files: dict[str, tuple[bytes, str]] = state["files"]  # type: ignore[assignment]

        if method == "GET":
            if path == "/repos/MahadImran/psx-research-data":
                return json_resp(
                    200,
                    {
                        "private": state["repo_private"],
                        "size": state["repo_size_kb"],
                        "default_branch": "main",
                    },
                )
            if path.startswith("/repos/MahadImran/psx-research-data/contents/"):
                rel = unquote(path.split("/contents/", 1)[1])
                entry = files.get(rel)
                if not entry:
                    return json_resp(404, {"message": "Not Found"})
                raw, sha = entry
                if state["corrupt_readback"] and rel.endswith(".enc"):
                    raw = b"X" + raw[1:]
                if state["use_blob_api_for_enc"] and rel.endswith(".enc"):
                    return json_resp(200, {"sha": sha, "size": len(raw), "encoding": "none", "content": ""})
                return json_resp(
                    200,
                    {
                        "sha": sha,
                        "size": len(raw),
                        "encoding": "base64",
                        "content": base64.b64encode(raw).decode("ascii"),
                    },
                )
            if path.startswith("/repos/MahadImran/psx-research-data/git/blobs/"):
                target_sha = path.split("/git/blobs/", 1)[1]
                for _rel, (raw, sha) in files.items():
                    if sha == target_sha:
                        return json_resp(
                            200,
                            {
                                "sha": sha,
                                "encoding": "base64",
                                "content": base64.b64encode(raw).decode("ascii"),
                            },
                        )
                return json_resp(404, {"message": "Blob not found"})
            if full_path.startswith(f"/accounts/{FAKE_ACCOUNT_ID}/d1/database?"):
                return json_resp(
                    200,
                    {"success": True, "result": [{"name": "psx-research-d1", "uuid": FAKE_DB_UUID}]},
                )
            if path == "/signed-export.sql":
                return _FakeHTTPResponse(str(state["d1_sql"]).encode("utf-8"), 200)
            return json_resp(404, {"error": "unknown"})

        if method == "PUT":
            if path.startswith("/repos/MahadImran/psx-research-data/contents/"):
                rel = unquote(path.split("/contents/", 1)[1])
                payload = json.loads(data.decode("utf-8"))
                raw = base64.b64decode(payload["content"])
                sha = hashlib.sha1(raw).hexdigest()
                files[rel] = (raw, sha)
                return json_resp(201, {"commit": {"sha": sha}})
            return json_resp(404, {"error": "unknown"})

        if method == "POST":
            if path == f"/accounts/{FAKE_ACCOUNT_ID}/d1/database/{FAKE_DB_UUID}/export":
                state["d1_polls"] = int(state["d1_polls"]) + 1  # type: ignore[arg-type]
                if state["d1_polls"] == 1:
                    return json_resp(
                        200,
                        {
                            "success": True,
                            "result": {"status": "active", "at_bookmark": "bm-1"},
                        },
                    )
                signed_url = str(state["signed_url"])
                return json_resp(
                    200,
                    {
                        "success": True,
                        "result": {
                            "status": "complete",
                            "result": {"signed_url": signed_url},
                        },
                    },
                )
            return json_resp(404, {"error": "unknown"})

        return json_resp(405, {"error": "method not allowed"})


class MockCloudPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_url = "https://mock.local"
        self.state: dict[str, object] = {
            "repo_private": True,
            "repo_size_kb": 500,
            "files": {},  # path -> (bytes, sha)
            "corrupt_readback": False,
            "use_blob_api_for_enc": False,
            "d1_sql": "",
            "d1_polls": 0,
            "signed_url": "https://mock.local/signed-export.sql",
        }
        self.opener = _FakeOpener(self.state)

    def test_end_to_end_d1_export_publish_blob_readback_and_restore_latest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_db = t / "d1.sqlite"
            _seed_representative_db(src_db)
            conn = sqlite3.connect(str(src_db))
            try:
                sql_dump = "\n".join(conn.iterdump())
            finally:
                conn.close()
            # Prepend Cloudflare internal _cf_KV table to verify clean filtering.
            self.state["d1_sql"] = (
                "CREATE TABLE _cf_KV (key TEXT PRIMARY KEY, value BLOB);\n"
                "INSERT INTO _cf_KV VALUES ('k', X'01');\n"
                + sql_dump
            )
            self.state["use_blob_api_for_enc"] = True

            exporter = d1_backup.CloudflareD1Exporter(
                FAKE_ACCOUNT_ID,
                "tok-cf",
                api_base=self.base_url,
                poll_interval_sec=0.0,
            )
            exporter.opener = self.opener  # type: ignore[assignment]
            snapshot = exporter.export_canonical_snapshot("psx-research-d1")
            self.assertEqual(self.state["d1_polls"], 2)
            self.assertNotIn("_cf_KV", snapshot["tableCounts"])

            publisher = d1_backup.GitHubBackupPublisher(
                "MahadImran/psx-research-data", "tok-gh", api_base=self.base_url
            )
            publisher.opener = self.opener  # type: ignore[assignment]
            run_report = d1_backup.run_backup_pipeline(
                snapshot=snapshot,
                publisher=publisher,
                export_id="d1-20270102T000000Z",
                encryption_key=TEST_KEY_B64,
            )
            self.assertEqual(run_report["status"], "OK")
            self.assertTrue(run_report["readbackVerified"])
            self.assertTrue(run_report["restoreVerified"])
            self.assertEqual(run_report["networkCallsDuringRestore"], 0)
            files: dict[str, tuple[bytes, str]] = self.state["files"]  # type: ignore[assignment]
            self.assertIn("backups/d1/latest.json", files)

            # Verify sidecar manifest leaks no sensitive content or plaintext digests.
            manifest_raw = files[run_report["manifestPath"]][0].decode("utf-8")
            self.assertNotIn("SENSITIVE_RESEARCH_NOTE_DO_NOT_LEAK", manifest_raw)
            self.assertNotIn("integrityDigest", manifest_raw)
            self.assertNotIn("tableHashes", manifest_raw)

            restored_db = t / "dr-restored.sqlite"
            restore_report = d1_backup.restore_latest_from_archive(
                publisher=publisher,
                target_db_path=restored_db,
                encryption_key=TEST_KEY_B64,
            )
            self.assertEqual(restore_report["integrityDigest"], snapshot["integrityDigest"])
            self.assertEqual(restore_report["schemaMigrations"], snapshot["schemaMigrations"])
            self.assertTrue(restored_db.is_file())

    def test_refuses_public_repo_size_cap_non_https_and_corrupt_readback(self) -> None:
        publisher = d1_backup.GitHubBackupPublisher(
            "MahadImran/psx-research-data", "tok-gh", api_base=self.base_url, max_repo_size_kb=1000
        )
        publisher.opener = self.opener  # type: ignore[assignment]

        # Public repo rejected.
        self.state["repo_private"] = False
        with self.assertRaises(d1_backup.BackupSecurityError):
            publisher.verify_private_repo()
        self.state["repo_private"] = True

        # Repo over headroom cap rejected.
        self.state["repo_size_kb"] = 1001
        with self.assertRaises(d1_backup.BackupSecurityError):
            publisher.verify_private_repo()
        self.state["repo_size_kb"] = 500

        # Non-HTTPS signed URL rejected by default.
        exporter = d1_backup.CloudflareD1Exporter(
            FAKE_ACCOUNT_ID, "tok-cf", api_base=self.base_url, poll_interval_sec=0.0
        )
        exporter.opener = self.opener  # type: ignore[assignment]
        self.state["signed_url"] = "http://example.com/signed-export.sql"
        with self.assertRaises(d1_backup.BackupSecurityError):
            exporter.export_canonical_snapshot("psx-research-d1")

        # Corrupt readback rejected BEFORE manifest/latest pointer update.
        self.state["corrupt_readback"] = True
        with tempfile.TemporaryDirectory() as tmp:
            src_db = Path(tmp) / "s.sqlite"
            _seed_representative_db(src_db)
            snap = d1_backup.export_sqlite_snapshot(src_db)
            with self.assertRaises(d1_backup.BackupSecurityError):
                d1_backup.run_backup_pipeline(
                    snapshot=snap,
                    publisher=publisher,
                    export_id="d1-corrupt-test",
                    encryption_key=TEST_KEY_B64,
                )
            files: dict[str, tuple[bytes, str]] = self.state["files"]  # type: ignore[assignment]
            self.assertNotIn("backups/d1/latest.json", files)

    def test_cli_export_sqlite_verify_restore_and_missing_key(self) -> None:
        env = dict(os.environ)
        env.pop("BACKUP_ENCRYPTION_KEY", None)
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "backup" / "d1_backup.py"), "run-backup"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("BACKUP_ENCRYPTION_KEY", proc.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            src_db = t / "src.sqlite"
            _seed_representative_db(src_db)
            out_enc = t / "exp.enc"
            out_man = t / "exp.manifest.json"
            restored = t / "restored.sqlite"
            env_k = {**env, "BACKUP_ENCRYPTION_KEY": TEST_KEY_B64}

            r_exp = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "backup" / "d1_backup.py"),
                    "export-sqlite",
                    "--db-path",
                    str(src_db),
                    "--out-enc",
                    str(out_enc),
                    "--out-manifest",
                    str(out_man),
                    "--export-id",
                    "d1-cli-test",
                ],
                env=env_k,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
            exp_meta = json.loads(r_exp.stdout)

            r_ver = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "backup" / "d1_backup.py"),
                    "verify-restore",
                    "--in-enc",
                    str(out_enc),
                    "--expected-sha256",
                    exp_meta["ciphertextSha256"],
                    "--target-db",
                    str(restored),
                ],
                env=env_k,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
            ver_meta = json.loads(r_ver.stdout)
            self.assertEqual(ver_meta["status"], "OK")
            self.assertEqual(ver_meta["networkCallsAttempted"], 0)
            # B1 regression: stdout must never leak plaintext table hashes or integrity digests.
            self.assertNotIn("tableHashes", ver_meta)
            self.assertNotIn("tableCounts", ver_meta)
            self.assertNotIn("integrityDigest", ver_meta)
            self.assertNotIn("schemaMigrations", ver_meta)
            self.assertTrue(restored.is_file())


if __name__ == "__main__":
    unittest.main()

import pytest
from unittest.mock import patch, MagicMock
import base64
import gzip
import hashlib
import json
import urllib.error
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.archive import DurableArchiveManager, ArchiveCommitError, ArchiveCredentialsError


@pytest.mark.parametrize("contents_status", [200, 403, 404])
def test_private_archive_preflight_requires_contents_access(contents_status):
    manager = DurableArchiveManager(token="fake-token", repo_name="test/repo", require_remote=True)
    archive_url = "https://api.github.com/repos/test/repo"
    contents_url = f"{archive_url}/contents/manifests"
    metadata = MagicMock()
    metadata.__enter__.return_value = metadata
    metadata.read.return_value = b'{"private": true, "full_name": "Test/Repo"}'
    contents = MagicMock(status=200)
    contents.__enter__.return_value = contents
    contents.geturl.return_value = contents_url
    outcome = (
        contents if contents_status == 200 else
        urllib.error.HTTPError(contents_url, contents_status, "Forbidden", {}, None)
    )

    with patch("urllib.request.urlopen", side_effect=[metadata, outcome]) as urlopen:
        if contents_status == 200:
            manager.verify_private_repo_access()
        else:
            with pytest.raises(ArchiveCredentialsError, match="manifests directory is not readable"):
                manager.verify_private_repo_access()

    requests = [call.args[0] for call in urlopen.call_args_list]
    assert [request.full_url for request in requests] == [archive_url, contents_url]
    assert [request.get_method() for request in requests] == ["GET", "GET"]
    assert all(request.unredirected_hdrs["Authorization"] == "Bearer fake-token" for request in requests)
    contents.read.assert_not_called()


def test_archive_manager_stages_sharded_gzip(tmp_path):
    archive_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=archive_dir)

    payload = [{"symbol": "OGDC", "price": 136.5} for _ in range(100)]
    rel_path, comp_bytes, sha_hash, uncomp_len = mgr.stage_locally(
        source="psx-dps",
        endpoint="snapshot",
        trading_date="2026-11-02",
        data=payload,
    )

    # 1. Sharded by raw/YYYY/MM/DD/
    assert rel_path.startswith("raw/2026/11/02/psx-dps_snapshot_")
    assert rel_path.endswith(".json.gz")

    # 2. Local file exists and decompresses cleanly
    full_path = os.path.join(archive_dir, rel_path)
    assert os.path.exists(full_path)

    with gzip.open(full_path, "rt") as f:
        decompressed_data = json.load(f)
    assert len(decompressed_data) == 100
    assert decompressed_data[0]["symbol"] == "OGDC"

    # 3. Compression efficiency: gzip size < uncompressed size
    assert len(comp_bytes) < uncomp_len


def test_stage_exact_empty_body_and_preserve_legacy_four_argument_call(tmp_path):
    mgr = DurableArchiveManager(local_archive_dir=str(tmp_path), require_remote=False)
    data = {"observations": []}
    metadata = {}
    staged = mgr.stage_locally("fixture", "test", "2026-11-02", data, raw_bytes=b"", metadata=metadata)
    rel_path, compressed, raw_sha256, size = staged

    assert rel_path.endswith(f"_{raw_sha256}.raw.gz")
    assert gzip.decompress(compressed) == b""
    assert size == 0
    assert mgr.stage_locally("fixture", "test", "2026-11-02", data, raw_bytes=b"") == staged
    assert mgr.read_remote_file(rel_path) == (compressed, "local-sha")
    assert metadata == {
        "raw_sha256": hashlib.sha256(b"").hexdigest(),
        "semantic_sha256": hashlib.sha256(b'{"observations": []}').hexdigest(),
        "compressed_sha256": hashlib.sha256(compressed).hexdigest(),
    }

    legacy_path, legacy_gzip, legacy_sha256, legacy_size = mgr.stage_locally("fixture", "test", "2026-11-02", data)
    assert legacy_path.endswith(".json.gz")
    legacy_bytes = b'{\n  "observations": []\n}'
    assert gzip.decompress(legacy_gzip) == legacy_bytes
    assert legacy_sha256 == hashlib.sha256(legacy_bytes).hexdigest()
    assert legacy_size == len(legacy_bytes)
    mgr.stage_locally("fixture", "test", "2026-11-02", data, metadata=metadata)
    assert metadata["raw_sha256"] is None
    assert metadata["compressed_sha256"] == hashlib.sha256(legacy_gzip).hexdigest()

    (tmp_path / rel_path).write_bytes(b"")
    with pytest.raises(ArchiveCommitError, match="Invalid gzip"):
        mgr.read_remote_file(rel_path)


@pytest.mark.parametrize("damage", [None, "invalid-gzip", "wrong-raw-content", "changed-gzip-header"])
def test_exact_raw_archive_remote_readback_checks_body_and_gzip(tmp_path, damage):
    mgr = DurableArchiveManager(token="fake-token", repo_name="test/repo", local_archive_dir=str(tmp_path))
    body = b"  <p>synthetic \xe9</p>\r\n"
    path, gzip_bytes, _, _ = mgr.stage_locally("fixture", "rows", "2026-11-02", None, raw_bytes=body)
    readback = gzip_bytes
    if damage == "invalid-gzip":
        readback = gzip_bytes[:-2]
    elif damage == "wrong-raw-content":
        readback = gzip.compress(body + b" ", mtime=0)
    elif damage == "changed-gzip-header":
        readback = gzip.compress(body, mtime=1)

    precheck = urllib.error.HTTPError("url", 404, "Not Found", {}, None)
    put = MagicMock(status=201)
    put.__enter__.return_value = put
    get = MagicMock(status=200)
    get.__enter__.return_value = get
    get.read.return_value = json.dumps({
        "sha": "blob-sha",
        "content": base64.encodebytes(readback).decode("ascii"),
    }).encode("utf-8")

    with patch("urllib.request.urlopen", side_effect=[precheck, put, get, get]) as urlopen:
        if damage is None:
            assert mgr.commit_file_to_archive(path, gzip_bytes, "synthetic test")
            archived, blob_sha = mgr.read_remote_file(path)
            assert archived == gzip_bytes
            assert gzip.decompress(archived) == body
            assert blob_sha == "blob-sha"
        else:
            expected_errors = {
                "invalid-gzip": "Invalid gzip",
                "wrong-raw-content": "Exact raw SHA-256 mismatch",
                "changed-gzip-header": "Readback verification hash mismatch",
            }
            with pytest.raises(ArchiveCommitError, match=expected_errors[damage]):
                mgr.commit_file_to_archive(path, gzip_bytes, "synthetic test")

        request = urlopen.call_args_list[1].args[0]
        assert request.get_method() == "PUT"
        assert base64.b64decode(json.loads(request.data)["content"]) == gzip_bytes


def test_exact_raw_archive_rejects_wrong_body_before_upload(tmp_path):
    mgr = DurableArchiveManager(token="fake-token", repo_name="test/repo", local_archive_dir=str(tmp_path))
    path, _, _, _ = mgr.stage_locally("fixture", "rows", "2026-11-02", None, raw_bytes=b"original")
    changed = gzip.compress(b"substitute", mtime=0)

    with patch("urllib.request.urlopen") as urlopen:
        with pytest.raises(ArchiveCommitError, match="Exact raw SHA-256 mismatch"):
            mgr.commit_file_to_archive(path, changed, "synthetic test")
    urlopen.assert_not_called()


def test_archive_manager_fails_closed_in_production_without_token():
    mgr = DurableArchiveManager(token=None, require_remote=True)
    with pytest.raises(ArchiveCredentialsError) as exc_info:
        mgr.commit_file_to_archive("raw/2026/11/02/test.json.gz", b"data", "test commit")
    assert "DATA_REPO_TOKEN required" in str(exc_info.value)


def test_archive_manager_commits_with_readback_verification(tmp_path):
    archive_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token="fake-token", repo_name="test/repo", local_archive_dir=archive_dir)

    test_content = b"compressed-market-data-bytes"
    b64_content = base64.b64encode(test_content).decode("utf-8")

    # Mock urllib calls:
    # 1. read_remote_file pre-check -> 404 (not exists)
    # 2. commit PUT -> 201 Created
    # 3. readback verification GET -> 200 OK with identical content
    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_pre_err = urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        mock_put_resp = MagicMock(status=201)
        mock_put_resp.__enter__.return_value = mock_put_resp

        mock_get_resp = MagicMock(status=200)
        mock_get_resp.read.return_value = json.dumps({
            "sha": "blob-sha-123",
            "content": b64_content,
        }).encode("utf-8")
        mock_get_resp.__enter__.return_value = mock_get_resp

        mock_urlopen.side_effect = [
            mock_pre_err,   # pre-check
            mock_put_resp,  # PUT
            mock_get_resp,  # Readback
        ]

        ok = mgr.commit_file_to_archive("raw/2026/11/02/file.json.gz", test_content, "commit msg")
        assert ok is True


def test_archive_manager_readback_hash_mismatch_raises():
    mgr = DurableArchiveManager(token="fake-token", repo_name="test/repo")
    test_content = b"original-content"
    tampered_content = b"tampered-corrupted-bytes"
    b64_tampered = base64.b64encode(tampered_content).decode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_pre_err = urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        mock_put_resp = MagicMock(status=201)
        mock_put_resp.__enter__.return_value = mock_put_resp

        mock_get_resp = MagicMock(status=200)
        mock_get_resp.read.return_value = json.dumps({
            "sha": "blob-sha-123",
            "content": b64_tampered,
        }).encode("utf-8")
        mock_get_resp.__enter__.return_value = mock_get_resp

        mock_urlopen.side_effect = [
            mock_pre_err,
            mock_put_resp,
            mock_get_resp,
        ]

        with pytest.raises(ArchiveCommitError) as exc_info:
            mgr.commit_file_to_archive("raw/2026/11/02/corrupt.json.gz", test_content, "commit msg")
        assert "Readback verification hash mismatch" in str(exc_info.value)


def test_archive_manager_idempotent_existing_file():
    mgr = DurableArchiveManager(token="fake-token", repo_name="test/repo")
    test_content = b"already-archived-content"
    b64_content = base64.b64encode(test_content).decode("utf-8")

    with patch("urllib.request.urlopen") as mock_urlopen:
        mock_get_resp = MagicMock(status=200)
        mock_get_resp.read.return_value = json.dumps({
            "sha": "blob-sha-123",
            "content": b64_content,
        }).encode("utf-8")
        mock_get_resp.__enter__.return_value = mock_get_resp

        mock_urlopen.return_value = mock_get_resp

        # Pre-check returns matching content -> skips PUT entirely!
        ok = mgr.commit_file_to_archive("raw/2026/11/02/existing.json.gz", test_content, "commit msg")
        assert ok is True
        assert mock_urlopen.call_count == 1


def test_archive_manager_cumulative_manifest_merging(tmp_path):
    """
    Proves Critical Issue C: Multiple collections on the same trading day
    accumulate verifiedArchiveFiles and cycles rather than erasing earlier runs.
    """
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)

    trading_date = "2026-11-02"

    # Cycle 1: Morning collection
    c1_payload = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T04:30:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "totalBars": 0,
        "totalSnapshots": 100,
        "totalIndices": 18,
        "payloadSha256": "hash-c1",
        "verifiedArchiveFiles": ["raw/2026/11/02/snapshot_043000Z.json.gz"],
    }
    manifest_rel = mgr.commit_daily_manifest(trading_date, c1_payload)

    # Read back cycle 1 manifest
    m1_bytes, _ = mgr.read_remote_file(manifest_rel)
    m1 = json.loads(m1_bytes.decode("utf-8"))
    assert m1["verifiedArchiveFiles"] == ["raw/2026/11/02/snapshot_043000Z.json.gz"]
    assert len(m1.get("cycles", [])) == 1  # 1st cycle is represented in cycle ledger

    # Cycle 2: Afternoon collection on same trading day
    c2_payload = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T09:30:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "totalBars": 50,
        "totalSnapshots": 100,
        "totalIndices": 18,
        "payloadSha256": "hash-c2",
        "verifiedArchiveFiles": ["raw/2026/11/02/eod_reconciled_093000Z.json.gz"],
    }
    mgr.commit_daily_manifest(trading_date, c2_payload)

    # Read back merged manifest
    m2_bytes, _ = mgr.read_remote_file(manifest_rel)
    m2 = json.loads(m2_bytes.decode("utf-8"))

    # Both archive files must be listed!
    assert "raw/2026/11/02/snapshot_043000Z.json.gz" in m2["verifiedArchiveFiles"]
    assert "raw/2026/11/02/eod_reconciled_093000Z.json.gz" in m2["verifiedArchiveFiles"]
    assert len(m2["verifiedArchiveFiles"]) == 2
    assert len(m2.get("cycles", [])) == 2  # Both cycles 1 and 2 preserved in history


def test_raw_archive_object_immutability_rejects_content_change():
    """
    Proves Item 1: Raw archive objects under raw/ are strictly immutable.
    Attempting to overwrite an existing path with differing content must raise ArchiveCommitError.
    """
    mgr = DurableArchiveManager(token="test-token", repo_name="test/repo", require_remote=True)
    rel_path = "raw/2026/11/02/test_snapshot.json.gz"

    content_v1 = b"original-raw-content"
    content_v2 = b"different-modified-content"

    with patch.object(mgr, "read_remote_file") as mock_read:
        # File already exists with content_v1
        mock_read.return_value = (content_v1, "sha-v1")

        # Attempt to write content_v2 must raise ArchiveCommitError
        with pytest.raises(ArchiveCommitError) as exc_info:
            mgr.commit_file_to_archive(rel_path, content_v2, "attempted overwrite")
        assert "Immutability violation" in str(exc_info.value)
        assert "strictly immutable" in str(exc_info.value)


def test_corrupt_manifest_fails_closed_and_preserves_backup(tmp_path):
    """
    Proves Item 1: Unreadable or corrupt manifests must fail closed, preserve a backup
    of the corrupt payload for recovery, and never overwrite the manifest with incomplete state.
    """
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    manifest_rel = f"manifests/{trading_date}.json"

    # Write corrupt unparseable JSON to existing manifest location
    full_manifest_path = os.path.join(local_dir, manifest_rel)
    os.makedirs(os.path.dirname(full_manifest_path), exist_ok=True)
    corrupt_bytes = b'{"manifestVersion": "1.0.0", "corrupt_truncated_json": '
    with open(full_manifest_path, "wb") as f:
        f.write(corrupt_bytes)

    # Attempting to commit a new manifest must fail closed
    new_payload = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T10:00:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "totalBars": 10,
        "totalSnapshots": 100,
        "totalIndices": 18,
        "payloadSha256": "hash-new",
        "verifiedArchiveFiles": ["raw/2026/11/02/new_data.json.gz"],
    }

    with pytest.raises(ArchiveCommitError) as exc_info:
        mgr.commit_daily_manifest(trading_date, new_payload)

    assert "Corrupt or unreadable existing manifest" in str(exc_info.value)

    # Verify corrupt file was preserved (not overwritten by incomplete new_payload)
    with open(full_manifest_path, "rb") as f:
        assert f.read() == corrupt_bytes

    # Verify a corrupted backup copy was saved in manifests/ directory
    manifests_dir = os.path.join(local_dir, "manifests")
    files = os.listdir(manifests_dir)
    corrupted_backups = [f for f in files if f.startswith(f"corrupted_{trading_date}")]
    assert len(corrupted_backups) >= 1


def test_corrupt_manifest_attempts_remote_backup_when_token_available(tmp_path):
    mgr = DurableArchiveManager(
        token="test-token",
        repo_name="test/repo",
        local_archive_dir=str(tmp_path / "archive"),
        require_remote=True,
    )
    trading_date = "2026-11-02"
    corrupt_bytes = b'{"corrupt": invalid_json'

    with patch.object(mgr, "read_remote_file", return_value=(corrupt_bytes, "sha123")):
        with patch.object(mgr, "commit_file_to_archive") as mock_commit:
            with pytest.raises(ArchiveCommitError):
                mgr.commit_daily_manifest(trading_date, {"verifiedArchiveFiles": []})
            mock_commit.assert_called_once()
            call_kwargs = mock_commit.call_args[1]
            assert "corrupted_2026-11-02" in call_kwargs["rel_path"]
            assert call_kwargs["content_bytes"] == corrupt_bytes


def _make_contents_get_response(content_bytes: bytes, sha: str):
    resp = MagicMock(status=200)
    resp.__enter__.return_value = resp
    resp.read.return_value = json.dumps({
        "sha": sha,
        "size": len(content_bytes),
        "content": base64.encodebytes(content_bytes).decode("ascii"),
    }).encode("utf-8")
    return resp


def _make_put_response(sha: str, status: int = 200):
    resp = MagicMock(status=status)
    resp.__enter__.return_value = resp
    resp.read.return_value = json.dumps({"content": {"sha": sha}}).encode("utf-8")
    return resp


def test_manifest_cas_uses_same_read_sha_and_retries_on_409_conflict(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", local_archive_dir=local_dir, require_remote=True)
    trading_date = "2026-11-02"
    rel_path = f"manifests/{trading_date}.json"

    m_v1 = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T04:00:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "verifiedArchiveFiles": ["raw/2026/11/02/a.raw.gz"],
        "cycles": [{"cycleId": "c-1", "cycleSha256": "s-1", "files": ["raw/2026/11/02/a.raw.gz"]}],
    }
    m_v2 = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T05:00:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "verifiedArchiveFiles": ["raw/2026/11/02/a.raw.gz", "raw/2026/11/02/b.raw.gz"],
        "cycles": [
            {"cycleId": "c-1", "cycleSha256": "s-1", "files": ["raw/2026/11/02/a.raw.gz"]},
            {"cycleId": "c-2", "cycleSha256": "s-2", "files": ["raw/2026/11/02/b.raw.gz"]},
        ],
    }
    v1_bytes = json.dumps(m_v1, indent=2, sort_keys=True).encode("utf-8")
    v2_bytes = json.dumps(m_v2, indent=2, sort_keys=True).encode("utf-8")

    # Track remote calls: GET(v1) -> PUT(sha-1 -> 409) -> GET(v2) -> PUT(sha-2 -> 200) -> readback GET(v3)
    put_payloads = []

    def fake_urlopen(req, timeout=15):
        if req.get_method() == "GET":
            if len(put_payloads) == 0:
                return _make_contents_get_response(v1_bytes, "sha-1")
            if len(put_payloads) == 1:
                return _make_contents_get_response(v2_bytes, "sha-2")
            last_content = base64.b64decode(put_payloads[-1]["content"])
            return _make_contents_get_response(last_content, "sha-3")
        body = json.loads(req.data.decode("utf-8"))
        put_payloads.append(body)
        if len(put_payloads) == 1:
            raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)
        return _make_put_response("sha-3")

    caller_payload = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T05:05:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "cycleId": "c-3",
        "verifiedArchiveFiles": ["raw/2026/11/02/c.raw.gz"],
    }
    caller_snapshot = json.loads(json.dumps(caller_payload))

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        result_path = mgr.commit_daily_manifest(trading_date, caller_payload)

    assert result_path == rel_path
    # Same read SHA used on each PUT attempt (no fresh re-read overwrite!)
    assert [p["sha"] for p in put_payloads] == ["sha-1", "sha-2"]
    final_manifest = json.loads(base64.b64decode(put_payloads[-1]["content"]).decode("utf-8"))
    assert final_manifest["verifiedArchiveFiles"] == [
        "raw/2026/11/02/a.raw.gz",
        "raw/2026/11/02/b.raw.gz",
        "raw/2026/11/02/c.raw.gz",
    ]
    assert [c["cycleId"] for c in final_manifest["cycles"]] == ["c-1", "c-2", "c-3"]
    # Caller dict was never mutated during retry
    assert caller_payload == caller_snapshot
    # Local mirror persisted after verified remote commit
    local_manifest = json.loads((tmp_path / "archive" / rel_path).read_text(encoding="utf-8"))
    assert local_manifest == final_manifest


def test_manifest_cas_concurrent_create_422_retries_and_merges(tmp_path):
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", local_archive_dir=str(tmp_path), require_remote=True)
    trading_date = "2026-11-02"
    peer_manifest = {
        "manifestVersion": "1.0.0",
        "generatedAtUtc": "2026-11-02T04:00:00Z",
        "tradingDate": trading_date,
        "source": "psx-dps",
        "verifiedArchiveFiles": ["raw/2026/11/02/peer.raw.gz"],
        "cycles": [{"cycleId": "peer-1", "cycleSha256": "p-1", "files": ["raw/2026/11/02/peer.raw.gz"]}],
    }
    peer_bytes = json.dumps(peer_manifest, indent=2, sort_keys=True).encode("utf-8")
    puts = []

    def fake_urlopen(req, timeout=15):
        if req.get_method() == "GET":
            if len(puts) == 0:
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
            if len(puts) == 1:
                return _make_contents_get_response(peer_bytes, "sha-peer")
            return _make_contents_get_response(base64.b64decode(puts[-1]["content"]), "sha-merged")
        body = json.loads(req.data.decode("utf-8"))
        puts.append(body)
        if len(puts) == 1:
            assert "sha" not in body
            err_fp = MagicMock()
            err_fp.read.return_value = b'{"message":"Invalid request.\\n\\n\\"sha\\" wasn\'t supplied."}'
            raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", {}, err_fp)
        assert body["sha"] == "sha-peer"
        return _make_put_response("sha-merged")

    with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
        mgr.commit_daily_manifest(trading_date, {
            "cycleId": "mine-1",
            "verifiedArchiveFiles": ["raw/2026/11/02/mine.raw.gz"],
        })

    merged = json.loads(base64.b64decode(puts[-1]["content"]).decode("utf-8"))
    assert merged["verifiedArchiveFiles"] == ["raw/2026/11/02/mine.raw.gz", "raw/2026/11/02/peer.raw.gz"]
    assert [c["cycleId"] for c in merged["cycles"]] == ["peer-1", "mine-1"]


def test_manifest_cas_retry_exhaustion_fails_closed_without_local_overwrite(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", local_archive_dir=local_dir, require_remote=True)
    trading_date = "2026-11-02"
    local_manifest_path = tmp_path / "archive" / "manifests" / f"{trading_date}.json"
    local_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    sentinel = b'{"sentinel": true}'
    local_manifest_path.write_bytes(sentinel)

    existing = json.dumps({"verifiedArchiveFiles": ["raw/2026/11/02/a.raw.gz"], "cycles": []}).encode("utf-8")

    def fake_urlopen(req, timeout=15):
        if req.get_method() == "GET":
            return _make_contents_get_response(existing, "sha-1")
        raise urllib.error.HTTPError(req.full_url, 409, "Conflict", {}, None)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        with pytest.raises(ArchiveCommitError, match="retry limit exhausted"):
            mgr.commit_daily_manifest(
                trading_date,
                {"verifiedArchiveFiles": ["raw/2026/11/02/b.raw.gz"]},
                max_retries=2,
            )

    # Failed remote CAS must NOT touch the local manifest mirror
    assert local_manifest_path.read_bytes() == sentinel


@pytest.mark.parametrize("existing_bytes", [b"", b"   \n\t  "])
def test_manifest_empty_existing_bytes_fails_closed_and_preserves_forensic_backup(tmp_path, existing_bytes):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    manifest_path = tmp_path / "archive" / "manifests" / f"{trading_date}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(existing_bytes)

    with pytest.raises(ArchiveCommitError, match="empty"):
        mgr.commit_daily_manifest(trading_date, {"verifiedArchiveFiles": ["raw/2026/11/02/new.raw.gz"]})

    assert manifest_path.read_bytes() == existing_bytes
    backups = [p for p in (tmp_path / "archive" / "manifests").iterdir() if p.name.startswith(f"corrupted_{trading_date}_")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == existing_bytes


@pytest.mark.parametrize(
    "bad_manifest",
    [
        {"verifiedArchiveFiles": [], "cycles": "corrupt"},
        {"verifiedArchiveFiles": [], "cycles": {}},
        {"verifiedArchiveFiles": [], "cycles": None},
        {"verifiedArchiveFiles": [], "cycles": [123]},
        {"verifiedArchiveFiles": [], "cycles": [{"files": "not-a-list"}]},
        {"verifiedArchiveFiles": [], "cycles": [{"cycleId": ""}]},
        {"verifiedArchiveFiles": [], "cycles": [{"cycleSha256": 99}]},
        {"cycles": []},
        {"verifiedArchiveFiles": "not-a-list", "cycles": []},
        {"verifiedArchiveFiles": ["raw/ok.raw.gz", ""], "cycles": []},
        {},
    ],
)
def test_manifest_malformed_schema_fails_closed_and_preserves_backup(tmp_path, bad_manifest):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    manifest_path = tmp_path / "archive" / "manifests" / f"{trading_date}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(bad_manifest).encode("utf-8")
    manifest_path.write_bytes(raw)

    with pytest.raises(ArchiveCommitError, match="Corrupt or unreadable existing manifest"):
        mgr.commit_daily_manifest(trading_date, {"verifiedArchiveFiles": ["raw/2026/11/02/new.raw.gz"]})

    assert manifest_path.read_bytes() == raw
    backups = [p for p in (tmp_path / "archive" / "manifests").iterdir() if p.name.startswith(f"corrupted_{trading_date}_")]
    assert len(backups) == 1
    assert backups[0].read_bytes() == raw


def test_manifest_empty_and_legacy_cycles_are_valid(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    manifest_path = tmp_path / "archive" / "manifests" / f"{trading_date}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    # Empty cycles list is valid
    manifest_path.write_text(json.dumps({"verifiedArchiveFiles": [], "cycles": []}), encoding="utf-8")
    rel = mgr.commit_daily_manifest(trading_date, {
        "cycleId": "c-empty-next",
        "verifiedArchiveFiles": ["raw/2026/11/02/f1.raw.gz"],
    })
    m1 = json.loads(mgr.read_remote_file(rel)[0].decode("utf-8"))
    assert len(m1["cycles"]) == 1
    assert m1["cycles"][0]["cycleId"] == "c-empty-next"
    assert len(m1["cycles"][0]["cycleSha256"]) == 64

    # Legacy cycle without cycleId/cycleSha256 is preserved intact
    legacy_cycle = {
        "generatedAtUtc": "2026-11-02T03:00:00Z",
        "source": "psx-dps",
        "files": ["raw/2026/11/02/legacy.raw.gz"],
        "totalBars": 0,
        "totalSnapshots": 10,
        "totalIndices": 2,
        "payloadSha256": "legacy-hash",
    }
    manifest_path.write_text(
        json.dumps({"verifiedArchiveFiles": ["raw/2026/11/02/legacy.raw.gz"], "cycles": [legacy_cycle]}),
        encoding="utf-8",
    )
    mgr.commit_daily_manifest(trading_date, {
        "cycleId": "c-after-legacy",
        "verifiedArchiveFiles": ["raw/2026/11/02/new.raw.gz"],
    })
    m2 = json.loads(mgr.read_remote_file(rel)[0].decode("utf-8"))
    assert m2["cycles"][0] == legacy_cycle
    assert m2["cycles"][1]["cycleId"] == "c-after-legacy"
    assert m2["verifiedArchiveFiles"] == ["raw/2026/11/02/legacy.raw.gz", "raw/2026/11/02/new.raw.gz"]


def test_manifest_per_cycle_hashes_idempotency_and_no_invented_refs(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    f1 = "raw/2026/11/02/f1.raw.gz"
    h1 = "a" * 64

    payload = {
        "cycleId": "run-001",
        "generatedAtUtc": "2026-11-02T04:00:00Z",
        "source": "psx-dps",
        "verifiedArchiveFiles": [f1],
        "fileHashes": {f1: h1},
        "fileMetadata": {f1: {"raw_sha256": h1, "semantic_sha256": "b" * 64, "compressed_sha256": "c" * 64}},
    }
    rel = mgr.commit_daily_manifest(trading_date, payload)
    # Repeating exact same cycleId + payload is idempotent
    mgr.commit_daily_manifest(trading_date, payload)
    m = json.loads(mgr.read_remote_file(rel)[0].decode("utf-8"))
    assert len(m["cycles"]) == 1
    assert m["cycles"][0]["cycleId"] == "run-001"
    assert m["cycles"][0]["fileHashes"] == {f1: h1}
    assert m["fileHashes"] == {f1: h1}
    assert m["fileMetadata"][f1]["compressed_sha256"] == "c" * 64

    # Same cycleId with different payload fails closed
    with pytest.raises(ArchiveCommitError, match="Cycle ID conflict"):
        mgr.commit_daily_manifest(trading_date, {
            **payload,
            "totalSnapshots": 999,
        })

    # Conflicting hash for same file fails closed
    with pytest.raises(ArchiveCommitError, match="fileHashes conflict"):
        mgr.commit_daily_manifest(trading_date, {
            "cycleId": "run-002",
            "verifiedArchiveFiles": [f1],
            "fileHashes": {f1: "d" * 64},
        })

    # Rejects invented/unlisted file hash refs
    with pytest.raises(ArchiveCommitError, match="not in verifiedArchiveFiles"):
        mgr.commit_daily_manifest(trading_date, {
            "cycleId": "run-003",
            "verifiedArchiveFiles": [f1],
            "fileHashes": {"raw/2026/11/02/unlisted.raw.gz": "e" * 64},
        })


def test_corrupt_backup_paths_unique_within_same_second(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    manifest_path = tmp_path / "archive" / "manifests" / f"{trading_date}.json"
    manifest_path.parent.mkdir(parents=True, exist_ok=True)

    with patch("collector.archive.datetime") as mock_dt:
        mock_dt.now.return_value.strftime.return_value = "20261102T040000000000Z"
        mock_dt.now.return_value = mock_dt.now.return_value

        manifest_path.write_bytes(b"{corrupt-1")
        with pytest.raises(ArchiveCommitError):
            mgr.commit_daily_manifest(trading_date, {"verifiedArchiveFiles": []})

        manifest_path.write_bytes(b"{corrupt-2")
        with pytest.raises(ArchiveCommitError):
            mgr.commit_daily_manifest(trading_date, {"verifiedArchiveFiles": []})

    backups = sorted(p.name for p in (tmp_path / "archive" / "manifests").iterdir() if p.name.startswith("corrupted_"))
    assert len(backups) == 2
    assert backups[0] != backups[1]


def test_immutable_raw_concurrent_create_409_checks_existing_content():
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", require_remote=True)
    rel_path = "raw/2026/11/02/snap.json.gz"
    content_a = b"immutable-a"
    content_b = b"immutable-b"

    def run_race(remote_bytes):
        state = {"put_seen": False}

        def fake_urlopen(req, timeout=15):
            if req.get_method() == "GET":
                if not state["put_seen"]:
                    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
                return _make_contents_get_response(remote_bytes, "sha-race")
            state["put_seen"] = True
            err_fp = MagicMock()
            err_fp.read.return_value = b'{"message":"sha wasn\'t supplied"}'
            raise urllib.error.HTTPError(req.full_url, 422, "Unprocessable Entity", {}, err_fp)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
            return mgr.commit_file_to_archive(rel_path, content_a, "concurrent raw write")

    assert run_race(content_a) is True
    with pytest.raises(ArchiveCommitError, match="Immutability violation"):
        run_race(content_b)


def test_remote_read_omitted_large_file_content_fails_closed():
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", require_remote=True)
    resp = MagicMock(status=200)
    resp.__enter__.return_value = resp
    resp.read.return_value = json.dumps({"sha": "sha-big", "size": 2000000, "content": ""}).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=resp):
        with pytest.raises(ArchiveCommitError, match="omitted content"):
            mgr.read_remote_file("manifests/2026-11-02.json")


@pytest.mark.parametrize("bad_payload", [{"sha": "sha-1", "content": None}, {"sha": "sha-1"}])
def test_remote_read_missing_or_null_content_fails_closed(bad_payload):
    mgr = DurableArchiveManager(token="tok", repo_name="test/repo", require_remote=True)
    resp = MagicMock(status=200)
    resp.__enter__.return_value = resp
    resp.read.return_value = json.dumps(bad_payload).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=resp):
        with pytest.raises(ArchiveCommitError, match="Missing or non-string content"):
            mgr.read_remote_file("manifests/2026-11-02.json")


def test_manifest_null_file_hashes_and_metadata_do_not_brick_next_commit(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    f1 = "raw/2026/11/02/f1.raw.gz"
    f2 = "raw/2026/11/02/f2.raw.gz"

    rel = mgr.commit_daily_manifest(trading_date, {
        "cycleId": "c-null-1",
        "verifiedArchiveFiles": [f1],
        "fileHashes": None,
        "fileMetadata": None,
    })
    m1 = json.loads(mgr.read_remote_file(rel)[0].decode("utf-8"))
    assert "fileHashes" not in m1
    assert "fileMetadata" not in m1

    mgr.commit_daily_manifest(trading_date, {
        "cycleId": "c-null-2",
        "verifiedArchiveFiles": [f2],
        "fileHashes": None,
        "fileMetadata": None,
    })
    m2 = json.loads(mgr.read_remote_file(rel)[0].decode("utf-8"))
    assert "fileHashes" not in m2
    assert "fileMetadata" not in m2
    assert [c["cycleId"] for c in m2["cycles"]] == ["c-null-1", "c-null-2"]


def test_manifest_conflicting_file_metadata_fails_closed(tmp_path):
    local_dir = str(tmp_path / "archive")
    mgr = DurableArchiveManager(token=None, local_archive_dir=local_dir, require_remote=False)
    trading_date = "2026-11-02"
    f1 = "raw/2026/11/02/f1.raw.gz"

    mgr.commit_daily_manifest(trading_date, {
        "cycleId": "meta-1",
        "verifiedArchiveFiles": [f1],
        "fileMetadata": {f1: {"raw_sha256": "a" * 64, "compressed_sha256": "b" * 64}},
    })
    with pytest.raises(ArchiveCommitError, match="fileMetadata conflict"):
        mgr.commit_daily_manifest(trading_date, {
            "cycleId": "meta-2",
            "verifiedArchiveFiles": [f1],
            "fileMetadata": {f1: {"raw_sha256": "c" * 64, "compressed_sha256": "b" * 64}},
        })


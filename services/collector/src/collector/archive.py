"""
Durable Market Data Archival Engine.
Persists immutable compressed responses and integrity manifests
into the private GitHub archive repository (MahadImran/psx-research-data).
Includes automatic readback verification and idempotent recovery.
Fails closed: never accepts ephemeral local storage as proof of durable archive in CI/production.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import base64
import fcntl
import gzip
import hashlib
from io import BytesIO
import json
import logging
import os
import tempfile
import time
import urllib.request
import urllib.error
import zlib
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .adapters.base import PSXSourceAdapter

logger = logging.getLogger(__name__)


class ArchiveCommitError(Exception):
    """Raised when committing to or verifying from remote archive fails."""
    pass


class ArchiveConflictError(ArchiveCommitError):
    """Raised when a compare-and-set archive write hits a concurrent update conflict."""
    pass


class ArchiveCredentialsError(Exception):
    """Raised when DATA_REPO_TOKEN is missing in a production/CI environment."""
    pass


class DurableArchiveManager:
    def __init__(
        self,
        repo_name: str = "MahadImran/psx-research-data",
        token: Optional[str] = None,
        local_archive_dir: Optional[str] = None,
        require_remote: Optional[bool] = None,
    ):
        self.repo_name = repo_name
        self.token = token or os.environ.get("DATA_REPO_TOKEN")
        self.local_archive_dir = local_archive_dir or os.path.expanduser("~/.psx_local_archive")
        self.require_remote = (
            require_remote
            if require_remote is not None
            else bool(os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI") or os.environ.get("REQUIRE_REMOTE_ARCHIVE"))
        )

    @staticmethod
    def compute_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _get_headers(self) -> Dict[str, str]:
        if not self.token:
            raise ArchiveCredentialsError("DATA_REPO_TOKEN is required to communicate with archive repository.")
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "PSXResearchLabCollector/1.0",
        }

    def verify_private_repo_access(self) -> None:
        """Verify private archive identity and Contents access before migration."""
        url = f"https://api.github.com/repos/{self.repo_name}"
        headers = self._get_headers()
        authorization = headers.pop("Authorization")
        req = urllib.request.Request(url, headers=headers)
        req.add_unredirected_header("Authorization", authorization)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read(64 * 1024))
        except (OSError, ValueError) as err:
            raise ArchiveCredentialsError("Could not verify private archive repository") from err
        if (
            not isinstance(data, dict)
            or data.get("private") is not True
            or str(data.get("full_name", "")).casefold() != self.repo_name.casefold()
        ):
            raise ArchiveCredentialsError("Private archive repository identity was not verified")

        # Repository metadata can be readable even when the token lacks Contents access.
        # Inspect the directory response status without reading or logging the listing.
        req = urllib.request.Request(f"{url}/contents/manifests", headers=headers)
        req.add_unredirected_header("Authorization", authorization)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200 and resp.geturl() == req.full_url:
                    return
        except OSError as err:
            raise ArchiveCredentialsError("Private archive manifests directory is not readable") from err
        raise ArchiveCredentialsError("Private archive manifests directory is not readable")

    def stage_locally(
        self,
        source: str,
        endpoint: str,
        trading_date: str,
        data: Any,
        *,
        raw_bytes: Optional[bytes] = None,
        semantic_sha256: Optional[str] = None,
        metadata: Optional[Dict[str, Optional[str]]] = None,
    ) -> Tuple[str, bytes, str, int]:
        """Stage gzip and return (path, gzip bytes, uncompressed SHA-256, uncompressed size).

        Exact bodies use content-addressed .raw.gz paths. Without source bytes,
        keep the legacy parsed JSON format and report no raw digest in metadata.
        Pass a metadata dict to collect the three digests for the caller's manifest.
        """
        if raw_bytes is None:
            payload = json.dumps(data, indent=2, sort_keys=True, default=str).encode("utf-8")
        else:
            payload = raw_bytes
        sha256_hash = self.compute_sha256(payload)
        compressed = gzip.compress(payload, compresslevel=9, mtime=0)

        parts = trading_date.split("-")
        year, month, day = (parts[0], parts[1], parts[2]) if len(parts) == 3 else ("2026", "11", "02")
        safe_endpoint = endpoint.replace("/", "_")
        if raw_bytes is None:
            timestamp_slug = datetime.now(timezone.utc).strftime("%H%M%SZ")
            filename = f"{source}_{safe_endpoint}_{timestamp_slug}_{sha256_hash[:8]}.json.gz"
        else:
            filename = f"{source}_{safe_endpoint}_{sha256_hash}.raw.gz"
        rel_path = f"raw/{year}/{month}/{day}/{filename}"

        # Publish the staged file atomically for local readers and retries.
        full_local = os.path.join(self.local_archive_dir, rel_path)
        directory = os.path.dirname(full_local)
        os.makedirs(directory, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as staged:
            try:
                staged.write(compressed)
                staged.close()
                os.replace(staged.name, full_local)
            finally:
                if os.path.exists(staged.name):
                    os.unlink(staged.name)

        if metadata is not None:
            if semantic_sha256 is None:
                semantic_sha256 = PSXSourceAdapter.compute_sha256(data)
            metadata.update(
                raw_sha256=sha256_hash if raw_bytes is not None else None,
                semantic_sha256=semantic_sha256,
                compressed_sha256=self.compute_sha256(compressed),
            )

        return rel_path, compressed, sha256_hash, len(payload)

    def _verify_exact_raw(
        self, rel_path: str, compressed: bytes, max_raw_bytes: Optional[int] = None,
    ) -> None:
        if not rel_path.startswith("raw/") or not rel_path.endswith(".raw.gz"):
            return
        expected_sha256 = rel_path.removesuffix(".raw.gz").rsplit("_", 1)[-1]
        try:
            if not compressed:
                raise EOFError("missing gzip member")
            if max_raw_bytes is None:
                raw_bytes = gzip.decompress(compressed)
            else:
                with gzip.GzipFile(fileobj=BytesIO(compressed)) as raw:
                    raw_bytes = raw.read(max_raw_bytes + 1)
                if len(raw_bytes) > max_raw_bytes:
                    raise ArchiveCommitError("Archive object exceeds the uncompressed size cap")
        except (OSError, EOFError, zlib.error) as e:
            raise ArchiveCommitError(f"Invalid gzip for exact raw archive object {rel_path}") from e
        if self.compute_sha256(raw_bytes) != expected_sha256:
            raise ArchiveCommitError(f"Exact raw SHA-256 mismatch for {rel_path}")

    @staticmethod
    def _is_immutable_path(rel_path: str) -> bool:
        return rel_path.startswith("raw/") or rel_path.startswith("manifests/corrupted_")

    @staticmethod
    def _canonical_sha256(obj: Any) -> str:
        encoded = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _atomic_write_local(full_path: str, content_bytes: bytes) -> None:
        directory = os.path.dirname(full_path)
        os.makedirs(directory, exist_ok=True)
        temp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as staged:
                temp_path = staged.name
                staged.write(content_bytes)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(temp_path, full_path)
            temp_path = None
        finally:
            if temp_path and os.path.exists(temp_path):
                os.unlink(temp_path)

    @contextmanager
    def _local_lock(self, rel_path: str) -> Iterator[None]:
        locks_dir = os.path.join(self.local_archive_dir, ".locks")
        os.makedirs(locks_dir, exist_ok=True)
        lock_name = f"{self.compute_sha256(rel_path.encode('utf-8'))[:16]}.lock"
        lock_path = os.path.join(locks_dir, lock_name)
        with open(lock_path, "a+") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _validate_file_list(files: Any, label: str) -> List[str]:
        if not isinstance(files, list):
            raise ValueError(f"{label} must be a list of non-empty string paths")
        validated: List[str] = []
        for item in files:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"{label} contains invalid path entry: {item!r}")
            validated.append(item)
        return sorted(set(validated))

    @staticmethod
    def _validate_file_hashes_map(raw_map: Any, label: str) -> Dict[str, str]:
        if not isinstance(raw_map, dict):
            raise ValueError(f"{label} must be a dictionary mapping archive paths to hashes")
        validated: Dict[str, str] = {}
        for key, value in raw_map.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"{label} contains invalid file path key: {key!r}")
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{label} contains invalid hash for {key!r}: {value!r}")
            validated[key] = value
        return dict(sorted(validated.items()))

    @staticmethod
    def _validate_file_metadata_map(raw_map: Any, label: str) -> Dict[str, Dict[str, Any]]:
        if not isinstance(raw_map, dict):
            raise ValueError(f"{label} must be a dictionary mapping archive paths to metadata dicts")
        validated: Dict[str, Dict[str, Any]] = {}
        for key, value in raw_map.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"{label} contains invalid file path key: {key!r}")
            if not isinstance(value, dict):
                raise ValueError(f"{label} contains non-dict metadata for {key!r}")
            validated[key] = dict(value)
        return dict(sorted(validated.items()))

    def _validate_existing_manifest(self, existing_bytes: bytes) -> Dict[str, Any]:
        if not existing_bytes or not existing_bytes.strip():
            raise ValueError("Existing manifest is empty")
        existing_manifest = json.loads(existing_bytes.decode("utf-8"))
        if not isinstance(existing_manifest, dict):
            raise ValueError("Existing manifest content is not a valid JSON dictionary")
        if "verifiedArchiveFiles" not in existing_manifest:
            raise ValueError("Existing manifest is missing verifiedArchiveFiles")
        existing_manifest["verifiedArchiveFiles"] = self._validate_file_list(
            existing_manifest["verifiedArchiveFiles"],
            "Existing manifest verifiedArchiveFiles",
        )
        if "cycles" in existing_manifest:
            existing_cycles = existing_manifest["cycles"]
            if not isinstance(existing_cycles, list):
                raise ValueError("Existing manifest has invalid cycles structure")
            for idx, cycle in enumerate(existing_cycles):
                if not isinstance(cycle, dict):
                    raise ValueError(f"Existing manifest cycle entry at index {idx} is not a dictionary")
                if "files" in cycle:
                    self._validate_file_list(cycle["files"], f"Existing manifest cycle[{idx}].files")
                if "cycleId" in cycle and (not isinstance(cycle["cycleId"], str) or not cycle["cycleId"].strip()):
                    raise ValueError(f"Existing manifest cycle[{idx}] has invalid cycleId")
                if "cycleSha256" in cycle and (
                    not isinstance(cycle["cycleSha256"], str) or not cycle["cycleSha256"].strip()
                ):
                    raise ValueError(f"Existing manifest cycle[{idx}] has invalid cycleSha256")
                if "fileHashes" in cycle:
                    self._validate_file_hashes_map(cycle["fileHashes"], f"Existing manifest cycle[{idx}].fileHashes")
                if "fileMetadata" in cycle:
                    self._validate_file_metadata_map(
                        cycle["fileMetadata"],
                        f"Existing manifest cycle[{idx}].fileMetadata",
                    )
        if "fileHashes" in existing_manifest:
            existing_manifest["fileHashes"] = self._validate_file_hashes_map(
                existing_manifest["fileHashes"],
                "Existing manifest fileHashes",
            )
        if "fileMetadata" in existing_manifest:
            existing_manifest["fileMetadata"] = self._validate_file_metadata_map(
                existing_manifest["fileMetadata"],
                "Existing manifest fileMetadata",
            )
        return existing_manifest

    def _build_new_cycle(self, manifest_data: Dict[str, Any], new_files: List[str]) -> Dict[str, Any]:
        allowed_files = set(new_files)
        explicit_id = manifest_data.get("cycleId")
        if explicit_id is None:
            explicit_id = manifest_data.get("collectorRunId")
        if explicit_id is not None and (not isinstance(explicit_id, str) or not explicit_id.strip()):
            raise ValueError(f"Invalid cycleId/collectorRunId: {explicit_id!r}")

        cycle_core: Dict[str, Any] = {
            "generatedAtUtc": manifest_data.get("generatedAtUtc"),
            "source": manifest_data.get("source"),
            "files": list(new_files),
            "totalBars": manifest_data.get("totalBars", 0),
            "totalSnapshots": manifest_data.get("totalSnapshots", 0),
            "totalIndices": manifest_data.get("totalIndices", 0),
            "payloadSha256": manifest_data.get("payloadSha256"),
        }
        if explicit_id is not None:
            cycle_core["cycleId"] = explicit_id

        if "fileHashes" in manifest_data and manifest_data["fileHashes"] is not None:
            file_hashes = self._validate_file_hashes_map(manifest_data["fileHashes"], "Incoming fileHashes")
            extra_keys = sorted(set(file_hashes.keys()) - allowed_files)
            if extra_keys:
                raise ValueError(f"Incoming fileHashes references files not in verifiedArchiveFiles: {extra_keys}")
            cycle_core["fileHashes"] = file_hashes

        if "fileMetadata" in manifest_data and manifest_data["fileMetadata"] is not None:
            file_metadata = self._validate_file_metadata_map(manifest_data["fileMetadata"], "Incoming fileMetadata")
            extra_keys = sorted(set(file_metadata.keys()) - allowed_files)
            if extra_keys:
                raise ValueError(f"Incoming fileMetadata references files not in verifiedArchiveFiles: {extra_keys}")
            cycle_core["fileMetadata"] = file_metadata

        cycle_sha256 = self._canonical_sha256(cycle_core)
        cycle_id = explicit_id if explicit_id is not None else f"cycle-{cycle_sha256[:16]}"
        return {
            **cycle_core,
            "cycleId": cycle_id,
            "cycleSha256": cycle_sha256,
        }

    def matches_cycle_digest(self, cycle: Dict[str, Any]) -> bool:
        """Validate a stored cycle with either an explicit or derived cycle ID."""
        files = cycle.get("files", [])
        expected = cycle.get("cycleSha256")
        explicit = self._build_new_cycle(cycle, files)
        if explicit["cycleSha256"] == expected and explicit["cycleId"] == cycle.get("cycleId"):
            return True
        without_id = {key: value for key, value in cycle.items() if key != "cycleId"}
        derived = self._build_new_cycle(without_id, files)
        return derived["cycleSha256"] == expected and derived["cycleId"] == cycle.get("cycleId")

    def _preserve_corrupt_manifest(
        self,
        rel_path: str,
        trading_date: str,
        existing_bytes: bytes,
        reason: Exception,
    ) -> None:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        digest = self.compute_sha256(existing_bytes)[:12]
        corrupt_backup = f"manifests/corrupted_{trading_date}_{ts}_{digest}.json"
        logger.error(
            "Existing manifest %s is corrupt or unreadable: %s. Preserving corrupted state to %s and failing closed.",
            rel_path,
            reason,
            corrupt_backup,
        )
        try:
            full_corrupt_local = os.path.join(self.local_archive_dir, corrupt_backup)
            self._atomic_write_local(full_corrupt_local, existing_bytes)
        except Exception as backup_err:
            logger.error("Failed to write local backup of corrupted manifest: %s", backup_err)

        if self.token or self.require_remote:
            try:
                self.commit_file_to_archive(
                    rel_path=corrupt_backup,
                    content_bytes=existing_bytes,
                    commit_message=f"alert(manifest): preserve corrupted manifest for {trading_date}",
                )
            except Exception as remote_backup_err:
                logger.error("Failed to write remote backup of corrupted manifest: %s", remote_backup_err)

        raise ArchiveCommitError(
            f"Corrupt or unreadable existing manifest at {rel_path}: {reason}. "
            f"Commit aborted to protect historical records from being discarded."
        )

    def _put_remote_file(
        self,
        rel_path: str,
        content_bytes: bytes,
        commit_message: str,
        *,
        expected_sha: Optional[str],
        expect_absent: bool,
        verify_manifest_cycle: Optional[Dict[str, Any]] = None,
        verify_manifest_files: Optional[List[str]] = None,
    ) -> Tuple[str, bytes]:
        url = f"https://api.github.com/repos/{self.repo_name}/contents/{rel_path}"
        payload: Dict[str, Any] = {
            "message": commit_message,
            "content": base64.b64encode(content_bytes).decode("utf-8"),
        }
        if not expect_absent:
            if not expected_sha:
                raise ArchiveCommitError(f"Missing expected SHA for compare-and-set update of {rel_path}")
            payload["sha"] = expected_sha

        committed_sha: Optional[str] = None
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={**self._get_headers(), "Content-Type": "application/json"},
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status not in (200, 201):
                    raise ArchiveCommitError(f"GitHub returned HTTP {resp.status} for {rel_path}")
                raw_resp = resp.read()
                if isinstance(raw_resp, (bytes, bytearray)) and raw_resp:
                    try:
                        parsed_resp = json.loads(raw_resp.decode("utf-8"))
                        if isinstance(parsed_resp, dict):
                            content_meta = parsed_resp.get("content")
                            if isinstance(content_meta, dict) and isinstance(content_meta.get("sha"), str):
                                committed_sha = content_meta["sha"]
                    except (ValueError, UnicodeDecodeError, TypeError):
                        committed_sha = None
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            err_lower = err_body.lower()
            if e.code == 409 or (
                e.code == 422
                and expect_absent
                and ("sha" in err_lower or "already exists" in err_lower or "wasn't supplied" in err_lower)
            ):
                logger.warning("CAS conflict committing %s (HTTP %s): %s", rel_path, e.code, err_body)
                raise ArchiveConflictError(f"Archive CAS conflict for {rel_path} (HTTP {e.code}): {err_body}") from e
            logger.error("Failed to commit %s to archive: HTTP %s %s", rel_path, e.code, err_body)
            raise ArchiveCommitError(f"Archive commit failed for {rel_path} (HTTP {e.code}): {err_body}") from e
        except ArchiveCommitError:
            raise
        except Exception as e:
            logger.error("Network error committing %s to archive: %s", rel_path, e)
            raise ArchiveCommitError(f"Network error committing {rel_path}: {e}") from e

        # READBACK VERIFICATION (with retries for API edge propagation)
        readback_bytes, readback_sha = self.read_remote_file(rel_path, retries=3, retry_delay=0.75)
        if readback_bytes is None:
            raise ArchiveCommitError(f"Readback verification failed: file {rel_path} not found after commit!")
        if readback_bytes != content_bytes:
            if (
                verify_manifest_cycle is not None
                and verify_manifest_files is not None
                and committed_sha is not None
                and readback_sha != committed_sha
                and (expect_absent or readback_sha != expected_sha)
            ):
                try:
                    readback_manifest = self._validate_existing_manifest(readback_bytes)
                    rb_files = set(readback_manifest.get("verifiedArchiveFiles", []))
                    rb_cycles = readback_manifest.get("cycles", [])
                    cycle_preserved = any(c == verify_manifest_cycle for c in rb_cycles)
                    rb_hashes = readback_manifest.get("fileHashes", {})
                    hashes_preserved = all(
                        rb_hashes.get(k) == v for k, v in verify_manifest_cycle.get("fileHashes", {}).items()
                    )
                    rb_metadata = readback_manifest.get("fileMetadata", {})
                    metadata_preserved = all(
                        rb_metadata.get(k) == v for k, v in verify_manifest_cycle.get("fileMetadata", {}).items()
                    )
                    if (
                        set(verify_manifest_files).issubset(rb_files)
                        and cycle_preserved
                        and hashes_preserved
                        and metadata_preserved
                    ):
                        logger.info(
                            "Manifest %s was superseded by a newer concurrent commit (%s -> %s) with our cycle preserved.",
                            rel_path,
                            committed_sha,
                            readback_sha,
                        )
                        return readback_sha or committed_sha, readback_bytes
                except Exception:
                    pass
            raise ArchiveCommitError(
                f"Readback verification hash mismatch for {rel_path}! "
                f"(size committed: {len(content_bytes)}, size read: {len(readback_bytes)})"
            )

        logger.info("Durable archive committed and verified: %s (%d bytes)", rel_path, len(content_bytes))
        return readback_sha or committed_sha or "", readback_bytes

    def read_remote_file(
        self,
        rel_path: str,
        retries: int = 0,
        retry_delay: float = 0.5,
        *,
        max_bytes: Optional[int] = None,
        max_raw_bytes: Optional[int] = None,
    ) -> Tuple[Optional[bytes], Optional[str]]:
        """
        Reads a file back from the archive repository.
        Returns: (content_bytes, file_sha) or (None, None) if not found.
        Supports bounded retries to accommodate GitHub API edge replica propagation delay.
        """
        if not self.token:
            if self.require_remote:
                raise ArchiveCredentialsError("DATA_REPO_TOKEN required to read from remote archive.")
            full_local = os.path.join(self.local_archive_dir, rel_path)
            if os.path.exists(full_local):
                with open(full_local, "rb") as f:
                    content_bytes = f.read() if max_bytes is None else f.read(max_bytes + 1)
                if max_bytes is not None and len(content_bytes) > max_bytes:
                    raise ArchiveCommitError("Archive object exceeds the stored size cap")
                self._verify_exact_raw(rel_path, content_bytes, max_raw_bytes)
                return content_bytes, "local-sha"
            return None, None

        url = f"https://api.github.com/repos/{self.repo_name}/contents/{rel_path}"
        headers = self._get_headers()
        headers["Cache-Control"] = "no-cache"
        headers["Pragma"] = "no-cache"
        authorization = headers.pop("Authorization")

        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers=headers)
                req.add_unredirected_header("Authorization", authorization)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    # Contents API JSON includes base64, line breaks and blob metadata.
                    envelope_limit = None if max_bytes is None else 2 * max_bytes + 8192
                    body = resp.read() if envelope_limit is None else resp.read(envelope_limit + 1)
                    if envelope_limit is not None and len(body) > envelope_limit:
                        raise ArchiveCommitError("Archive response exceeds the size cap")
                    data = json.loads(body.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ArchiveCommitError(f"Unexpected non-object response reading {rel_path}")
                    file_sha = data.get("sha")
                    if not isinstance(file_sha, str) or not file_sha:
                        raise ArchiveCommitError(f"Missing blob SHA in remote response for {rel_path}")
                    encoded_content = data.get("content")
                    if not isinstance(encoded_content, str):
                        raise ArchiveCommitError(
                            f"Missing or non-string content in remote response for {rel_path}"
                        )
                    reported_size = data.get("size")
                    if isinstance(reported_size, int) and reported_size > 0 and not encoded_content:
                        raise ArchiveCommitError(
                            f"Remote Contents API omitted content for {rel_path} (size={reported_size})"
                        )
                    content_bytes = base64.b64decode(encoded_content)
                    if max_bytes is not None and len(content_bytes) > max_bytes:
                        raise ArchiveCommitError("Archive object exceeds the stored size cap")
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    if attempt < retries:
                        time.sleep(retry_delay * (attempt + 1))
                        continue
                    return None, None
                raise ArchiveCommitError(f"Error reading back {rel_path} from archive (HTTP {e.code})")
            except ArchiveCommitError:
                raise
            except Exception as e:
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                raise ArchiveCommitError(f"Network error reading back {rel_path}: {e}")
            else:
                self._verify_exact_raw(rel_path, content_bytes, max_raw_bytes)
                return content_bytes, file_sha
        return None, None

    def commit_file_to_archive(self, rel_path: str, content_bytes: bytes, commit_message: str) -> bool:
        """
        Commits file to the private GitHub repository and verifies bit-for-bit readback integrity.
        Handles idempotent updates if the file already exists.
        Fails closed in CI/production if credentials are missing or commit/readback fails.
        """
        self._verify_exact_raw(rel_path, content_bytes)
        if not self.token:
            if self.require_remote:
                raise ArchiveCredentialsError(
                    f"DATA_REPO_TOKEN required in CI/production! Cannot commit {rel_path} to ephemeral storage only."
                )
            if self._is_immutable_path(rel_path):
                full_local = os.path.join(self.local_archive_dir, rel_path)
                if os.path.exists(full_local):
                    with open(full_local, "rb") as f:
                        existing_local = f.read()
                    if existing_local != content_bytes:
                        raise ArchiveCommitError(
                            f"Immutability violation: raw archive object {rel_path} already exists with differing content "
                            f"({len(existing_local)} bytes existing vs {len(content_bytes)} bytes incoming). "
                            f"Raw archive objects are strictly immutable and cannot be overwritten."
                        )
            logger.info("Local dev mode: staged %s locally without remote push", rel_path)
            return True

        # Check existing remote file for idempotency
        existing_bytes, existing_sha = self.read_remote_file(rel_path)
        if existing_bytes is not None:
            if existing_bytes == content_bytes:
                logger.info("File already durably archived with identical content: %s", rel_path)
                return True
            # Enforce immutability for raw archive objects and forensic backups
            if self._is_immutable_path(rel_path):
                raise ArchiveCommitError(
                    f"Immutability violation: raw archive object {rel_path} already exists with differing content "
                    f"({len(existing_bytes)} bytes existing vs {len(content_bytes)} bytes incoming). "
                    f"Raw archive objects are strictly immutable and cannot be overwritten."
                )
            logger.info("File exists with different content; updating: %s", rel_path)
            self._put_remote_file(
                rel_path=rel_path,
                content_bytes=content_bytes,
                commit_message=commit_message,
                expected_sha=existing_sha,
                expect_absent=False,
            )
            return True

        try:
            self._put_remote_file(
                rel_path=rel_path,
                content_bytes=content_bytes,
                commit_message=commit_message,
                expected_sha=None,
                expect_absent=True,
            )
        except ArchiveConflictError:
            if self._is_immutable_path(rel_path):
                reread_bytes, _ = self.read_remote_file(rel_path, retries=1)
                if reread_bytes == content_bytes:
                    logger.info("Immutable file created concurrently with identical content: %s", rel_path)
                    return True
                if reread_bytes is not None:
                    raise ArchiveCommitError(
                        f"Immutability violation: raw archive object {rel_path} already exists with differing content "
                        f"({len(reread_bytes)} bytes existing vs {len(content_bytes)} bytes incoming). "
                        f"Raw archive objects are strictly immutable and cannot be overwritten."
                    )
            raise
        return True

    def commit_daily_manifest(
        self,
        trading_date: str,
        manifest_data: Dict[str, Any],
        *,
        max_retries: int = 5,
        preserve_existing_summary: bool = False,
    ) -> str:
        """
        Commits daily SHA-256 integrity manifest to manifests/{trading_date}.json
        using compare-and-set against the SAME read SHA that produced the merged manifest.
        Retries concurrent conflicts by re-reading and re-merging without discarding cycles.
        Fails closed and preserves forensic backup on empty or malformed existing manifests.
        Archive-only appenders can preserve an existing observation summary and provenance.
        """
        if not isinstance(manifest_data, dict):
            raise ArchiveCommitError("Manifest payload must be a dictionary")
        if self.require_remote and not self.token:
            raise ArchiveCredentialsError(
                f"DATA_REPO_TOKEN required in CI/production! Cannot commit manifests/{trading_date}.json locally only."
            )

        try:
            new_files = self._validate_file_list(
                manifest_data.get("verifiedArchiveFiles", []),
                "Incoming verifiedArchiveFiles",
            )
            new_cycle = self._build_new_cycle(manifest_data, new_files)
        except ValueError as e:
            raise ArchiveCommitError(f"Invalid incoming manifest payload for {trading_date}: {e}") from e

        rel_path = f"manifests/{trading_date}.json"
        full_local = os.path.join(self.local_archive_dir, rel_path)
        is_remote = bool(self.token or self.require_remote)

        def _merge_with_existing(existing_bytes: bytes) -> Dict[str, Any]:
            try:
                existing_manifest = self._validate_existing_manifest(existing_bytes)
            except Exception as e:
                self._preserve_corrupt_manifest(rel_path, trading_date, existing_bytes, e)

            merged = dict(existing_manifest if preserve_existing_summary else manifest_data)
            merged["verifiedArchiveFiles"] = sorted(set(existing_manifest["verifiedArchiveFiles"] + new_files))

            existing_cycles = existing_manifest.get("cycles", [])
            matching_cycle = next(
                (c for c in existing_cycles if c.get("cycleId") == new_cycle["cycleId"]),
                None,
            )
            if matching_cycle is not None:
                if matching_cycle.get("cycleSha256") != new_cycle["cycleSha256"]:
                    raise ArchiveCommitError(
                        f"Cycle ID conflict for {new_cycle['cycleId']} in {rel_path}: "
                        f"existing cycle differs from incoming cycle."
                    )
                merged["cycles"] = list(existing_cycles)
            else:
                merged["cycles"] = list(existing_cycles) + [new_cycle]

            # Preserve cumulative per-file hashes and metadata without inventing entries
            if "fileHashes" in existing_manifest or "fileHashes" in new_cycle:
                merged_hashes = dict(existing_manifest.get("fileHashes", {}))
                for path_key, hash_val in new_cycle.get("fileHashes", {}).items():
                    if path_key in merged_hashes and merged_hashes[path_key] != hash_val:
                        raise ArchiveCommitError(
                            f"Manifest fileHashes conflict for {path_key} in {rel_path}: "
                            f"existing hash differs from incoming hash."
                        )
                    merged_hashes[path_key] = hash_val
                merged["fileHashes"] = dict(sorted(merged_hashes.items()))
            else:
                merged.pop("fileHashes", None)

            if "fileMetadata" in existing_manifest or "fileMetadata" in new_cycle:
                merged_metadata = {k: dict(v) for k, v in existing_manifest.get("fileMetadata", {}).items()}
                for path_key, meta_val in new_cycle.get("fileMetadata", {}).items():
                    if path_key in merged_metadata and merged_metadata[path_key] != meta_val:
                        raise ArchiveCommitError(
                            f"Manifest fileMetadata conflict for {path_key} in {rel_path}: "
                            f"existing metadata differs from incoming metadata."
                        )
                    merged_metadata[path_key] = dict(meta_val)
                merged["fileMetadata"] = dict(sorted(merged_metadata.items()))
            else:
                merged.pop("fileMetadata", None)

            return merged

        def _build_initial() -> Dict[str, Any]:
            merged = dict(manifest_data)
            merged["verifiedArchiveFiles"] = list(new_files)
            merged["cycles"] = [new_cycle]
            if "fileHashes" in new_cycle:
                merged["fileHashes"] = dict(new_cycle["fileHashes"])
            else:
                merged.pop("fileHashes", None)
            if "fileMetadata" in new_cycle:
                merged["fileMetadata"] = {k: dict(v) for k, v in new_cycle["fileMetadata"].items()}
            else:
                merged.pop("fileMetadata", None)
            return merged

        if not is_remote:
            with self._local_lock(rel_path):
                existing_bytes, _ = self.read_remote_file(rel_path, retries=0)
                merged = _merge_with_existing(existing_bytes) if existing_bytes is not None else _build_initial()
                manifest_bytes = json.dumps(merged, indent=2, sort_keys=True).encode("utf-8")
                self._atomic_write_local(full_local, manifest_bytes)
                with open(full_local, "rb") as f:
                    if f.read() != manifest_bytes:
                        raise ArchiveCommitError(f"Local readback verification hash mismatch for {rel_path}")
            return rel_path

        for attempt in range(max_retries + 1):
            existing_bytes, existing_sha = self.read_remote_file(rel_path, retries=1)
            if existing_bytes is not None:
                merged = _merge_with_existing(existing_bytes)
                expect_absent = False
                expected_sha = existing_sha
            else:
                merged = _build_initial()
                expect_absent = True
                expected_sha = None

            manifest_bytes = json.dumps(merged, indent=2, sort_keys=True).encode("utf-8")

            if existing_bytes is not None and existing_bytes == manifest_bytes:
                logger.info("Manifest already durably archived with identical content: %s", rel_path)
                self._atomic_write_local(full_local, manifest_bytes)
                return rel_path

            try:
                _, verified_bytes = self._put_remote_file(
                    rel_path=rel_path,
                    content_bytes=manifest_bytes,
                    commit_message=f"chore(manifest): daily integrity manifest for {trading_date}",
                    expected_sha=expected_sha,
                    expect_absent=expect_absent,
                    verify_manifest_cycle=new_cycle,
                    verify_manifest_files=new_files,
                )
            except ArchiveConflictError:
                if attempt >= max_retries:
                    raise ArchiveCommitError(
                        f"Manifest CAS conflict retry limit exhausted for {rel_path} "
                        f"after {max_retries + 1} attempts"
                    )
                logger.info(
                    "Manifest CAS conflict for %s (attempt %d/%d); re-reading and re-merging.",
                    rel_path,
                    attempt + 1,
                    max_retries + 1,
                )
                continue

            # Persist verified remote bytes (newer superseded manifest if concurrent commit landed)
            self._atomic_write_local(full_local, verified_bytes)
            return rel_path

        raise ArchiveCommitError(f"Manifest CAS commit failed unexpectedly for {rel_path}")

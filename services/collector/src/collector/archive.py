"""
Durable Market Data Archival Engine.
Persists immutable compressed responses and integrity manifests
into the private GitHub archive repository (MahadImran/psx-research-data).
Includes automatic readback verification and idempotent recovery.
Fails closed: never accepts ephemeral local storage as proof of durable archive in CI/production.
"""

from datetime import datetime, timezone
import base64
import gzip
import hashlib
import json
import logging
import os
import tempfile
import time
import urllib.request
import urllib.error
import zlib
from typing import Any, Dict, List, Optional, Tuple

from .adapters.base import PSXSourceAdapter

logger = logging.getLogger(__name__)


class ArchiveCommitError(Exception):
    """Raised when committing to or verifying from remote archive fails."""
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

    def _verify_exact_raw(self, rel_path: str, compressed: bytes) -> None:
        if not rel_path.startswith("raw/") or not rel_path.endswith(".raw.gz"):
            return
        expected_sha256 = rel_path.removesuffix(".raw.gz").rsplit("_", 1)[-1]
        try:
            if not compressed:
                raise EOFError("missing gzip member")
            raw_bytes = gzip.decompress(compressed)
        except (OSError, EOFError, zlib.error) as e:
            raise ArchiveCommitError(f"Invalid gzip for exact raw archive object {rel_path}") from e
        if self.compute_sha256(raw_bytes) != expected_sha256:
            raise ArchiveCommitError(f"Exact raw SHA-256 mismatch for {rel_path}")

    def read_remote_file(
        self,
        rel_path: str,
        retries: int = 0,
        retry_delay: float = 0.5,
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
                    content_bytes = f.read()
                self._verify_exact_raw(rel_path, content_bytes)
                return content_bytes, "local-sha"
            return None, None

        url = f"https://api.github.com/repos/{self.repo_name}/contents/{rel_path}"
        headers = self._get_headers()
        headers["Cache-Control"] = "no-cache"
        headers["Pragma"] = "no-cache"

        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    file_sha = data.get("sha")
                    content_bytes = base64.b64decode(data.get("content", ""))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    if attempt < retries:
                        time.sleep(retry_delay * (attempt + 1))
                        continue
                    return None, None
                raise ArchiveCommitError(f"Error reading back {rel_path} from archive (HTTP {e.code})")
            except Exception as e:
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                raise ArchiveCommitError(f"Network error reading back {rel_path}: {e}")
            else:
                self._verify_exact_raw(rel_path, content_bytes)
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
            logger.info("Local dev mode: staged %s locally without remote push", rel_path)
            return True

        # Check existing remote file for idempotency
        existing_bytes, existing_sha = self.read_remote_file(rel_path)
        if existing_bytes is not None:
            if existing_bytes == content_bytes:
                logger.info("File already durably archived with identical content: %s", rel_path)
                return True
            # Enforce immutability for raw archive objects
            if rel_path.startswith("raw/"):
                raise ArchiveCommitError(
                    f"Immutability violation: raw archive object {rel_path} already exists with differing content "
                    f"({len(existing_bytes)} bytes existing vs {len(content_bytes)} bytes incoming). "
                    f"Raw archive objects are strictly immutable and cannot be overwritten."
                )
            logger.info("File exists with different content; updating: %s", rel_path)

        url = f"https://api.github.com/repos/{self.repo_name}/contents/{rel_path}"
        payload = {
            "message": commit_message,
            "content": base64.b64encode(content_bytes).decode("utf-8"),
        }
        if existing_sha:
            payload["sha"] = existing_sha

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
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            logger.error("Failed to commit %s to archive: HTTP %s %s", rel_path, e.code, err_body)
            raise ArchiveCommitError(f"Archive commit failed for {rel_path} (HTTP {e.code}): {err_body}")
        except Exception as e:
            logger.error("Network error committing %s to archive: %s", rel_path, e)
            raise ArchiveCommitError(f"Network error committing {rel_path}: {e}")

        # READBACK VERIFICATION (with retries for API edge propagation)
        readback_bytes, _ = self.read_remote_file(rel_path, retries=3, retry_delay=0.75)
        if readback_bytes is None:
            raise ArchiveCommitError(f"Readback verification failed: file {rel_path} not found after commit!")
        if readback_bytes != content_bytes:
            raise ArchiveCommitError(
                f"Readback verification hash mismatch for {rel_path}! (size committed: {len(content_bytes)}, size read: {len(readback_bytes)})"
            )

        logger.info("Durable archive committed and verified: %s (%d bytes)", rel_path, len(content_bytes))
        return True

    def commit_daily_manifest(
        self,
        trading_date: str,
        manifest_data: Dict[str, Any]
    ) -> str:
        """
        Commits daily SHA-256 integrity manifest to manifests/{trading_date}.json
        with readback verification.
        Preserves data durability: reads any existing manifest for this trading date and
        accumulates verifiedArchiveFiles and cycles without erasing earlier collections.
        """
        rel_path = f"manifests/{trading_date}.json"
        new_files = manifest_data.get("verifiedArchiveFiles", [])
        new_cycle = {
            "generatedAtUtc": manifest_data.get("generatedAtUtc"),
            "source": manifest_data.get("source"),
            "files": new_files,
            "totalBars": manifest_data.get("totalBars", 0),
            "totalSnapshots": manifest_data.get("totalSnapshots", 0),
            "totalIndices": manifest_data.get("totalIndices", 0),
            "payloadSha256": manifest_data.get("payloadSha256"),
        }

        # Read existing manifest if present to accumulate references across runs
        existing_bytes, _ = self.read_remote_file(rel_path, retries=1)
        if existing_bytes:
            try:
                existing_manifest = json.loads(existing_bytes.decode("utf-8"))
                if not isinstance(existing_manifest, dict):
                    raise ValueError("Existing manifest content is not a valid JSON dictionary")
                # Merge verified files
                existing_files = existing_manifest.get("verifiedArchiveFiles", [])
                if not isinstance(existing_files, list):
                    raise ValueError("Existing manifest has invalid verifiedArchiveFiles structure")
                manifest_data["verifiedArchiveFiles"] = sorted(list(set(existing_files + new_files)))
                # Preserve run cycle history
                existing_cycles = existing_manifest.get("cycles", [])
                if not isinstance(existing_cycles, list):
                    existing_cycles = []
                manifest_data["cycles"] = existing_cycles + [new_cycle]
            except Exception as e:
                # Corrupt manifest must FAIL CLOSED and preserve corrupted data
                corrupt_backup = f"manifests/corrupted_{trading_date}_{int(time.time())}.json"
                logger.error(
                    "Existing manifest %s is corrupt or unreadable: %s. Preserving corrupted state to %s and failing closed.",
                    rel_path,
                    e,
                    corrupt_backup,
                )
                try:
                    full_corrupt_local = os.path.join(self.local_archive_dir, corrupt_backup)
                    os.makedirs(os.path.dirname(full_corrupt_local), exist_ok=True)
                    with open(full_corrupt_local, "wb") as f:
                        f.write(existing_bytes)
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
                    f"Corrupt or unreadable existing manifest at {rel_path}: {e}. "
                    f"Commit aborted to protect historical records from being discarded."
                )
        else:
            # First collection cycle for this trading date: ensure represented in cycles ledger
            manifest_data["verifiedArchiveFiles"] = sorted(list(set(new_files)))
            manifest_data["cycles"] = [new_cycle]

        manifest_bytes = json.dumps(manifest_data, indent=2, sort_keys=True).encode("utf-8")

        # Local save
        full_local = os.path.join(self.local_archive_dir, rel_path)
        os.makedirs(os.path.dirname(full_local), exist_ok=True)
        with open(full_local, "wb") as f:
            f.write(manifest_bytes)

        if self.token or self.require_remote:
            self.commit_file_to_archive(
                rel_path=rel_path,
                content_bytes=manifest_bytes,
                commit_message=f"chore(manifest): daily integrity manifest for {trading_date}",
            )

        return rel_path

"""
Persistent Cross-Runner Budget and Lease Coordinator.
Coordinates single-collector fenced leases and enforces the 250 req/24h rolling budget
across ephemeral GitHub Actions runners using the private archive repository.
Fails closed in production/CI: never silently falls back to local storage when remote state fails.
"""

import base64
from contextlib import contextmanager
import copy
from datetime import datetime, timezone, timedelta
import fcntl
import json
import logging
import os
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import urllib.error
import urllib.request
import uuid

from .cooldown import CircuitBreakerTrippedError
from .lease import (
    CollectorLease,
    FencedLease,
    can_acquire_lease,
    next_lease_epoch,
    parse_utc_timestamp,
    validate_lease_for_operation,
)

logger = logging.getLogger(__name__)


class BudgetExceededError(Exception):
    """Raised when upstream rolling 24h request limit is met or exceeded."""
    pass


class LeaseConflictError(Exception):
    """Raised when another runner actively holds the collector lease or on fencing/commit conflict."""
    pass


class RemoteStateError(Exception):
    """Raised when remote state cannot be verified, fetched, or committed (fail closed)."""
    pass


class PersistentCoordinator:
    def __init__(
        self,
        repo_name: str = "MahadImran/psx-research-data",
        token: Optional[str] = None,
        daily_limit: int = 250,
        lease_ttl_seconds: int = 300,
        local_state_file: Optional[str] = None,
        require_remote: Optional[bool] = None,
    ):
        self.repo_name = repo_name
        self.token = token or os.environ.get("DATA_REPO_TOKEN")
        self.daily_limit = daily_limit
        self.lease_ttl_seconds = lease_ttl_seconds
        self.local_state_file = local_state_file or os.path.expanduser("~/.psx_persistent_state.json")
        self.require_remote = (
            require_remote
            if require_remote is not None
            else bool(os.environ.get("GITHUB_ACTIONS") or os.environ.get("CI") or os.environ.get("REQUIRE_REMOTE_STATE"))
        )
        run_id = os.environ.get("GITHUB_RUN_ID")
        instance_suffix = uuid.uuid4().hex[:8]
        self.runner_id = f"gha-{run_id}-{instance_suffix}" if run_id else f"gha-{instance_suffix}"

        self._file_sha: Optional[str] = None
        self.history: List[Dict[str, Any]] = []
        self.active_lease: Optional[Dict[str, Any]] = None
        self.remote_lease: Optional[Dict[str, Any]] = None
        self.lease_epoch: int = 0
        self.snapshot_hashes: Dict[str, str] = {}
        self.semantic_hashes: Dict[str, str] = {}
        self.pending_cycles: Dict[str, Dict[str, Any]] = {}
        self.cooldown_until: Optional[str] = None
        self.lease_manager = CollectorLease(ttl_seconds=lease_ttl_seconds)

    def _is_remote_mode(self) -> bool:
        return bool(self.token or self.require_remote)

    @staticmethod
    def _default_state() -> Dict[str, Any]:
        return {
            "history": [],
            "lease": None,
            "lease_epoch": 0,
            "cooldown_until": None,
            "snapshot_hashes": {},
            "semantic_hashes": {},
            "pending_cycles": {},
        }

    @staticmethod
    def _history_key(entry: Dict[str, Any]) -> Tuple[str, ...]:
        req_id = entry.get("request_id")
        if req_id:
            return ("id", str(req_id))
        return (
            "tuple",
            str(entry.get("timestamp", "")),
            str(entry.get("endpoint", "")),
            str(entry.get("runner_id", "")),
        )

    @staticmethod
    def _filter_active_history(history: List[Dict[str, Any]], now: datetime) -> List[Dict[str, Any]]:
        cutoff_dt = now - timedelta(hours=24)
        cutoff_iso = cutoff_dt.isoformat()
        active: List[Dict[str, Any]] = []
        for entry in history:
            if not isinstance(entry, dict):
                continue
            ts_str = entry.get("timestamp", "")
            ts_dt = parse_utc_timestamp(ts_str)
            if ts_dt is not None:
                if ts_dt >= cutoff_dt:
                    active.append(entry)
            elif ts_str >= cutoff_iso:
                active.append(entry)
        return active

    @classmethod
    def _merge_histories(
        cls,
        base_history: List[Dict[str, Any]],
        extra_history: List[Dict[str, Any]],
        now: datetime,
    ) -> List[Dict[str, Any]]:
        merged_map: Dict[Tuple[str, ...], Dict[str, Any]] = {}
        for item in base_history + extra_history:
            if isinstance(item, dict):
                merged_map[cls._history_key(item)] = item
        active = cls._filter_active_history(list(merged_map.values()), now)
        active.sort(key=lambda x: str(x.get("timestamp", "")))
        return active

    @staticmethod
    def _merge_cooldown_until(existing: Optional[str], incoming: Optional[str]) -> Optional[str]:
        dt_existing = parse_utc_timestamp(existing)
        dt_incoming = parse_utc_timestamp(incoming)
        if dt_existing and dt_incoming:
            return existing if dt_existing >= dt_incoming else incoming
        if dt_existing:
            return existing
        if dt_incoming:
            return incoming
        return incoming or existing

    def _sync_cached_fields(
        self,
        state: Dict[str, Any],
        now: Optional[datetime] = None,
        preserve_epoch_guard: bool = False,
    ) -> None:
        now_utc = now or datetime.now(timezone.utc)
        self.history = list(state.get("history", []) or [])
        self.snapshot_hashes = dict(state.get("snapshot_hashes", {}) or {})
        self.semantic_hashes = dict(state.get("semantic_hashes", {}) or {})
        self.pending_cycles = copy.deepcopy(state.get("pending_cycles", {}) or {})
        self.remote_lease = state.get("lease")
        self.cooldown_until = state.get("cooldown_until")

        parsed = FencedLease.from_dict(self.remote_lease)
        try:
            top_epoch = int(state.get("lease_epoch", 0) or 0)
        except (TypeError, ValueError):
            top_epoch = 0
        self.lease_epoch = max(top_epoch, parsed.epoch if parsed else 0)

        if parsed and parsed.owner == self.runner_id and not parsed.is_expired(now=now_utc):
            if preserve_epoch_guard and self.active_lease is not None:
                prev_epoch = self.active_lease.get("epoch")
                if prev_epoch is not None and parsed.epoch != int(prev_epoch):
                    self.active_lease = None
                else:
                    self.active_lease = self.remote_lease
            else:
                self.active_lease = self.remote_lease
        else:
            self.active_lease = None

    def _get_headers(self) -> Dict[str, str]:
        if not self.token:
            raise RemoteStateError("DATA_REPO_TOKEN is required to communicate with remote repository.")
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": "PSXResearchLabCollector/1.0",
        }

    def verify_repo_access(self) -> bool:
        """Confirms that the repository exists and our token has access."""
        url = f"https://api.github.com/repos/{self.repo_name}"
        try:
            req = urllib.request.Request(url, headers=self._get_headers())
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as e:
            logger.error("Repository %s access check failed (HTTP %d)", self.repo_name, e.code)
            raise RemoteStateError(f"Remote repository {self.repo_name} inaccessible: HTTP {e.code}")
        except Exception as e:
            logger.error("Repository %s network access error: %s", self.repo_name, e)
            raise RemoteStateError(f"Failed to connect to GitHub API for {self.repo_name}: {e}")

    def load_remote_state(self) -> Dict[str, Any]:
        """
        Fetch persistent state from private data repo.
        Fails closed if remote state cannot be verified or fetched when remote mode is enabled.
        """
        if not self.token:
            if self.require_remote:
                raise RemoteStateError("Production environment requires DATA_REPO_TOKEN for persistent coordination.")
            logger.info("Local dev mode: using local state file %s", self.local_state_file)
            return self._load_local_state()

        url = f"https://api.github.com/repos/{self.repo_name}/contents/state/budget_and_lease.json"
        try:
            req = urllib.request.Request(url, headers=self._get_headers())
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self._file_sha = data.get("sha")
                content = base64.b64decode(data.get("content", "")).decode("utf-8")
                parsed = json.loads(content)
                if not isinstance(parsed, dict):
                    raise RemoteStateError("Remote state payload must be a JSON object.")
                self._sync_cached_fields(parsed, preserve_epoch_guard=True)
                return parsed
        except urllib.error.HTTPError as e:
            if e.code == 404:
                # Confirm repo/token access before treating 404 as uninitialized state file
                self.verify_repo_access()
                logger.info("Repository exists; initializing fresh state/budget_and_lease.json")
                self._file_sha = None
                empty_state = self._default_state()
                self._sync_cached_fields(empty_state)
                return empty_state
            err_body = e.read().decode("utf-8", errors="ignore")
            raise RemoteStateError(f"Remote state read failed with HTTP {e.code}: {err_body}")
        except RemoteStateError:
            raise
        except Exception as e:
            raise RemoteStateError(f"Remote state connection failed: {e}")

    def _put_remote_state(self, state: Dict[str, Any], attempt: int = 0) -> Tuple[bool, Optional[str]]:
        """Execute a single optimistic-concurrency PUT against GitHub Contents API."""
        url = f"https://api.github.com/repos/{self.repo_name}/contents/state/budget_and_lease.json"
        content_bytes = json.dumps(state, indent=2).encode("utf-8")
        payload: Dict[str, Any] = {
            "message": f"chore(state): update budget & lease [{self.runner_id}] (attempt {attempt + 1})",
            "content": base64.b64encode(content_bytes).decode("utf-8"),
        }
        if self._file_sha:
            payload["sha"] = self._file_sha

        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={**self._get_headers(), "Content-Type": "application/json"},
                method="PUT",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp_data = json.loads(resp.read().decode("utf-8"))
                self._file_sha = resp_data.get("content", {}).get("sha")
                self._sync_cached_fields(state)
                return True, None
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            if e.code == 409:
                return False, err_body
            raise RemoteStateError(f"Failed to commit remote state (HTTP {e.code}): {err_body}")
        except RemoteStateError:
            raise
        except Exception as e:
            raise RemoteStateError(f"Remote state commit network exception: {e}")

    def save_remote_state(self, state: Dict[str, Any], max_retries: int = 3) -> bool:
        """
        Commit updated state to private data repo using optimistic concurrency.
        Fails closed when remote mode is enabled. Retries on HTTP 409 (Git commit conflict).
        """
        if not self.token:
            if self.require_remote:
                raise RemoteStateError("Production environment requires DATA_REPO_TOKEN to persist state.")
            return self._save_local_state(state)

        for attempt in range(max_retries):
            ok, err_body = self._put_remote_state(state, attempt=attempt)
            if ok:
                return True

            if attempt < max_retries - 1:
                logger.warning("Concurrent commit conflict (HTTP 409). Reloading fresh state (attempt %d)...", attempt + 1)
                time.sleep(min(0.1 * (2 ** attempt), 1.0))
                fresh_state = self.load_remote_state()
                now = datetime.now(timezone.utc)

                existing_lease = fresh_state.get("lease")
                desired_lease = state.get("lease")
                parsed_existing = FencedLease.from_dict(existing_lease)
                if parsed_existing and not parsed_existing.is_expired(now=now) and parsed_existing.owner != self.runner_id:
                    if desired_lease is not None:
                        raise LeaseConflictError(
                            f"Lease acquired by competitor {parsed_existing.owner} during commit conflict."
                        )
                    # Release/non-lease update with None desired lease must never clobber a competitor's lease
                    state["lease"] = existing_lease

                state["lease_epoch"] = max(
                    int(fresh_state.get("lease_epoch", 0) or 0),
                    int(state.get("lease_epoch", 0) or 0),
                )

                merged_history = self._merge_histories(
                    fresh_state.get("history", []),
                    state.get("history", []),
                    now,
                )
                if len(merged_history) > self.daily_limit:
                    raise BudgetExceededError(
                        f"Rolling 24h budget limit ({self.daily_limit}) exceeded after merging concurrent runner requests "
                        f"({len(merged_history)} requests recorded)!"
                    )

                merged_hashes = {
                    **(fresh_state.get("snapshot_hashes", {}) or {}),
                    **(state.get("snapshot_hashes", {}) or {}),
                }
                state["snapshot_hashes"] = merged_hashes
                # Keep authoritative remote semantic_hashes and pending_cycles on legacy
                # save_remote_state 409 conflicts so stale snapshots cannot overwrite newer
                # hashes or resurrect cleared pending cycles. Callers mutating those fields
                # must use the dedicated _cas_update methods.
                state["semantic_hashes"] = dict(fresh_state.get("semantic_hashes", {}) or {})
                state["pending_cycles"] = copy.deepcopy(fresh_state.get("pending_cycles", {}) or {})
                state["cooldown_until"] = self._merge_cooldown_until(
                    fresh_state.get("cooldown_until"),
                    state.get("cooldown_until"),
                )
                state["history"] = merged_history
                continue

            raise RemoteStateError(f"Failed to commit remote state (HTTP 409): {err_body}")

        raise RemoteStateError(f"Failed to commit remote state after {max_retries} attempts.")

    @contextmanager
    def _local_lock(self) -> Iterator[None]:
        abs_path = os.path.abspath(self.local_state_file)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        lock_path = f"{abs_path}.lock"
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read_local_unlocked(self) -> Dict[str, Any]:
        if not os.path.exists(self.local_state_file):
            return self._default_state()
        try:
            with open(self.local_state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            raise RemoteStateError(f"Corrupt local state file {self.local_state_file}: {e}")
        if not isinstance(data, dict):
            raise RemoteStateError(f"Invalid local state format in {self.local_state_file}: expected JSON object.")
        return data

    def _write_local_atomic_unlocked(self, state: Dict[str, Any]) -> None:
        abs_path = os.path.abspath(self.local_state_file)
        target_dir = os.path.dirname(abs_path)
        os.makedirs(target_dir, exist_ok=True)
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_dir,
                prefix=".psx_persistent_",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                json.dump(state, tf, indent=2)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, abs_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _load_local_state(self) -> Dict[str, Any]:
        with self._local_lock():
            data = self._read_local_unlocked()
            self._sync_cached_fields(data, preserve_epoch_guard=True)
            return data

    def _save_local_state(self, state: Dict[str, Any]) -> bool:
        with self._local_lock():
            state_to_write = dict(state)
            if "snapshot_hashes" not in state_to_write:
                state_to_write["snapshot_hashes"] = dict(self.snapshot_hashes)
            if "semantic_hashes" not in state_to_write:
                state_to_write["semantic_hashes"] = dict(self.semantic_hashes)
            if "pending_cycles" not in state_to_write:
                state_to_write["pending_cycles"] = copy.deepcopy(self.pending_cycles)
            if "lease_epoch" not in state_to_write:
                parsed = FencedLease.from_dict(state_to_write.get("lease"))
                state_to_write["lease_epoch"] = max(self.lease_epoch, parsed.epoch if parsed else 0)
            self._write_local_atomic_unlocked(state_to_write)
            self._sync_cached_fields(state_to_write)
            return True

    def _cas_update(
        self,
        mutator_fn: Callable[[Dict[str, Any], int], Optional[Dict[str, Any]]],
        max_retries: int = 5,
    ) -> Tuple[Dict[str, Any], bool]:
        """
        Operation-specific Compare-And-Swap update.
        - Local mode: serialized under fcntl.flock with atomic temp-file write + fsync + os.replace.
        - Remote mode: loads fresh authoritative state + SHA, runs mutator_fn(fresh_state, attempt),
          and retries HTTP 409 conflicts by reloading fresh state and re-executing mutator_fn.
        If mutator_fn returns None, skips write and returns (fresh_state, False).
        """
        if not self._is_remote_mode():
            with self._local_lock():
                fresh_state = self._read_local_unlocked()
                self._sync_cached_fields(fresh_state, preserve_epoch_guard=True)
                updated = mutator_fn(copy.deepcopy(fresh_state), 0)
                if updated is None:
                    return fresh_state, False
                self._write_local_atomic_unlocked(updated)
                self._sync_cached_fields(updated)
                return updated, True

        if not self.token:
            raise RemoteStateError("Production environment requires DATA_REPO_TOKEN to persist state.")

        for attempt in range(max_retries):
            fresh_state = self.load_remote_state()
            updated = mutator_fn(copy.deepcopy(fresh_state), attempt)
            if updated is None:
                return fresh_state, False
            ok, err_body = self._put_remote_state(updated, attempt=attempt)
            if ok:
                return updated, True
            if attempt < max_retries - 1:
                logger.warning("CAS conflict (HTTP 409) on attempt %d; reloading fresh state...", attempt + 1)
                time.sleep(min(0.1 * (2 ** attempt), 1.0))
                continue
            raise RemoteStateError(f"Failed to commit remote state after {max_retries} CAS attempts (HTTP 409): {err_body}")

        raise RemoteStateError(f"Failed to commit remote state after {max_retries} attempts.")

    def get_last_snapshot_hash(self, source: str, trading_date: str) -> Optional[str]:
        """Returns the last known snapshot SHA-256 for a given source and trading date."""
        key = f"{source}:{trading_date}"
        return self.snapshot_hashes.get(key)

    def record_snapshot_hash(self, source: str, trading_date: str, sha256_hash: str) -> None:
        """Durably records the snapshot SHA-256 without clobbering lease, epoch, cooldown, or history."""
        key = f"{source}:{trading_date}"

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            hashes = dict(state.get("snapshot_hashes") or {})
            hashes[key] = sha256_hash
            state["snapshot_hashes"] = hashes
            return state

        self._cas_update(mutator)

    @staticmethod
    def build_semantic_dedup_key(source: str, endpoint: str, trading_date: str, session: str) -> str:
        """Build canonical per-source/endpoint/date/session semantic dedup key."""
        parts = (source, endpoint, trading_date, session)
        cleaned: List[str] = []
        for name, val in zip(("source", "endpoint", "trading_date", "session"), parts):
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Semantic dedup key component {name!r} must be a non-empty string")
            text = val.strip()
            if ":" in text:
                raise ValueError(f"Semantic dedup key component {name!r} must not contain ':'")
            cleaned.append(text)
        return ":".join(cleaned)

    def get_last_semantic_hash(
        self,
        source: str,
        endpoint: str,
        trading_date: str,
        session: str,
    ) -> Optional[str]:
        """Returns the last durably accepted semantic SHA-256 for source/endpoint/date/session."""
        key = self.build_semantic_dedup_key(source, endpoint, trading_date, session)
        return self.semantic_hashes.get(key)

    def record_semantic_hash(
        self,
        source: str,
        endpoint: str,
        trading_date: str,
        session: str,
        semantic_sha256: str,
    ) -> None:
        """Durably records a single semantic dedup hash via CAS."""
        key = self.build_semantic_dedup_key(source, endpoint, trading_date, session)
        self.record_semantic_hashes({key: semantic_sha256})

    def record_semantic_hashes(self, entries: Dict[str, str]) -> None:
        """Durably records one or more semantic dedup hashes in a single CAS write."""
        if not entries:
            return
        validated: Dict[str, str] = {}
        for k, v in entries.items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                raise ValueError(f"Invalid semantic dedup entry: {k!r} -> {v!r}")
            validated[k] = v

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            hashes = dict(state.get("semantic_hashes") or {})
            hashes.update(validated)
            state["semantic_hashes"] = hashes
            return state

        self._cas_update(mutator)

    def get_pending_cycles(self) -> Dict[str, Dict[str, Any]]:
        """Return a deep copy of pending recovery/ingest cycle metadata."""
        return copy.deepcopy(self.pending_cycles)

    def record_pending_cycle(self, cycle_id: str, entry: Dict[str, Any]) -> None:
        """Durably upsert a pending recovery/ingest cycle entry via CAS (no raw market rows)."""
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError(f"cycle_id must be a non-empty string, got {cycle_id!r}")
        if not isinstance(entry, dict):
            raise ValueError("pending cycle entry must be a dict")

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            pending = copy.deepcopy(state.get("pending_cycles") or {})
            pending[cycle_id] = copy.deepcopy(entry)
            state["pending_cycles"] = pending
            return state

        self._cas_update(mutator)

    def complete_manifest_and_advance_dedup(
        self,
        cycle_id: str,
        semantic_entries: Dict[str, str],
        *,
        next_pending_entry: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Atomically advance semantic dedup hashes and transition/clear the pending cycle
        in a single CAS write after durable manifest verification.
        """
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            raise ValueError(f"cycle_id must be a non-empty string, got {cycle_id!r}")
        validated: Dict[str, str] = {}
        for k, v in (semantic_entries or {}).items():
            if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
                raise ValueError(f"Invalid semantic dedup entry: {k!r} -> {v!r}")
            validated[k] = v

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            hashes = dict(state.get("semantic_hashes") or {})
            hashes.update(validated)
            state["semantic_hashes"] = hashes

            pending = copy.deepcopy(state.get("pending_cycles") or {})
            if next_pending_entry is not None:
                pending[cycle_id] = copy.deepcopy(next_pending_entry)
            else:
                pending.pop(cycle_id, None)
            state["pending_cycles"] = pending
            return state

        self._cas_update(mutator)

    def clear_pending_cycle(self, cycle_id: str) -> None:
        """Remove a pending cycle entry via CAS once recovery/ingestion succeeds."""
        if not isinstance(cycle_id, str) or not cycle_id.strip():
            return

        def mutator(state: Dict[str, Any], _attempt: int) -> Optional[Dict[str, Any]]:
            pending = copy.deepcopy(state.get("pending_cycles") or {})
            if cycle_id not in pending:
                return None
            pending.pop(cycle_id, None)
            state["pending_cycles"] = pending
            return state

        self._cas_update(mutator)

    def is_lease_active(self) -> bool:
        """Checks if this runner holds a valid, unexpired lease."""
        if not self.active_lease:
            return False
        parsed = FencedLease.from_dict(self.active_lease)
        if not parsed:
            return False
        now = datetime.now(timezone.utc)
        return parsed.is_held_by(self.runner_id, now=now)

    def renew_lease(self, extension_seconds: int = 300) -> None:
        """Extends lease expiration only if authoritative remote/local lease matches owner and epoch."""
        if not self.active_lease:
            raise LeaseConflictError(f"Cannot renew lease: lease not held by {self.runner_id}")
        expected_epoch = self.active_lease.get("epoch")

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)
            ok, code, parsed = validate_lease_for_operation(
                state.get("lease"),
                self.runner_id,
                expected_epoch=expected_epoch,
                now=now,
            )
            if not ok:
                self.active_lease = None
                if code == "expired" and parsed:
                    raise LeaseConflictError(f"Cannot renew expired lease: expired at {parsed.expires_at}")
                if code == "epoch_mismatch" and parsed:
                    raise LeaseConflictError(
                        f"Cannot renew lease: stale epoch {expected_epoch} != remote {parsed.epoch}"
                    )
                raise LeaseConflictError(f"Cannot renew lease: lease not held by {self.runner_id}")

            new_expiry = (now + timedelta(seconds=extension_seconds)).isoformat()
            assert parsed is not None
            renewed = FencedLease(
                owner=parsed.owner,
                epoch=parsed.epoch,
                acquired_at=parsed.acquired_at,
                expires_at=new_expiry,
            )
            state["lease"] = renewed.to_dict()
            return state

        final_state, _ = self._cas_update(mutator)
        self.active_lease = final_state.get("lease")
        logger.info("Lease renewed for runner %s until %s", self.runner_id, self.active_lease["expires_at"])

    def acquire_lease_and_sync(self) -> None:
        """
        Acquires single-collector fenced lease with monotonic epoch, commits it via CAS,
        and purges expired requests (>24h). Fails closed on conflict or remote error.
        """
        def mutator(state: Dict[str, Any], attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)
            allowed, denial_reason = can_acquire_lease(state.get("lease"), self.runner_id, now=now)
            if not allowed:
                existing = FencedLease.from_dict(state.get("lease"))
                owner = existing.owner if existing else "unknown"
                if attempt > 0:
                    raise LeaseConflictError(
                        f"Lease acquired by competitor {owner} during commit conflict ({denial_reason})."
                    )
                raise LeaseConflictError(f"Collector lease currently {denial_reason}.")

            epoch = next_lease_epoch(state)
            lease_expires = (now + timedelta(seconds=self.lease_ttl_seconds)).isoformat()
            fenced = FencedLease(
                owner=self.runner_id,
                epoch=epoch,
                acquired_at=now.isoformat(),
                expires_at=lease_expires,
            )
            state["lease_epoch"] = epoch
            state["lease"] = fenced.to_dict()
            state["history"] = self._filter_active_history(state.get("history", []), now)
            state.setdefault("snapshot_hashes", {})
            state.setdefault("semantic_hashes", {})
            state.setdefault("pending_cycles", {})
            state.setdefault("cooldown_until", None)
            return state

        final_state, _ = self._cas_update(mutator)
        self.active_lease = final_state.get("lease")
        self.lease_epoch = int(final_state.get("lease_epoch", 0) or 0)
        self.lease_manager.acquire(
            runner_id=self.runner_id,
            epoch=self.lease_epoch,
            now=parse_utc_timestamp(self.active_lease.get("acquired_at")) if self.active_lease else None,
        )
        logger.info(
            "Lease acquired successfully for runner %s (epoch=%d) until %s",
            self.runner_id,
            self.lease_epoch,
            self.active_lease["expires_at"] if self.active_lease else "unknown",
        )

    def release_lease(self) -> bool:
        """
        Releases the collector lease only if authoritative state still matches this runner and epoch.
        Never clears or overwrites a competitor's lease or a newer epoch on 409/takeover.
        Returns True if this runner's lease was cleared, False otherwise.
        """
        expected_epoch = self.active_lease.get("epoch") if self.active_lease else None
        local_history_snapshot = list(self.history)
        result = {"released": False}

        def mutator(state: Dict[str, Any], _attempt: int) -> Optional[Dict[str, Any]]:
            now = datetime.now(timezone.utc)
            current_lease = state.get("lease")
            parsed = FencedLease.from_dict(current_lease)

            owns_matching = (
                parsed is not None
                and parsed.owner == self.runner_id
                and (expected_epoch is None or parsed.epoch == int(expected_epoch))
            )

            existing_history = state.get("history", []) or []
            existing_keys = {self._history_key(h) for h in existing_history if isinstance(h, dict)}
            has_unmerged_local = any(
                isinstance(h, dict) and self._history_key(h) not in existing_keys
                for h in self._filter_active_history(local_history_snapshot, now)
            )

            if owns_matching:
                state["lease"] = None
                result["released"] = True
            else:
                result["released"] = False
                logger.warning(
                    "Lease was no longer held by %s (expected epoch=%s) upon release "
                    "(current owner: %s, epoch: %s); preserving remote lease.",
                    self.runner_id,
                    expected_epoch,
                    parsed.owner if parsed else "None",
                    parsed.epoch if parsed else "None",
                )
                if not has_unmerged_local:
                    return None

            state["history"] = self._merge_histories(existing_history, local_history_snapshot, now)
            return state

        try:
            self._cas_update(mutator)
            self.active_lease = None
            self.lease_manager.release()
            if result["released"]:
                logger.info("Lease cleanly released and history merged for runner %s", self.runner_id)
            return result["released"]
        except Exception as e:
            logger.warning("Error releasing lease: %s", e)
            self.active_lease = None
            self.lease_manager.release()
            return False

    def get_remaining_requests(self) -> int:
        now = datetime.now(timezone.utc)
        active = self._filter_active_history(self.history, now)
        return max(0, self.daily_limit - len(active))

    def is_in_cooldown(self) -> bool:
        """Checks if remote or local state records an active circuit breaker cooldown."""
        now = datetime.now(timezone.utc)
        cached_dt = parse_utc_timestamp(self.cooldown_until)
        if cached_dt is None or now >= cached_dt:
            if self._is_remote_mode():
                state = self.load_remote_state()
            else:
                state = self._load_local_state()
            self.cooldown_until = state.get("cooldown_until")
            cached_dt = parse_utc_timestamp(self.cooldown_until)
        if cached_dt is None:
            return False
        return now < cached_dt

    def get_remaining_cooldown_seconds(self) -> float:
        """Returns seconds remaining in active cooldown, or 0.0 if expired."""
        if not self.is_in_cooldown() or not self.cooldown_until:
            return 0.0
        now = datetime.now(timezone.utc)
        cooldown_dt = parse_utc_timestamp(self.cooldown_until)
        if cooldown_dt is None:
            return 0.0
        return max(0.0, (cooldown_dt - now).total_seconds())

    def record_cooldown(self, cooldown_seconds: int, reason: Optional[str] = None) -> None:
        """
        Persists cross-runner cooldown via CAS using max(existing, new) so concurrent
        writers never shorten an active cooldown or clobber lease/history/hashes.
        """
        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)
            new_cooldown_dt = now + timedelta(seconds=max(1, cooldown_seconds))
            merged_iso = self._merge_cooldown_until(state.get("cooldown_until"), new_cooldown_dt.isoformat())
            state["cooldown_until"] = merged_iso
            return state

        final_state, _ = self._cas_update(mutator)
        self.cooldown_until = final_state.get("cooldown_until")
        logger.warning(
            "Upstream source entered cooldown until %s (duration %ds, reason: %s)",
            self.cooldown_until,
            cooldown_seconds,
            reason,
        )

    def reserve_request(self, endpoint: str) -> None:
        """
        Durably reserves an upstream request quota BEFORE the network socket request is made.
        Validates cooldown, fenced lease (owner + epoch + expiry), and rolling 24h budget
        inside the CAS mutator against fresh authoritative state.
        """
        had_local_lease = self.active_lease is not None
        expected_epoch = self.active_lease.get("epoch") if self.active_lease else None

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)

            # 0. Check circuit breaker cooldown on authoritative state
            effective_cooldown = self._merge_cooldown_until(state.get("cooldown_until"), self.cooldown_until)
            cooldown_dt = parse_utc_timestamp(effective_cooldown)
            if cooldown_dt is not None and now < cooldown_dt:
                self.cooldown_until = effective_cooldown
                rem = max(0.0, (cooldown_dt - now).total_seconds())
                raise CircuitBreakerTrippedError(
                    f"Source circuit breaker is active in persistent state! Cooldown remaining: {rem:.1f}s "
                    f"until {effective_cooldown}. Cannot issue upstream request for {endpoint}."
                )

            # 1. Verify active fenced lease ownership + epoch + expiry
            if not had_local_lease:
                raise LeaseConflictError(
                    f"Runner {self.runner_id} lost or does not hold lease ownership (no active lease). "
                    f"Cannot issue upstream request for {endpoint}."
                )

            ok, code, parsed = validate_lease_for_operation(
                state.get("lease"),
                self.runner_id,
                expected_epoch=expected_epoch,
                now=now,
            )
            if not ok:
                self.active_lease = None
                if code == "expired" and parsed:
                    raise LeaseConflictError(
                        f"Runner {self.runner_id} lease expired at {parsed.expires_at}. "
                        f"Cannot issue request for {endpoint}."
                    )
                if code == "epoch_mismatch" and parsed:
                    raise LeaseConflictError(
                        f"Runner {self.runner_id} lost or does not hold lease ownership "
                        f"(stale epoch {expected_epoch} vs current {parsed.epoch}). "
                        f"Cannot issue upstream request for {endpoint}."
                    )
                raise LeaseConflictError(
                    f"Runner {self.runner_id} lost or does not hold lease ownership "
                    f"(current: {parsed.owner if parsed else 'None'}). "
                    f"Cannot issue upstream request for {endpoint}."
                )

            # 2. Check rolling 24h budget against active history
            active = self._filter_active_history(state.get("history", []), now)
            if len(active) >= self.daily_limit:
                raise BudgetExceededError(
                    f"Rolling 24h upstream budget limit ({self.daily_limit}) reached ({len(active)} used)! "
                    f"Pre-reservation rejected for {endpoint}."
                )

            # 3. Append reservation before network socket call
            entry = {
                "request_id": uuid.uuid4().hex[:12],
                "timestamp": now.isoformat(),
                "endpoint": endpoint,
                "runner_id": self.runner_id,
                "status": "RESERVED",
            }
            active.append(entry)
            state["history"] = active
            return state

        final_state, _ = self._cas_update(mutator)
        self.history = list(final_state.get("history", []))
        logger.debug(
            "Quota reserved and committed for %s (%d/%d used)",
            endpoint,
            len(self.history),
            self.daily_limit,
        )

    def record_request(self, endpoint: str) -> None:
        """
        Records/reserves an upstream request against the rolling 24h budget.
        Enforces durable reservation before outbound network requests.
        """
        self.reserve_request(endpoint)

    def sync_budget_to_remote(self) -> None:
        """Safely merges local history, snapshot hashes, and cooldown into remote state via CAS."""
        local_history = list(self.history)
        local_hashes = dict(self.snapshot_hashes)
        local_semantic_hashes = dict(self.semantic_hashes)
        local_cooldown = self.cooldown_until

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)
            merged_history = self._merge_histories(state.get("history", []), local_history, now)
            if len(merged_history) > self.daily_limit:
                raise BudgetExceededError(
                    f"Rolling 24h budget limit ({self.daily_limit}) exceeded during sync "
                    f"({len(merged_history)} requests recorded)!"
                )
            state["history"] = merged_history
            state["snapshot_hashes"] = {**(state.get("snapshot_hashes") or {}), **local_hashes}
            state["semantic_hashes"] = {**(state.get("semantic_hashes") or {}), **local_semantic_hashes}
            state.setdefault("pending_cycles", {})
            state["cooldown_until"] = self._merge_cooldown_until(state.get("cooldown_until"), local_cooldown)
            return state

        self._cas_update(mutator)

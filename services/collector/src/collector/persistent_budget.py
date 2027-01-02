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
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import urllib.error
import urllib.parse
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

VALID_COORDINATION_BACKENDS = ("github", "d1")
BACKFILL_CAPTURE_PENDING = "BACKFILL_CAPTURE_PENDING"
COORD_HMAC_MIN_SECRET_LENGTH = 32
MAX_COORD_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
HEALTH_HEARTBEAT_TIMEOUT_SECONDS = 3.0


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent forwarding Access credentials or signed bodies across HTTP redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({code})",
            headers,
            fp,
        )


def _is_allowed_coord_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return False
    if parsed.scheme == "https" and parsed.netloc:
        return True
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return True
    return False


def build_cutover_payload(
    state: Dict[str, Any],
    cutover_id: str,
    source_sha: str,
    *,
    now: Optional[datetime] = None,
    allow_merge: bool = False,
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build a validated D1 cutover import payload from legacy GitHub budget_and_lease.json state.
    Preserves exact active 24h request history, monotonic lease_epoch, active lease, cooldown_until,
    snapshot_hashes, semantic_hashes, and pending_cycles without resetting budget counters.
    """
    if not isinstance(cutover_id, str) or not cutover_id.strip():
        raise ValueError("cutover_id must be a non-empty string")
    if not isinstance(source_sha, str) or not source_sha.strip():
        raise ValueError("source_sha must be a non-empty string")
    if not isinstance(state, dict):
        raise ValueError("state must be a dict")

    now_utc = now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    active_history = PersistentCoordinator._filter_active_history(list(state.get("history") or []), now_utc)

    raw_epoch = state.get("lease_epoch", 0) or 0
    try:
        lease_epoch = max(0, int(raw_epoch))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid lease_epoch in state: {raw_epoch!r}") from exc

    lease_data = state.get("lease")
    if lease_data is not None:
        parsed_lease = FencedLease.from_dict(lease_data)
        if parsed_lease is not None:
            lease_epoch = max(lease_epoch, parsed_lease.epoch)
            lease_data = None if parsed_lease.is_expired(now=now_utc) else parsed_lease.to_dict()
        else:
            lease_data = None

    payload: Dict[str, Any] = {
        "action": "import",
        "cutoverId": cutover_id.strip(),
        "sourceSha": source_sha.strip(),
        "allowMerge": bool(allow_merge),
        "state": {
            "history": active_history,
            "lease": lease_data,
            "lease_epoch": lease_epoch,
            "cooldown_until": state.get("cooldown_until"),
            "cooldown_reason": state.get("cooldown_reason"),
            "circuit_breaker_tripped": bool(state.get("circuit_breaker_tripped", False)),
            "snapshot_hashes": dict(state.get("snapshot_hashes") or {}),
            "semantic_hashes": dict(state.get("semantic_hashes") or {}),
            "pending_cycles": copy.deepcopy(state.get("pending_cycles") or {}),
        },
    }
    if note:
        payload["note"] = str(note)[:512]
    return payload


def export_rollback_state(d1_snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert a D1 coordination state snapshot (or rollback exportState) back into the legacy
    GitHub budget_and_lease.json format without losing 24h history, epoch, cooldown, or hashes.
    """
    if not isinstance(d1_snapshot, dict):
        raise ValueError("d1_snapshot must be a dict")
    if "exportState" in d1_snapshot and isinstance(d1_snapshot["exportState"], dict):
        source = d1_snapshot["exportState"]
    else:
        source = d1_snapshot

    lease = source.get("lease")
    raw_epoch = source.get("leaseEpoch", source.get("lease_epoch", 0)) or 0
    try:
        lease_epoch = max(0, int(raw_epoch))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid leaseEpoch in D1 snapshot: {raw_epoch!r}") from exc
    if isinstance(lease, dict):
        parsed = FencedLease.from_dict(lease)
        if parsed is not None:
            lease_epoch = max(lease_epoch, parsed.epoch)
            lease = parsed.to_dict()
        else:
            lease = None

    return {
        "history": copy.deepcopy(list(source.get("history") or [])),
        "lease": lease,
        "lease_epoch": lease_epoch,
        "cooldown_until": source.get("cooldownUntilUtc", source.get("cooldown_until")),
        "cooldown_reason": source.get("cooldownReason", source.get("cooldown_reason")),
        "circuit_breaker_tripped": bool(
            source.get("circuitBreakerTripped", source.get("circuit_breaker_tripped", False))
        ),
        "snapshot_hashes": dict(source.get("snapshotHashes", source.get("snapshot_hashes")) or {}),
        "semantic_hashes": dict(source.get("semanticHashes", source.get("semantic_hashes")) or {}),
        "pending_cycles": copy.deepcopy(source.get("pendingCycles", source.get("pending_cycles")) or {}),
    }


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
        *,
        backend: Optional[str] = None,
        api_url: Optional[str] = None,
        hmac_secret: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        timeout_seconds: float = 15.0,
        d1_transport: Optional[Callable[[str, Dict[str, str], bytes, float], Tuple[int, str]]] = None,
    ):
        selected_backend = (backend or os.environ.get("PSX_COORDINATION_BACKEND") or "github").strip().lower()
        if selected_backend not in VALID_COORDINATION_BACKENDS:
            raise ValueError(
                f"Unsupported coordination backend {selected_backend!r}; expected one of {VALID_COORDINATION_BACKENDS}"
            )
        self.backend = selected_backend
        self.api_url = (
            api_url
            or os.environ.get("D1_COORD_BASE_URL", "")
            or os.environ.get("API_BASE_URL", "")
            or os.environ.get("INGEST_API_URL", "")
        ).rstrip("/")
        self.hmac_secret = hmac_secret or os.environ.get("INGEST_HMAC_SECRET", "")
        self.client_id = (
            client_id
            or os.environ.get("CLOUDFLARE_CLIENT_ID")
            or os.environ.get("CF_ACCESS_CLIENT_ID", "")
        )
        self.client_secret = (
            client_secret
            or os.environ.get("CLOUDFLARE_CLIENT_SECRET")
            or os.environ.get("CF_ACCESS_CLIENT_SECRET", "")
        )
        self.timeout_seconds = timeout_seconds
        self._d1_transport = d1_transport
        self.authority_mode: Optional[str] = None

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

    def _is_d1_mode(self) -> bool:
        return self.backend == "d1"

    def _is_remote_mode(self) -> bool:
        return self._is_d1_mode() or bool(self.token or self.require_remote)

    def _d1_post(
        self,
        path: str,
        payload: Dict[str, Any],
        *,
        timestamp: Optional[int] = None,
        nonce: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """
        Execute a signed HMAC v2 + Cloudflare Access POST against D1 coordination API.
        Strict single-authority rule: fails closed on missing config, redirects, or errors.
        Never falls back to GitHub or local state.
        """
        if not self.api_url or not _is_allowed_coord_url(self.api_url):
            raise RemoteStateError("D1 coordination requires a valid https API base URL (fail closed).")
        if not self.client_id or not self.client_secret:
            raise RemoteStateError("D1 coordination requires Cloudflare Access service token credentials (fail closed).")
        if not self.hmac_secret or len(self.hmac_secret) < COORD_HMAC_MIN_SECRET_LENGTH:
            raise RemoteStateError("D1 coordination requires INGEST_HMAC_SECRET (>= 32 chars; fail closed).")

        req_ts = int(time.time()) if timestamp is None else int(timestamp)
        req_nonce = uuid.uuid4().hex if nonce is None else str(nonce)
        envelope = dict(payload)
        envelope["timestamp"] = req_ts
        envelope["nonce"] = req_nonce

        body_bytes = json.dumps(envelope, sort_keys=True, allow_nan=False).encode("utf-8")
        body_sha256 = hashlib.sha256(body_bytes).hexdigest()
        canonical = f"POST\n{path}\n{req_ts}\n{req_nonce}\n{body_sha256}".encode("utf-8")
        signature = hmac.new(self.hmac_secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()

        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "PSXResearchLabCollector/1.0",
            "CF-Access-Client-Id": self.client_id,
            "CF-Access-Client-Secret": self.client_secret,
            "X-Ingest-Signature": signature,
            "X-Ingest-Timestamp": str(req_ts),
            "X-Ingest-Nonce": req_nonce,
            "X-Ingest-Body-SHA256": body_sha256,
        }
        target_url = f"{self.api_url}{path}"
        timeout = self.timeout_seconds if timeout_seconds is None else timeout_seconds

        try:
            if self._d1_transport is not None:
                status_code, resp_text = self._d1_transport(target_url, headers, body_bytes, timeout)
            else:
                opener = urllib.request.build_opener(_NoRedirectHandler())
                req = urllib.request.Request(target_url, data=body_bytes, headers=headers, method="POST")
                try:
                    with opener.open(req, timeout=timeout) as resp:
                        raw = resp.read(MAX_COORD_RESPONSE_BYTES + 1)
                        if len(raw) > MAX_COORD_RESPONSE_BYTES:
                            raise RemoteStateError("D1 coordination response exceeded size limit.")
                        status_code = resp.status
                        resp_text = raw.decode("utf-8")
                except urllib.error.HTTPError as e:
                    status_code = e.code
                    resp_text = e.read(MAX_COORD_RESPONSE_BYTES).decode("utf-8", errors="ignore")
        except RemoteStateError:
            raise
        except Exception as e:
            raise RemoteStateError(f"D1 coordination request to {path} failed: {e}") from e

        try:
            data = json.loads(resp_text) if resp_text else {}
        except Exception as e:
            raise RemoteStateError(f"D1 coordination returned malformed JSON (HTTP {status_code}): {e}") from e
        if not isinstance(data, dict):
            raise RemoteStateError(f"D1 coordination returned non-object JSON (HTTP {status_code}).")
        return status_code, data

    def record_health_heartbeat(self, run_id: str, started_at_utc: str, outcome: str) -> bool:
        """Record a bounded run receipt in D1 without changing collection authority."""
        if not self._is_d1_mode():
            return False
        try:
            status, result = self._d1_post(
                "/v1/admin/coord/health",
                {"runId": run_id, "startedAtUtc": started_at_utc, "outcome": outcome},
                timeout_seconds=min(self.timeout_seconds, HEALTH_HEARTBEAT_TIMEOUT_SECONDS),
            )
            if status == 200 and result.get("recorded") is True:
                return True
            logger.warning("D1 collector heartbeat was not acknowledged (HTTP %s)", status)
        except (RemoteStateError, ValueError):
            # Transport and response errors may contain private URLs or upstream content.
            logger.warning("D1 collector heartbeat could not be recorded")
        return False

    def _sync_from_d1_snapshot(self, data: Dict[str, Any], *, preserve_epoch_guard: bool = False) -> Dict[str, Any]:
        self.authority_mode = data.get("authorityMode")
        normalized = export_rollback_state(data)
        self._sync_cached_fields(normalized, preserve_epoch_guard=preserve_epoch_guard)
        return normalized

    @staticmethod
    def _raise_for_d1_error(status_code: int, data: Dict[str, Any], context: str) -> None:
        err = str(data.get("error") or "")
        reason = str(data.get("reason") or err or f"HTTP {status_code}")
        if err == "BUDGET_EXCEEDED":
            raise BudgetExceededError(f"{context}: {reason}")
        if err == "COOLDOWN_ACTIVE":
            raise CircuitBreakerTrippedError(f"{context}: {reason}")
        if err == "LEASE_CONFLICT":
            raise LeaseConflictError(f"{context}: {reason}")
        if err in ("AUTHORITY_NOT_ACTIVE", "REQUEST_ID_CONFLICT"):
            raise RemoteStateError(f"{context}: {reason}")
        raise RemoteStateError(f"{context} failed (HTTP {status_code}): {reason}")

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
        Fetch persistent state from the single configured authority (D1 or private GitHub repo).
        Fails closed if remote state cannot be verified or fetched when remote mode is enabled.
        """
        if self._is_d1_mode():
            status_code, data = self._d1_post("/v1/admin/coord/state", {})
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 state read")
            return self._sync_from_d1_snapshot(data, preserve_epoch_guard=True)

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
        if self._is_d1_mode():
            status_code, data = self._d1_post("/v1/admin/coord/hashes", {"snapshotHashes": {key: sha256_hash}})
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 snapshot hash update")
            self.snapshot_hashes[key] = sha256_hash
            return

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
        if self._is_d1_mode():
            status_code, data = self._d1_post("/v1/admin/coord/hashes", {"semanticHashes": validated})
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 semantic hash update")
            self.semantic_hashes.update(validated)
            return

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
        if self._is_d1_mode():
            status_code, data = self._d1_post(
                "/v1/admin/coord/hashes",
                {"upsertPendingCycles": {cycle_id: copy.deepcopy(entry)}},
            )
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 pending cycle upsert")
            self.pending_cycles[cycle_id] = copy.deepcopy(entry)
            return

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
        if self._is_d1_mode():
            body: Dict[str, Any] = {}
            if validated:
                body["semanticHashes"] = validated
            if next_pending_entry is not None:
                body["upsertPendingCycles"] = {cycle_id: copy.deepcopy(next_pending_entry)}
            else:
                body["clearPendingCycles"] = [cycle_id]
            status_code, data = self._d1_post("/v1/admin/coord/hashes", body)
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 manifest dedup commit")
            self.semantic_hashes.update(validated)
            if next_pending_entry is not None:
                self.pending_cycles[cycle_id] = copy.deepcopy(next_pending_entry)
            else:
                self.pending_cycles.pop(cycle_id, None)
            return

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
        if self._is_d1_mode():
            status_code, data = self._d1_post("/v1/admin/coord/hashes", {"clearPendingCycles": [cycle_id]})
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 clear pending cycle")
            self.pending_cycles.pop(cycle_id, None)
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
        if self._is_d1_mode():
            status_code, data = self._d1_post(
                "/v1/admin/coord/lease/renew",
                {
                    "runnerId": self.runner_id,
                    "expectedEpoch": int(expected_epoch or 0),
                    "extensionSeconds": int(extension_seconds),
                },
            )
            if status_code != 200:
                self.active_lease = None
                self._raise_for_d1_error(status_code, data, "D1 lease renewal")
            self.active_lease = data.get("lease")
            self.remote_lease = self.active_lease
            self.lease_epoch = max(self.lease_epoch, int(data.get("leaseEpoch", 0) or 0))
            expires_at = self.active_lease.get("expires_at") if isinstance(self.active_lease, dict) else "unknown"
            logger.info("D1 lease renewed for runner %s until %s", self.runner_id, expires_at)
            return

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
        Acquires single-collector fenced lease with monotonic epoch, commits it via CAS/D1,
        and purges expired requests (>24h). Fails closed on conflict or remote error.
        """
        if self._is_d1_mode():
            status_code, data = self._d1_post(
                "/v1/admin/coord/lease/acquire",
                {
                    "runnerId": self.runner_id,
                    "ttlSeconds": int(self.lease_ttl_seconds),
                },
            )
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 lease acquisition")
            self._sync_from_d1_snapshot(data)
            self.lease_manager.acquire(
                runner_id=self.runner_id,
                epoch=self.lease_epoch,
                now=parse_utc_timestamp(self.active_lease.get("acquired_at")) if self.active_lease else None,
            )
            logger.info(
                "D1 lease acquired successfully for runner %s (epoch=%d) until %s",
                self.runner_id,
                self.lease_epoch,
                self.active_lease["expires_at"] if self.active_lease else "unknown",
            )
            return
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
        if self._is_d1_mode():
            if expected_epoch is None:
                self.active_lease = None
                self.lease_manager.release()
                return False
            payload: Dict[str, Any] = {
                "runnerId": self.runner_id,
                "expectedEpoch": int(expected_epoch),
            }
            try:
                status_code, data = self._d1_post("/v1/admin/coord/lease/release", payload)
                if status_code != 200:
                    logger.warning("D1 lease release returned HTTP %d: %s", status_code, data.get("reason"))
                    return False
                return bool(data.get("released", False))
            except Exception as e:
                logger.warning("Error releasing D1 lease: %s", e)
                return False
            finally:
                self.active_lease = None
                self.lease_manager.release()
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

    def record_cooldown(
        self,
        cooldown_seconds: int,
        reason: Optional[str] = None,
        *,
        trip_circuit_breaker: bool = False,
    ) -> None:
        """
        Persists cross-runner cooldown via CAS/D1 using max(existing, new) so concurrent
        writers never shorten an active cooldown or clobber lease/history/hashes.
        """
        if self._is_d1_mode():
            status_code, data = self._d1_post(
                "/v1/admin/coord/cooldown",
                {
                    "cooldownSeconds": max(1, int(cooldown_seconds)),
                    "reason": reason,
                    "tripCircuitBreaker": bool(trip_circuit_breaker),
                },
            )
            if status_code != 200:
                self._raise_for_d1_error(status_code, data, "D1 cooldown update")
            self.cooldown_until = data.get("cooldownUntilUtc")
            logger.warning(
                "Upstream source entered D1 cooldown until %s (duration %ds, reason: %s)",
                self.cooldown_until,
                cooldown_seconds,
                reason,
            )
            return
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
        if self._is_d1_mode():
            if not had_local_lease:
                raise LeaseConflictError(
                    f"Runner {self.runner_id} lost or does not hold lease ownership (no active lease). "
                    f"Cannot issue upstream request for {endpoint}."
                )
            path = "/v1/admin/coord/budget/reserve"
            payload = {
                "runnerId": self.runner_id,
                "expectedEpoch": int(expected_epoch or 0),
                "endpoint": endpoint,
                "requestId": uuid.uuid4().hex[:12],
            }
            status_code, data = self._d1_post(path, payload)
            retry_delay = data.get("retryAfterMs")
            if (
                status_code == 429
                and data.get("error") == "RATE_LIMITED"
                and type(retry_delay) is int
                and 0 < retry_delay <= 1000
            ):
                time.sleep(retry_delay / 1000)
                status_code, data = self._d1_post(path, payload)
            if status_code != 200:
                if data.get("error") == "LEASE_CONFLICT":
                    self.active_lease = None
                self._raise_for_d1_error(status_code, data, f"D1 budget reservation for {endpoint}")
            entry = data.get("entry")
            if isinstance(entry, dict):
                self.history.append(entry)
            return

        def mutator(state: Dict[str, Any], _attempt: int) -> Dict[str, Any]:
            now = datetime.now(timezone.utc)

            # Honor a latched breaker restored from D1 even after its timed cooldown expires.
            if state.get("circuit_breaker_tripped"):
                raise CircuitBreakerTrippedError("Source circuit breaker is latched in persistent state")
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
        """Safely merges local history, snapshot hashes, and cooldown into remote state via CAS (or refreshes D1)."""
        if self._is_d1_mode():
            # In D1 mode every request reservation commits transactionally before network I/O;
            # never overwrite authoritative D1 request history from local memory.
            if self.snapshot_hashes or self.semantic_hashes:
                body: Dict[str, Any] = {}
                if self.snapshot_hashes:
                    body["snapshotHashes"] = dict(self.snapshot_hashes)
                if self.semantic_hashes:
                    body["semanticHashes"] = dict(self.semantic_hashes)
                status_code, data = self._d1_post("/v1/admin/coord/hashes", body)
                if status_code != 200:
                    self._raise_for_d1_error(status_code, data, "D1 hash sync")
            self.load_remote_state()
            return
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

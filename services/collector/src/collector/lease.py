"""
Collector Lease Management.
Coordinates single-collector access across ephemeral GitHub runners and Cloudflare watchdog,
with monotonic fencing epochs and UTC-aware expiration validation.
"""

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
import uuid
from typing import Any, Dict, Optional, Tuple


class LeaseAcquisitionError(Exception):
    pass


def parse_utc_timestamp(value: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime, or None if invalid."""
    if not value or not isinstance(value, str):
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class FencedLease:
    """Immutable representation of a fenced collector lease with monotonic epoch."""

    owner: str
    epoch: int
    acquired_at: str
    expires_at: str

    @property
    def fencing_token(self) -> int:
        return self.epoch

    def to_dict(self) -> Dict[str, Any]:
        return {
            "owner": self.owner,
            "epoch": int(self.epoch),
            "fencing_token": int(self.epoch),
            "acquired_at": self.acquired_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> Optional["FencedLease"]:
        if not isinstance(data, dict):
            return None
        owner = data.get("owner")
        expires_at = data.get("expires_at")
        if not owner or not isinstance(owner, str) or not expires_at or not isinstance(expires_at, str):
            return None
        raw_epoch = data.get("epoch")
        if raw_epoch is None:
            raw_epoch = data.get("fencing_token", 0)
        try:
            epoch = int(raw_epoch)
        except (TypeError, ValueError):
            return None
        acquired_at = str(data.get("acquired_at") or "")
        return cls(
            owner=owner,
            epoch=epoch,
            acquired_at=acquired_at,
            expires_at=expires_at,
        )

    def expires_at_dt(self) -> Optional[datetime]:
        return parse_utc_timestamp(self.expires_at)

    def is_expired(self, now: Optional[datetime] = None) -> bool:
        now_utc = now or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        exp_dt = self.expires_at_dt()
        if exp_dt is None:
            return True
        return now_utc >= exp_dt

    def is_held_by(
        self,
        runner_id: str,
        expected_epoch: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        if self.owner != runner_id:
            return False
        if self.is_expired(now=now):
            return False
        if expected_epoch is not None and self.epoch != int(expected_epoch):
            return False
        return True


def next_lease_epoch(state: Dict[str, Any]) -> int:
    """Compute the next strictly monotonic fencing epoch from persistent state."""
    top_epoch = 0
    raw_top = state.get("lease_epoch", 0)
    try:
        top_epoch = int(raw_top or 0)
    except (TypeError, ValueError):
        top_epoch = 0

    lease_epoch = 0
    lease_data = state.get("lease")
    if isinstance(lease_data, dict):
        raw_lease_epoch = lease_data.get("epoch")
        if raw_lease_epoch is None:
            raw_lease_epoch = lease_data.get("fencing_token", 0)
        try:
            lease_epoch = int(raw_lease_epoch or 0)
        except (TypeError, ValueError):
            lease_epoch = 0

    return max(top_epoch, lease_epoch, 0) + 1


def can_acquire_lease(
    remote_lease_data: Optional[Dict[str, Any]],
    runner_id: str,
    now: Optional[datetime] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Determine whether `runner_id` may acquire or re-acquire the lease.
    Returns (allowed, denial_reason).
    """
    if not remote_lease_data:
        return True, None
    parsed = FencedLease.from_dict(remote_lease_data)
    if parsed is None:
        return True, None
    if parsed.is_expired(now=now):
        return True, None
    if parsed.owner != runner_id:
        return False, f"held by {parsed.owner} until {parsed.expires_at}"
    return True, None


def validate_lease_for_operation(
    remote_lease_data: Optional[Dict[str, Any]],
    runner_id: str,
    expected_epoch: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Tuple[bool, Optional[str], Optional[FencedLease]]:
    """
    Validate that the authoritative lease is active, owned by `runner_id`,
    and matches `expected_epoch` when supplied.
    Returns (is_valid, failure_code, parsed_lease).
    failure_code is one of: 'missing', 'owner_mismatch', 'expired', 'epoch_mismatch'.
    """
    parsed = FencedLease.from_dict(remote_lease_data)
    if parsed is None:
        return False, "missing", None
    if parsed.owner != runner_id:
        return False, "owner_mismatch", parsed
    if parsed.is_expired(now=now):
        return False, "expired", parsed
    if expected_epoch is not None and parsed.epoch != int(expected_epoch):
        return False, "epoch_mismatch", parsed
    return True, None, parsed


class CollectorLease:
    def __init__(self, lease_id: str = "PSX_COLLECTOR", ttl_seconds: int = 300):
        self.lease_id = lease_id
        self.ttl_seconds = ttl_seconds
        self.current_token: Optional[str] = None
        self.owner: Optional[str] = None
        self.epoch: int = 0
        self.acquired_at: Optional[datetime] = None
        self.expires_at: Optional[datetime] = None

    def acquire(
        self,
        runner_id: Optional[str] = None,
        epoch: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> str:
        """
        Acquire lease locally with a unique owner token and monotonic epoch.
        """
        now_utc = now or datetime.now(timezone.utc)
        self.owner = runner_id or f"runner-{uuid.uuid4().hex[:8]}"
        self.current_token = self.owner
        self.epoch = int(epoch) if epoch is not None else (self.epoch + 1)
        self.acquired_at = now_utc
        self.expires_at = now_utc + timedelta(seconds=self.ttl_seconds)
        return self.current_token

    def to_fenced_lease(self) -> Optional[FencedLease]:
        if not self.owner or not self.acquired_at or not self.expires_at:
            return None
        return FencedLease(
            owner=self.owner,
            epoch=self.epoch,
            acquired_at=self.acquired_at.isoformat(),
            expires_at=self.expires_at.isoformat(),
        )

    def is_valid(
        self,
        expected_owner: Optional[str] = None,
        expected_epoch: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        if not self.expires_at or not self.current_token:
            return False
        now_utc = now or datetime.now(timezone.utc)
        if now_utc >= self.expires_at:
            return False
        if expected_owner is not None and self.owner != expected_owner:
            return False
        if expected_epoch is not None and self.epoch != int(expected_epoch):
            return False
        return True

    def release(self) -> None:
        self.current_token = None
        self.owner = None
        self.acquired_at = None
        self.expires_at = None

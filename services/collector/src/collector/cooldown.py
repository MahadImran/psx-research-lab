"""
Circuit Breaker and Cooldown Manager.
Respects 429 Too Many Requests, 503 Service Unavailable, and Retry-After headers.
Never rotates proxies or bypasses blocks.
"""

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import fcntl
import json
import logging
import math
import os
import tempfile
from typing import Any, Iterator, Optional

from .lease import parse_utc_timestamp

logger = logging.getLogger(__name__)


class CircuitBreakerTrippedError(Exception):
    """Raised when an upstream request is attempted while the source is in cooldown."""
    pass


def parse_retry_after_seconds(value: Optional[str]) -> Optional[int]:
    """Parse an HTTP Retry-After header (integer seconds or HTTP-date) into non-negative seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return None
        return max(0, int(math.ceil(value)))
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    else:
        target = target.astimezone(timezone.utc)
    delta = (target - datetime.now(timezone.utc)).total_seconds()
    return max(0, int(math.ceil(delta)))


class CooldownManager:
    def __init__(
        self,
        default_cooldown_seconds: int = 300,
        max_consecutive_errors: int = 3,
        state_file: Optional[str] = None,
        coordinator: Optional[Any] = None,
    ):
        self.default_cooldown_seconds = default_cooldown_seconds
        self.max_consecutive_errors = max_consecutive_errors
        self.state_file = state_file or os.path.expanduser("~/.psx_cooldown_state.json")
        self.coordinator = coordinator
        self.consecutive_errors = 0
        self.cooldown_until: Optional[datetime] = None
        self._load_state()

    @staticmethod
    def _ensure_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @contextmanager
    def _lock_file(self) -> Iterator[None]:
        abs_path = os.path.abspath(self.state_file)
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        lock_path = f"{abs_path}.lock"
        with open(lock_path, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _load_state(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with self._lock_file():
                if not os.path.exists(self.state_file):
                    return
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self.consecutive_errors = int(data.get("consecutive_errors", 0) or 0)
                    cu = data.get("cooldown_until")
                    self.cooldown_until = parse_utc_timestamp(cu) if cu else None
        except Exception as e:
            logger.warning("Failed to load cooldown state from %s: %s", self.state_file, e)

    def _save_state(self) -> None:
        try:
            with self._lock_file():
                abs_path = os.path.abspath(self.state_file)
                target_dir = os.path.dirname(abs_path)
                os.makedirs(target_dir, exist_ok=True)
                tmp_path: Optional[str] = None
                payload = {
                    "consecutive_errors": self.consecutive_errors,
                    "cooldown_until": (
                        self._ensure_utc(self.cooldown_until).isoformat()
                        if self.cooldown_until
                        else None
                    ),
                }
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        dir=target_dir,
                        prefix=".cooldown_state_",
                        suffix=".tmp",
                        delete=False,
                    ) as tf:
                        tmp_path = tf.name
                        json.dump(payload, tf, indent=2)
                        tf.flush()
                        os.fsync(tf.fileno())
                    os.replace(tmp_path, abs_path)
                finally:
                    if tmp_path and os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
        except Exception as e:
            logger.warning("Failed to save cooldown state to %s: %s", self.state_file, e)

    def is_in_cooldown(self) -> bool:
        if self.coordinator and hasattr(self.coordinator, "is_in_cooldown") and self.coordinator.is_in_cooldown():
            return True
        if not self.cooldown_until:
            return False
        now = datetime.now(timezone.utc)
        cu_utc = self._ensure_utc(self.cooldown_until)
        if now < cu_utc:
            return True
        # Cooldown expired
        self.cooldown_until = None
        self._save_state()
        return False

    def remaining_cooldown_seconds(self) -> float:
        coord_rem = 0.0
        if self.coordinator and hasattr(self.coordinator, "get_remaining_cooldown_seconds"):
            coord_rem = self.coordinator.get_remaining_cooldown_seconds()
        if not self.cooldown_until:
            return coord_rem
        now = datetime.now(timezone.utc)
        cu_utc = self._ensure_utc(self.cooldown_until)
        local_rem = max(0.0, (cu_utc - now).total_seconds())
        return max(local_rem, coord_rem)

    def check_preflight(self) -> None:
        """Call before attempting an upstream request. Raises if cooled down."""
        if self.is_in_cooldown():
            raise CircuitBreakerTrippedError(
                f"Source circuit breaker is active! Cooldown remaining: {self.remaining_cooldown_seconds():.1f}s"
            )

    def record_success(self) -> None:
        """Reset consecutive error count on successful upstream response."""
        self.consecutive_errors = 0
        self.cooldown_until = None
        self._save_state()

    def record_error(
        self,
        status_code: int,
        retry_after: Optional[int] = None,
        reason: Optional[str] = None
    ) -> None:
        """Record upstream error and calculate cooldown."""
        self.consecutive_errors += 1
        now = datetime.now(timezone.utc)
        parsed_retry_after = parse_retry_after_seconds(retry_after) if retry_after is not None else None

        cooldown_sec = 0
        if status_code == 429:
            # Respect Retry-After if provided, else use default
            cooldown_sec = parsed_retry_after if (parsed_retry_after and parsed_retry_after > 0) else self.default_cooldown_seconds
        elif status_code == 503:
            cooldown_sec = parsed_retry_after if (parsed_retry_after and parsed_retry_after > 0) else self.default_cooldown_seconds
        elif status_code == 404:
            # Missing resource / endpoint does not indicate server-wide outage
            self.consecutive_errors = max(0, self.consecutive_errors - 1)
        elif self.consecutive_errors >= self.max_consecutive_errors:
            # Exponential backoff for generic errors
            cooldown_sec = min(3600, self.default_cooldown_seconds * (2 ** (self.consecutive_errors - self.max_consecutive_errors)))

        if cooldown_sec > 0:
            new_until = now + timedelta(seconds=cooldown_sec)
            if self.cooldown_until is not None:
                existing_utc = self._ensure_utc(self.cooldown_until)
                self.cooldown_until = max(existing_utc, new_until)
            else:
                self.cooldown_until = new_until

        # Persist local state before/regardless of coordinator propagation
        self._save_state()

        if cooldown_sec > 0 and self.coordinator and hasattr(self.coordinator, "record_cooldown"):
            try:
                self.coordinator.record_cooldown(cooldown_sec, reason=reason)
            except Exception as e:
                logger.warning("Failed to propagate cooldown to coordinator: %s", e)

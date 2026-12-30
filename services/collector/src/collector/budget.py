"""
Upstream Request Budget and Safety Fuse.
Enforces the strict contract: <= 250 source requests per rolling 24 hours.
Persistent, lock-safe (fcntl.flock + atomic replace), and fail-closed:
if the budget is exhausted or state cannot be verified/persisted, further network requests are prohibited.
"""

from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import fcntl
import json
import os
import tempfile
from typing import Dict, Iterator, List, Optional

from .lease import parse_utc_timestamp


class BudgetExceededError(Exception):
    """Raised when the 24h upstream request limit is reached or exceeded."""
    pass


class RequestBudgetManager:
    """Manages persistent upstream request allocations across runs."""

    def __init__(
        self,
        daily_limit: int = 250,
        state_file: Optional[str] = None,
    ):
        self.daily_limit = daily_limit
        self.state_file = state_file or os.path.expanduser("~/.psx_budget_state.json")
        self.history: List[Dict[str, str]] = []
        self._load_state()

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

    def _read_state_unlocked(self) -> List[Dict[str, str]]:
        if not os.path.exists(self.state_file):
            return []
        with open(self.state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Invalid budget state format in {self.state_file}: expected JSON object.")
        history = data.get("history", [])
        if not isinstance(history, list):
            raise ValueError(f"Invalid budget history format in {self.state_file}: expected list.")
        return history

    def _write_state_atomic_unlocked(self, history: List[Dict[str, str]]) -> None:
        abs_path = os.path.abspath(self.state_file)
        target_dir = os.path.dirname(abs_path)
        os.makedirs(target_dir, exist_ok=True)
        tmp_path: Optional[str] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_dir,
                prefix=".budget_state_",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                json.dump({"history": history}, tf, indent=2)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, abs_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def _load_state(self) -> None:
        with self._lock_file():
            self.history = self._read_state_unlocked()

    def _save_state(self) -> None:
        with self._lock_file():
            self._write_state_atomic_unlocked(self.history)

    def _purge_old_records(self, now: datetime) -> None:
        now_utc = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        cutoff = now_utc - timedelta(hours=24)
        cutoff_iso = cutoff.isoformat()
        filtered: List[Dict[str, str]] = []
        for record in self.history:
            if not isinstance(record, dict):
                continue
            ts_str = record.get("timestamp", "")
            ts_dt = parse_utc_timestamp(ts_str)
            if ts_dt is not None:
                if ts_dt >= cutoff:
                    filtered.append(record)
            elif ts_str >= cutoff_iso:
                filtered.append(record)
        self.history = filtered

    def get_used_count(self) -> int:
        with self._lock_file():
            self.history = self._read_state_unlocked()
            now = datetime.now(timezone.utc)
            self._purge_old_records(now)
            return len(self.history)

    def get_remaining_count(self) -> int:
        return max(0, self.daily_limit - self.get_used_count())

    def can_request(self, count: int = 1) -> bool:
        return self.get_remaining_count() >= count

    def record_request(self, endpoint: str) -> None:
        """Reserve a request slot under file lock with atomic persistence. Fails closed if budget exceeded."""
        with self._lock_file():
            self.history = self._read_state_unlocked()
            now = datetime.now(timezone.utc)
            self._purge_old_records(now)
            if len(self.history) >= self.daily_limit:
                raise BudgetExceededError(
                    f"Rolling 24h upstream budget limit ({self.daily_limit}) reached! Refusing request to {endpoint}."
                )
            updated = list(self.history)
            updated.append({
                "timestamp": now.isoformat(),
                "endpoint": endpoint,
            })
            self._write_state_atomic_unlocked(updated)
            self.history = updated

    def reset_for_testing(self) -> None:
        """Helper for unit tests."""
        self.history = []
        for path in (self.state_file, f"{os.path.abspath(self.state_file)}.lock"):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

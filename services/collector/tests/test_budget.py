import concurrent.futures
from datetime import datetime, timezone, timedelta
import json
import os
import sys
from unittest.mock import patch
import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../src")))

from collector.budget import RequestBudgetManager, BudgetExceededError


def test_budget_exhaustion_and_fail_closed(tmp_path):
    state_file = str(tmp_path / "budget_test.json")
    # Set tiny limit of 3 requests
    manager = RequestBudgetManager(daily_limit=3, state_file=state_file)

    assert manager.get_remaining_count() == 3
    assert manager.can_request(1) is True

    manager.record_request("/symbols")
    manager.record_request("/snapshot")
    manager.record_request("/indices")

    assert manager.get_used_count() == 3
    assert manager.get_remaining_count() == 0
    assert manager.can_request(1) is False

    # 4th request must raise BudgetExceededError
    with pytest.raises(BudgetExceededError) as exc_info:
        manager.record_request("/eod/OGDC")

    assert "Rolling 24h upstream budget limit (3) reached" in str(exc_info.value)


def test_budget_249_allowed_and_250_blocked_boundary(tmp_path):
    state_file = str(tmp_path / "budget_250.json")
    now = datetime.now(timezone.utc)
    seed_history = [
        {"timestamp": (now - timedelta(minutes=i)).isoformat(), "endpoint": f"/req/{i}"}
        for i in range(249)
    ]
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump({"history": seed_history}, f)

    manager = RequestBudgetManager(daily_limit=250, state_file=state_file)
    assert manager.get_used_count() == 249
    assert manager.get_remaining_count() == 1
    assert manager.can_request(1) is True

    # 250th request must succeed
    manager.record_request("/req/250")
    assert manager.get_used_count() == 250
    assert manager.get_remaining_count() == 0
    assert manager.can_request(1) is False

    # 251st request must fail closed
    with pytest.raises(BudgetExceededError):
        manager.record_request("/req/251")


def test_budget_atomic_write_crash_preserves_prior_valid_json(tmp_path):
    state_file = str(tmp_path / "budget_crash.json")
    manager = RequestBudgetManager(daily_limit=10, state_file=state_file)
    manager.record_request("/initial-1")
    manager.record_request("/initial-2")

    with open(state_file, "r", encoding="utf-8") as f:
        prior_content = f.read()

    # Simulate crash right before os.replace commits the temp file
    with patch("collector.budget.os.replace", side_effect=OSError("simulated power loss")):
        with pytest.raises(OSError):
            manager.record_request("/crashed-3")

    # Prior valid JSON must remain completely intact and readable
    with open(state_file, "r", encoding="utf-8") as f:
        after_content = f.read()
    assert after_content == prior_content
    parsed = json.loads(after_content)
    assert len(parsed["history"]) == 2
    assert [h["endpoint"] for h in parsed["history"]] == ["/initial-1", "/initial-2"]

    # No orphaned temp files left behind
    leftover_tmps = [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]
    assert leftover_tmps == []


def test_budget_concurrent_writers_flock_consistency(tmp_path):
    state_file = str(tmp_path / "budget_concurrent.json")

    def worker(idx: int) -> bool:
        mgr = RequestBudgetManager(daily_limit=20, state_file=state_file)
        try:
            mgr.record_request(f"/worker/{idx}")
            return True
        except BudgetExceededError:
            return False

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(30)))

    assert results.count(True) == 20
    assert results.count(False) == 10

    verifier = RequestBudgetManager(daily_limit=20, state_file=state_file)
    assert verifier.get_used_count() == 20
    assert verifier.get_remaining_count() == 0


def test_budget_corrupt_json_fails_closed(tmp_path):
    state_file = str(tmp_path / "budget_corrupt.json")
    with open(state_file, "w", encoding="utf-8") as f:
        f.write("{corrupt-json")

    with pytest.raises(json.JSONDecodeError):
        RequestBudgetManager(daily_limit=250, state_file=state_file)

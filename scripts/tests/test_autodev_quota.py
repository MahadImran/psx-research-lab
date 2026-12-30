import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import autodev_quota as q

UTC = timezone.utc


def future(days=0, hours=1):
    return datetime.now(UTC) + timedelta(days=days, hours=hours)


def agy_fixture():
    """Minimal synthetic payload of documented command, observed fields."""
    return {
        "status": "SUCCESS", "num_turns": 0,
        "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"window": "weekly", "remaining_fraction": .78, "reset_time": future(days=5).isoformat()},
                {"window": "5h", "remaining_fraction": .1493, "reset_time": future().isoformat()},
            ]},
            {"name": "Claude and GPT models", "buckets": [
                {"window": "weekly", "remaining_fraction": 1},
                {"window": "5h", "remaining_fraction": 1},
            ]},
        ]}}
    }


def codex_fixture():
    account = {"account": {"type": "chatgpt", "email": "redact@example.test", "planType": "plus"},
               "requiresOpenaiAuth": True}
    base = {
        "limitId": "codex",
        "primary": {"usedPercent": 7, "windowDurationMins": 300, "resetsAt": int(future().timestamp())},
        "secondary": {"usedPercent": 1, "windowDurationMins": 10080, "resetsAt": int(future(days=6).timestamp())},
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        "rateLimitReachedType": None,
    }
    return account, {"rateLimits": base, "rateLimitsByLimitId": {"codex": copy.deepcopy(base)}}


class QuotaParsing(unittest.TestCase):
    def test_agy_min_includes_two_windows_and_model_groups(self):
        result = q.parse_agy(agy_fixture())
        self.assertEqual(result["state"], "OK")
        self.assertAlmostEqual(result["remaining"], 14.93)
        self.assertEqual(len(result["windows"]), 4)
        self.assertTrue(result["reset_at"].endswith("Z"))

    def test_agy_other_group_tighter(self):
        payload = agy_fixture()
        payload["command"]["data"]["groups"][1]["buckets"][0].update(
            remaining_fraction=.05, reset_time=future(days=3).isoformat())
        self.assertEqual(q.parse_agy(payload)["remaining"], 5)

    def test_agy_incomplete_group_or_invalid_fraction_fails(self):
        base = agy_fixture()
        for modified in [
            {"status": "SUCCESS", "command": {"name": "usage"}},
            {"status": "FAILURE"},
            [],
        ]:
            self.assertEqual(q.parse_agy(modified)["state"], "UNKNOWN")
        for invalid in (True, "0.9", 1.1, -0.1, float("nan"), None):
            payload = copy.deepcopy(base)
            payload["command"]["data"]["groups"][0]["buckets"][1]["remaining_fraction"] = invalid
            self.assertEqual(q.parse_agy(payload)["state"], "UNKNOWN")

    def test_agy_missing_weekly_and_reset_rejected(self):
        base = agy_fixture()
        missing = copy.deepcopy(base)
        missing["command"]["data"]["groups"][0]["buckets"].pop()
        self.assertEqual(q.parse_agy(missing)["state"], "UNKNOWN")
        del base["command"]["data"]["groups"][0]["buckets"][0]["reset_time"]
        self.assertEqual(q.parse_agy(base)["state"], "UNKNOWN")

    def test_agy_epoch_zero_only_for_unused_window(self):
        payload = agy_fixture()
        group = payload["command"]["data"]["groups"][1]
        group["buckets"][0]["reset_time"] = "1970-01-01T00:00:00Z"
        self.assertEqual(q.parse_agy(payload)["state"], "OK")
        group["buckets"][0]["remaining_fraction"] = .8
        self.assertEqual(q.parse_agy(payload)["state"], "UNKNOWN")

    def test_agy_disabled_bucket_never_available(self):
        payload = agy_fixture()
        group = payload["command"]["data"]["groups"][0]
        group["buckets"][0]["disabled"] = True
        self.assertEqual(q.parse_agy(payload)["remaining"], 0)

    def test_agy_entirely_disabled_other_group_does_not_block_gemini(self):
        payload = agy_fixture()
        for row in payload["command"]["data"]["groups"][1]["buckets"]:
            row["disabled"] = True
        result = q.parse_agy(payload)
        self.assertEqual(result["state"], "OK")
        self.assertAlmostEqual(result["remaining"], 14.93)
        self.assertEqual(len(result["windows"]), 2)

    def test_codex_auth_two_windows_and_sanitization(self):
        account, limits = codex_fixture()
        result = q.parse_codex(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 93)
        self.assertEqual(len(result["windows"]), 2)
        self.assertNotIn("redact@example.test", json.dumps(result))

    def test_codex_api_key_login_not_authorized(self):
        account, limits = codex_fixture()
        account["account"]["type"] = "apiKey"
        self.assertEqual(q.parse_codex(account, limits)["state"], "AUTH_REQUIRED")

    def test_codex_paid_credit_not_authorized(self):
        account, limits = codex_fixture()
        for metadata in ({"hasCredits": True, "unlimited": False, "balance": "20"}, {
            "hasCredits": False, "unlimited": True}, {"hasCredits": False, "unlimited": False, "balance": "20"}):
            copy_limits = copy.deepcopy(limits)
            for row in (copy_limits["rateLimits"], copy_limits["rateLimitsByLimitId"]["codex"]):
                row["credits"] = metadata
            result = q.parse_codex(account, copy_limits)
            self.assertEqual(result["state"], "BILLING_BLOCKED")
            self.assertIsNone(result["remaining"])
            self.assertEqual([window["remaining"] for window in result["windows"]], [93, 99])
        limits["rateLimits"]["credits"] = "malformed"
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")

    def test_codex_optional_credits_observation_requires_manual_preflight(self):
        account, limits = codex_fixture()
        for row in (limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]):
            row["credits"] = None
        result = q.parse_codex(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertIn("owner billing preflight required", result["billing_observation"])

    def test_codex_paid_credits_in_duplicate_view_not_ignored(self):
        account, limits = codex_fixture()
        limits["rateLimits"]["credits"] = {"hasCredits": True, "unlimited": False, "balance": "100"}
        self.assertEqual(q.parse_codex(account, limits)["state"], "BILLING_BLOCKED")

    def test_codex_explicit_baseline_exhaustion(self):
        account, limits = codex_fixture()
        for row in (limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]):
            row["primary"]["usedPercent"] = 100
            row["rateLimitReachedType"] = "rate_limit_reached"
        limits["ordinaryUsageAllowed"] = False
        result = q.parse_codex(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["reason"], "baseline quota exhausted")

    def test_codex_weekly_bottleneck_and_inconsistent_snapshot(self):
        account, limits = codex_fixture()
        limits["rateLimitsByLimitId"]["codex"]["secondary"]["usedPercent"] = 96
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")
        limits["rateLimits"]["secondary"]["usedPercent"] = 96
        self.assertEqual(q.parse_codex(account, limits)["remaining"], 4)

    def test_codex_missing_weekly_or_stale_or_blocked(self):
        account, limits = codex_fixture()
        for snapshot in (limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]):
            snapshot["secondary"] = None
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")
        account, limits = codex_fixture()
        for snapshot in (limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]):
            snapshot["primary"]["resetsAt"] = 1
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")
        account, limits = codex_fixture()
        limits["ordinaryUsageAllowed"] = False
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")

    def test_agy_settings_explicit_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            for setting in ({"useG1Credits": True}, {"useG1Credits": "false"}):
                path.write_text(json.dumps(setting))
                with self.assertRaises(q.ProbeError):
                    q._agy_settings_safe(path)
            path.write_text('{"useG1Credits":false,"modelProvider":""}')
            q._agy_settings_safe(path)
            path.write_text('{}')
            q._agy_settings_safe(path)
            path.write_text('{"useG1Credits":false,"modelProvider":"gemini"}')
            with self.assertRaises(q.ProbeError):
                q._agy_settings_safe(path)

    def test_env_strips_payment_auth_but_keeps_path(self):
        with patch.dict(os.environ, {"CODEX_API_KEY": "not-real", "GEMINI_API_KEY": "not-real", "OPENAI_BASE_URL": "fake", "HOME": "/home/example"}):
            env = q.safe_env()
        self.assertNotIn("CODEX_API_KEY", env)
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertNotIn("OPENAI_BASE_URL", env)
        self.assertEqual(env["HOME"], "/home/example")

    def test_unknown_cli_fails_closed(self):
        self.assertEqual(q.probe("codex", "/nonexistent/cli")["state"], "UNKNOWN")


class SubprocessAdapter(unittest.TestCase):
    def make_executable(self, root: Path, body: str):
        executable = root / "fake-cli"
        executable.write_text("#!" + sys.executable + "\n" + body)
        executable.chmod(0o700)
        return str(executable)

    def test_codex_handshake_only_read_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            account, limits = codex_fixture()
            script = self.make_executable(root, (
                "import json,sys\n"
                "assert sys.argv[1:] == ['app-server']\n"
                "expected=['initialize','initialized','account/read','account/rateLimits/read']\n"
                "replies={0:{},1:" + repr(account) + ",2:" + repr(limits) + "}\n"
                "for method in expected:\n"
                "  msg=json.loads(sys.stdin.readline()); assert msg['method']==method\n"
                "  if 'id' in msg: print(json.dumps({'id':msg['id'],'result':replies[msg['id']]}),flush=True)\n"
            ))
            self.assertEqual(q.probe("codex", script, 3)["remaining"], 93)

    def test_codex_timeout_reaped(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = self.make_executable(Path(tmp), "import time\ntime.sleep(30)\n")
            result = q.probe("codex", executable, .1)
            self.assertEqual(result["state"], "UNKNOWN")
            self.assertIn("timed out", result["reason"])

    def test_agy_auth_and_quota_subcommands_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable = self.make_executable(root,
                "import json,sys\n"
                "if sys.argv[1:] == ['login','--status']: sys.exit(0)\n"
                "assert sys.argv[1:] == ['usage','--json']\n"
                "print(json.dumps(" + repr(agy_fixture()) + "))\n"
            )
            with patch.object(q, "_agy_settings_safe"):
                result = q.probe("antigravity", executable, 3)
            self.assertEqual(result["state"], "OK")
            self.assertAlmostEqual(result["remaining"], 14.93)


if __name__ == "__main__":
    unittest.main()

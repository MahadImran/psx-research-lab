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


def credit_snapshots(limits):
    return limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]


def parse_authorized(account, limits):
    return q.parse_codex(account, limits, codex_credit_account=q._fingerprint(account["account"]))


def funded_wallet():
    return {"hasCredits": True, "unlimited": False, "balance": "123.45"}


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
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 93)
        self.assertEqual(len(result["windows"]), 2)
        self.assertNotIn("redact@example.test", json.dumps(result))

    def test_codex_api_key_login_not_authorized(self):
        account, limits = codex_fixture()
        account["account"]["type"] = "apiKey"
        self.assertEqual(q.parse_codex(account, limits)["state"], "AUTH_REQUIRED")

    def test_codex_blocks_without_matching_authorization_even_if_balance_is_zero(self):
        account, limits = codex_fixture()
        for authorization in (None, q._fingerprint({"email": "different@example.test"}), "invalid-☃"):
            with self.subTest(authorization_present=authorization is not None):
                result = q.parse_codex(account, limits, codex_credit_account=authorization)
                self.assertEqual(result["state"], "BILLING_BLOCKED")
                self.assertIsNone(result["remaining"])
                self.assertEqual([window["remaining"] for window in result["windows"]], [93, 99])
                self.assertFalse(result["credit_fallback"])

    def test_known_finite_credits_do_not_block_included_allowance_for_authorized_account(self):
        account, limits = codex_fixture()
        for row in credit_snapshots(limits):
            row["credits"] = funded_wallet()
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 93)
        self.assertTrue(result["credit_fallback"])
        self.assertNotIn("123.45", json.dumps(result))
        self.assertNotIn(q._fingerprint(account["account"]), json.dumps(result))

    def test_known_finite_credits_can_continue_when_included_quota_is_exhausted(self):
        account, limits = codex_fixture()
        for row in credit_snapshots(limits):
            row["credits"] = funded_wallet()
            row["primary"]["usedPercent"] = 100
            row["rateLimitReachedType"] = "rate_limit_reached"
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 0)
        self.assertTrue(result["credit_fallback"])

    def test_credit_backing_keeps_the_real_remaining_percentage_at_the_reserve(self):
        account, limits = codex_fixture()
        for row in credit_snapshots(limits):
            row["credits"] = funded_wallet()
            row["primary"]["usedPercent"] = 86
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 14)
        self.assertTrue(result["credit_fallback"])

    def test_unobservable_balance_and_reset_credits_cannot_authorize_credit_fallback(self):
        account, limits = codex_fixture()
        for row in credit_snapshots(limits):
            row["credits"] = None
            row["primary"]["usedPercent"] = 100
        limits["rateLimitResetCredits"] = {"availableCount": 2}
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 0)
        self.assertFalse(result["credit_fallback"])
        self.assertIn("credits-unobservable", result["billing_observation"])

    def test_codex_duplicate_views_with_different_wallet_status_fail_closed(self):
        account, limits = codex_fixture()
        limits["rateLimits"]["credits"] = funded_wallet()
        self.assertEqual(parse_authorized(account, limits)["state"], "BILLING_BLOCKED")

    def test_codex_unbounded_or_inconsistent_credit_metadata_fails_closed(self):
        account, limits = codex_fixture()
        for metadata in (
            {"hasCredits": True, "unlimited": True},
            {"hasCredits": True, "unlimited": False, "balance": "NaN"},
            {"hasCredits": False, "unlimited": False, "balance": "100"},
            {"hasCredits": True, "unlimited": False, "balance": "0"},
            "malformed",
        ):
            with self.subTest(metadata=metadata):
                for row in credit_snapshots(limits):
                    row["credits"] = metadata
                result = parse_authorized(account, limits)
                self.assertEqual(result["state"], "BILLING_BLOCKED")
                self.assertFalse(result["credit_fallback"])

    def test_codex_enabled_reload_overrides_local_authorization(self):
        account, limits = codex_fixture()
        limits["rateLimits"]["credits"]["autoReloadEnabled"] = True
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "BILLING_BLOCKED")
        self.assertIn("automatic reload", result["reason"])
        self.assertFalse(result["credit_fallback"])

    def test_account_limit_and_other_meters_do_not_authorize_credit_fallback(self):
        account, limits = codex_fixture()
        for row in credit_snapshots(limits):
            row["credits"] = funded_wallet()
            row["primary"]["usedPercent"] = 100
            row["rateLimitReachedType"] = "workspace_member_usage_limit_reached"
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertFalse(result["credit_fallback"])
        for row in credit_snapshots(limits):
            row["rateLimitReachedType"] = "rate_limit_reached"
        other = copy.deepcopy(limits["rateLimits"])
        other["limitId"] = "model-meter"
        other["primary"]["usedPercent"] = 75
        limits["rateLimitsByLimitId"]["model-meter"] = other
        self.assertFalse(parse_authorized(account, limits)["credit_fallback"])
        other["primary"]["usedPercent"] = 74
        self.assertTrue(parse_authorized(account, limits)["credit_fallback"])
        limits["rateLimits"]["individualLimit"] = {"remainingPercent": 0}
        self.assertEqual(parse_authorized(account, limits)["state"], "BILLING_BLOCKED")

    def test_codex_explicit_baseline_exhaustion(self):
        account, limits = codex_fixture()
        for row in (limits["rateLimits"], limits["rateLimitsByLimitId"]["codex"]):
            row["primary"]["usedPercent"] = 100
            row["rateLimitReachedType"] = "rate_limit_reached"
        limits["ordinaryUsageAllowed"] = False
        result = parse_authorized(account, limits)
        self.assertEqual(result["state"], "OK")
        self.assertEqual(result["remaining"], 0)
        self.assertEqual(result["reason"], "baseline quota exhausted")

    def test_codex_weekly_bottleneck_and_inconsistent_snapshot(self):
        account, limits = codex_fixture()
        limits["rateLimitsByLimitId"]["codex"]["secondary"]["usedPercent"] = 96
        self.assertEqual(q.parse_codex(account, limits)["state"], "UNKNOWN")
        limits["rateLimits"]["secondary"]["usedPercent"] = 96
        self.assertEqual(parse_authorized(account, limits)["remaining"], 4)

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
                with self.assertRaises(q.ProbeError) as error:
                    q._agy_settings_safe(path)
                self.assertEqual(error.exception.state, "BILLING_BLOCKED")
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

    def test_codex_prefers_bundled_cli_but_honors_explicit_and_portable_cli(self):
        executables = {q.CODEX_APP: q.CODEX_APP, "codex": "/portable/bin/codex",
                       "/explicit/bin/codex": "/explicit/bin/codex"}
        with patch.object(q.shutil, "which", side_effect=executables.get):
            self.assertEqual(q.resolve_cli("codex"), q.CODEX_APP)
            self.assertEqual(q.resolve_cli("codex", "/explicit/bin/codex"), "/explicit/bin/codex")
            self.assertIsNone(q.resolve_cli("codex", "/missing/bin/codex"))
            del executables[q.CODEX_APP]
            self.assertEqual(q.resolve_cli("codex"), "/portable/bin/codex")

    def test_codex_prefers_sol_and_checks_the_requested_effort(self):
        preferred = {"model": q.CODEX_PREFERRED_MODEL, "hidden": False, "supportedReasoningEfforts": [
            {"reasoningEffort": value} for value in ("low", "medium", "high")
        ]}
        catalog = {"data": [
            preferred,
            {"model": "other-model", "hidden": False, "isDefault": True,
             "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
        ]}
        for effort in ("low", "medium", "high"):
            self.assertEqual(q._catalog_model(catalog, "other-model", effort), "gpt-6.2-sol")
        preferred["hidden"] = True
        self.assertEqual(q._catalog_model(catalog, "other-model", "medium"), "other-model")
        with self.assertRaises(q.ProbeError):
            q._catalog_model(catalog, None, "medium")
        with self.assertRaises(q.ProbeError):
            q._catalog_model(catalog, "other-model", "high")
        preferred["hidden"] = False
        preferred["supportedReasoningEfforts"] = ["medium"]
        with self.assertRaises(q.ProbeError):
            q._catalog_model(catalog, "other-model", "medium")
        catalog["data"].append({"model": "--malformed", "hidden": False})
        with self.assertRaises(q.ProbeError):
            q._catalog_model(catalog, "other-model", "medium")

    def test_codex_rejects_unsafe_fallback_or_unapproved_effort_without_cli(self):
        with patch.object(q, "resolve_cli") as resolve:
            for options in ({"fallback": "--override"}, {"effort": "ultra"}, {"effort": []}):
                with self.assertRaises(q.ProbeError):
                    q.codex_account_model(**options)
        resolve.assert_not_called()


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
            config = {"config": {"model_provider": "openai", "forced_login_method": "chatgpt",
                                 "chatgpt_base_url": "https://chatgpt.com/backend-api/"}}
            script = self.make_executable(root, (
                "import json,sys\n"
                "assert sys.argv[1:] == " + repr(["app-server", *q.CODEX_SUBSCRIPTION_CONFIG]) + "\n"
                "expected=['initialize','initialized','config/read','account/read','account/rateLimits/read']\n"
                "replies=" + repr({0: {}, 1: config, 2: account, 3: limits}) + "\n"
                "for method in expected:\n"
                "  msg=json.loads(sys.stdin.readline()); assert msg['method']==method\n"
                "  if method == 'account/read': assert msg['params'] == {'refreshToken':False}\n"
                "  if 'id' in msg: print(json.dumps({'id':msg['id'],'result':replies[msg['id']]}),flush=True)\n"
            ))
            fingerprint = q.codex_account_fingerprint(script, 3)
            self.assertEqual(q.probe("codex", script, 3, codex_credit_account=fingerprint)["remaining"], 93)

    def test_codex_configured_alternate_endpoint_blocks_account_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = {"config": {"model_provider": "openai", "forced_login_method": "chatgpt",
                                 "openai_base_url": "https://example.invalid"}}
            script = self.make_executable(Path(tmp), (
                "import json,sys\n"
                "replies=" + repr({0: {}, 1: config}) + "\n"
                "for method in ('initialize','initialized','config/read'):\n"
                "  msg=json.loads(sys.stdin.readline()); assert msg['method']==method\n"
                "  if 'id' in msg: print(json.dumps({'id':msg['id'],'result':replies[msg['id']]}),flush=True)\n"
            ))
            result = q.probe("codex", script, 3)
            self.assertEqual(result["state"], "BILLING_BLOCKED")
            self.assertIn("endpoint override", result["reason"])

    def test_codex_model_is_resolved_with_read_only_account_and_catalog_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            account, _ = codex_fixture()
            config = {"config": {"model_provider": "openai", "forced_login_method": "chatgpt",
                                 "model": "not-advertised"}}
            catalog = {"data": [
                {"model": "gpt-6.2-sol", "hidden": False, "isDefault": False,
                 "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
                {"model": "explicit-fallback", "hidden": False, "isDefault": True,
                 "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
            ]}
            script = self.make_executable(Path(tmp), (
                "import json,sys\n"
                "replies=" + repr({0: {}, 1: config, 2: account, 3: catalog}) + "\n"
                "for method in ('initialize','initialized','config/read','account/read','model/list'):\n"
                "  msg=json.loads(sys.stdin.readline()); assert msg['method']==method\n"
                "  if method == 'model/list': assert msg['params']['includeHidden'] is False\n"
                "  if 'id' in msg: print(json.dumps({'id':msg['id'],'result':replies[msg['id']]}),flush=True)\n"
            ))
            self.assertEqual(q.codex_account_model(script, 3, effort="high"), "gpt-6.2-sol")
            self.assertEqual(q.codex_account_model(script, 3, fallback="explicit-fallback"), "explicit-fallback")
            with self.assertRaises(q.ProbeError):
                q.codex_account_model(script, 3)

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
                "assert sys.argv[1:3] == ['--no-server','--settings']\n"
                "assert json.loads(sys.argv[3]) == {'useG1Credits': False, 'allowNonWorkspaceAccess': False}\n"
                "assert sys.argv[4:] == ['usage','--json']\n"
                "print(json.dumps(" + repr(agy_fixture()) + "))\n"
            )
            with patch.object(q, "_agy_settings_safe"):
                result = q.probe("antigravity", executable, 3)
            self.assertEqual(result["state"], "OK")
            self.assertAlmostEqual(result["remaining"], 14.93)
            self.assertIn("no-credits override", result["billing_observation"])

    def test_agy_unsupported_credits_override_blocks_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = self.make_executable(Path(tmp),
                "import sys\n"
                "sys.exit(0 if sys.argv[1:] == ['login','--status'] else 2)\n"
            )
            with patch.object(q, "_agy_settings_safe"):
                result = q.probe("antigravity", executable, 3)
            self.assertEqual(result["state"], "BILLING_BLOCKED")


if __name__ == "__main__":
    unittest.main()

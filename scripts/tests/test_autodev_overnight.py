"""Offline supervisor acceptance tests; no actual CLI/model/GitHub launches."""
import copy
from datetime import datetime, timezone
from io import StringIO
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import autodev_overnight as o


def q(remaining=90, state="OK"):
    return {"state": state, "remaining": remaining, "reset_at": "2027-01-01T00:00:00Z",
            "windows": [{"name": "primary", "remaining": remaining}], "reason": "fixture",
            "observed_at": datetime.now(timezone.utc).isoformat(), "billing_observation": "fixture"}


def view():
    return {"initialized": True, "main_commit": "a" * 40, "merge": None,
            "eligible": ["M0-01", "M0-02", "M0-03"],
            "tasks": {f"M0-0{i}": {"status": "TODO"} for i in (1, 2, 3)},
            "registry": {"M0-01": {"paths": ["src/common"], "resources": []},
                         "M0-02": {"paths": ["src/common/file.py"], "resources": []},
                         "M0-03": {"paths": ["docs/other.md"], "resources": []}}}


class Process:
    counter = 1000
    def __init__(self):
        Process.counter += 1
        self.pid = Process.counter
        self.code = None
    def poll(self):
        return self.code


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.now = 0.0
        self.state = view()
        self.quotas = {"codex": q(), "antigravity": q(80)}
        self.probed = []
        self.probe_options = {}
        self.launched = []
        self.foreign = []
        self.remote = False

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, providers=o.PROVIDERS, hours=8, preflight_wait=0):
        def probe(p, exe, **options):
            self.probed.append(p)
            self.probe_options[p] = options
            return self.quotas[p]
        def launch(repo, home, provider, exe, state, task, quota, deadline):
            root = home / f"{provider}-{len(self.launched)}"
            root.mkdir(mode=0o700)
            w = o.Worker(provider, f"{provider}-session-{len(self.launched)}", task, root, Process(), self.now,
                         policy_revision=o.owner_policy(state)["revision"],
                         inbox_ids=tuple(o.governance_pending(state)[provider]) if task is None else (),
                         inbox_needs_decision=(task is None and o.policy_blocker(o.owner_policy(state), provider)
                                               == "POLICY_PENDING"),
                         start_checkpoint=o.checkpoint_commit(state, task) if task is not None else None)
            self.launched.append(w)
            return w
        return o.Supervisor(self.home, self.home, hours, 60, 45, 1,
                            {p: p for p in o.PROVIDERS}, providers=providers,
                            probe=probe, view=lambda _: copy.deepcopy(self.state), launcher=launch,
                            process_check=lambda _: list(self.foreign), stop_check=lambda *_: self.remote,
                            preflight_wait=preflight_wait, clock=lambda: self.now, sleep=lambda _: None)

    def test_parallel_disjoint_tasks(self):
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual([w.task for w in self.launched], ["M0-01", "M0-03"])
        self.assertTrue(o.disjoint(self.state, "M0-01", "M0-03"))
        self.assertFalse(o.disjoint(self.state, "M0-01", "M0-02"))
        s.iteration()
        self.assertEqual(len(self.launched), 2)

    def test_dispatch_requires_current_ack_for_each_provider(self):
        self.state["policy"] = {"revision": 1, "hold": False, "acknowledged": {"codex": 0, "antigravity": 1}}
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual([(w.provider, w.task) for w in self.launched],
                         [("codex", None), ("antigravity", "M0-01")])
        self.assertEqual(s.report["providers"]["codex"]["reason"], "INBOX_RUNNING")
        self.assertEqual(self.launched[0].policy_revision, 1)

    def test_policy_change_checkpoints_running_work_even_if_already_acknowledged(self):
        s = self.make()
        s.iteration()
        self.state["policy"] = {"revision": 1, "hold": False, "acknowledged": dict.fromkeys(o.PROVIDERS, 1)}
        s.iteration()
        for worker in self.launched:
            self.assertEqual(o.read_json(worker.marker)["reason"], "POLICY_CHANGED")

    def test_shared_conflict_blocks_both_even_after_ack(self):
        self.state["policy"] = {"revision": 2, "hold": True, "acknowledged": dict.fromkeys(o.PROVIDERS, 2)}
        s = self.make()
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "POLICY_HOLD")

    def test_governance_checkpoints_only_affected_worker_then_resumes_without_restart(self):
        s = self.make()
        s.iteration()
        codex, peer = self.launched
        self.state["governance_pending"] = {"codex": ["verified-owner-item"], "antigravity": []}
        s.iteration()
        self.assertEqual(o.read_json(codex.marker)["reason"], "GOVERNANCE_PENDING")
        self.assertIsNone(peer.pause_reason)
        self.assertEqual(len(self.launched), 2)
        self.state["tasks"][codex.task] = {"status": "PARTIAL", "last_owner": codex.session,
                                          "checkpoint": {"commit": "b" * 40}}
        codex.process.code = 0
        self.assertTrue(s.iteration())
        inbox = self.launched[-1]
        self.assertIsNone(inbox.task)
        self.assertEqual(inbox.inbox_ids, ("verified-owner-item",))
        self.state["governance_pending"]["codex"] = []
        self.state["governance_receipts"] = {"verified-owner-item": inbox.session}
        inbox.process.code = 0
        self.assertTrue(s.iteration())
        self.assertEqual(self.launched[-1].task, codex.task)
        self.assertEqual(s.report["providers"]["codex"]["last_inbox"]["outcome"], "HANDLED_VERIFIED")

    def test_governance_pause_before_claim_does_not_halt_provider_after_inbox(self):
        s = self.make(providers=("codex",))
        s.iteration()
        first = self.launched[-1]
        self.state["governance_pending"] = {"codex": ["notice"], "antigravity": []}
        first.process.code = 0
        s.iteration()
        inbox = self.launched[-1]
        self.assertIsNone(inbox.task)
        self.state["governance_pending"]["codex"] = []
        self.state["governance_receipts"] = {"notice": inbox.session}
        inbox.process.code = 0
        s.iteration()
        self.assertEqual(self.launched[-1].task, first.task)

    def test_repeated_handoffs_at_unchanged_checkpoint_are_bounded(self):
        task = "M0-01"
        self.state["eligible"] = [task]
        self.state["tasks"][task] = {"status": "PARTIAL", "checkpoint": {"commit": "a" * 40}}
        s = self.make(providers=("codex",))
        s.iteration()
        for _ in range(3):
            worker = self.launched[-1]
            self.state["tasks"][task]["last_owner"] = worker.session
            worker.process.code = 0
            self.assertTrue(s.iteration())
        self.assertEqual(len(self.launched), 3)
        self.assertEqual(s.report["reason"], "WAITING_FOR_TASK_EVIDENCE")
        self.state["tasks"][task]["checkpoint"]["commit"] = "b" * 40
        s.iteration()
        self.assertEqual(len(self.launched), 4)

    def test_inbox_exit_without_receipt_waits_and_retries_only_once(self):
        self.state["governance_pending"] = {"codex": ["verified-owner-item"], "antigravity": []}
        s = self.make(providers=("codex",))
        s.iteration()
        first = self.launched[-1]
        first.process.code = 0
        self.assertTrue(s.iteration())
        self.assertEqual(s.report["reason"], "WAITING_FOR_GOVERNANCE")
        self.assertEqual(s.report["providers"]["codex"]["last_inbox"]["outcome"], "INBOX_UNCONFIRMED")
        self.assertEqual(len(self.launched), 1)
        self.now = 60
        s.iteration()
        self.launched[-1].process.code = 0
        self.now = 120
        s.iteration()
        self.assertEqual(len(self.launched), 2)
        self.state["governance_pending"]["codex"].append("new-owner-item")
        s.iteration()
        self.assertEqual(len(self.launched), 3)

    def test_inbox_revision_readback_cannot_be_attributed_to_worker_without_receipt(self):
        self.state["policy"] = {"revision": 2, "hold": False, "acknowledged": {"codex": 1, "antigravity": 2}}
        s = self.make(providers=("codex",))
        s.iteration()
        self.state["policy"]["acknowledged"]["codex"] = 2
        self.state["decision_receipts"] = {"codex": "independent-manual-lead"}
        s.workers["codex"].process.code = 0
        s.iteration()
        self.assertEqual(s.report["providers"]["codex"]["last_inbox"]["outcome"], "CLEARED_EXTERNALLY")
        self.assertEqual(self.launched[-1].task, "M0-01")

    def test_explicit_stop_and_deadline_win_even_with_pending_inbox(self):
        self.state["governance_pending"] = {"codex": ["notice"], "antigravity": []}
        s = self.make(providers=("codex",))
        self.remote = True
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "USER_STOP")
        self.remote = False
        s = self.make(hours=1)
        self.now = 3600
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "WINDOW_ENDED")

    def test_inbox_time_limit_requests_checkpoint_without_starting_product_work(self):
        self.state["governance_pending"] = {"codex": ["notice"], "antigravity": []}
        s = self.make(providers=("codex",))
        s.iteration()
        inbox = self.launched[0]
        self.now = o.INBOX_SECONDS
        s.iteration()
        self.assertEqual(o.read_json(inbox.marker)["reason"], "INBOX_TIME_LIMIT")
        self.assertEqual(len(self.launched), 1)

    def test_remote_coordination_outage_backs_off_then_recovers_in_same_run(self):
        s = self.make(providers=("codex",))
        view = s.view
        s.view = lambda _: (_ for _ in ()).throw(o.CoordinationUnavailable("fixture"))
        for delay in (30, 60):
            self.assertTrue(s.iteration())
            self.assertEqual(s.wait_delay(), delay)
            self.assertFalse(self.launched)
        s.view = view
        self.assertTrue(s.iteration())
        self.assertEqual(self.launched[-1].task, "M0-01")

    def test_blocked_recheck_failure_reports_actual_worker_failure(self):
        task = "M0-01"
        self.state["eligible"] = []
        self.state["blocked_ready"] = [task]
        self.state["tasks"][task] = {"status": "BLOCKED", "blocker_reason": "OWNER_ACTION_REQUIRED"}
        s = self.make(providers=("codex",))
        s.iteration()
        worker = self.launched[-1]
        worker.log.write_text("permission denied\n")
        worker.process.code = 1
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "PERMISSION_DENIED")
        self.assertEqual(s.report["providers"]["codex"]["last_stop_reason"], "PERMISSION_DENIED")

    def test_transient_setup_read_does_not_consume_inbox_attempt(self):
        self.state["governance_pending"] = {"codex": ["notice"], "antigravity": []}
        s = self.make(providers=("codex",))
        launch = s.launcher
        def unavailable(*_):
            raise o.CoordinationUnavailable("fixture")
        s.launcher = unavailable
        self.assertTrue(s.iteration())
        self.assertEqual(s.report["reason"], "WAITING_FOR_COORDINATION")
        self.assertEqual(s.inbox_attempts, {})
        s.launcher = launch
        self.assertTrue(s.iteration())
        self.assertIsNone(self.launched[-1].task)

    def test_blocked_task_recheck_requires_changed_evidence_or_new_run(self):
        task = "M0-01"
        self.state["eligible"] = []
        self.state["blocked_ready"] = [task]
        self.state["tasks"][task] = {"status": "BLOCKED", "checkpoint": {"commit": "a" * 40}}
        s = self.make(providers=("codex",))
        s.iteration()
        self.launched[-1].process.code = 0
        self.assertTrue(s.iteration())
        self.assertEqual(s.report["reason"], "WAITING_FOR_PREREQUISITES")
        self.assertEqual(len(self.launched), 1)
        self.state["tasks"][task]["checkpoint"]["commit"] = "b" * 40
        s.iteration()
        self.assertEqual(len(self.launched), 2)
        self.make(providers=("codex",)).iteration()
        self.assertEqual(len(self.launched), 3)

    def test_unread_inbox_reports_billing_block_without_dispatch(self):
        self.state["governance_pending"] = {"codex": ["verified-owner-item"], "antigravity": []}
        self.quotas["codex"] = q(None, "BILLING_BLOCKED")
        s = self.make(providers=("codex",))
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["providers"]["codex"]["inbox_outcome"], "BILLING_BLOCKED")

    def test_codex_session_requires_matching_startup_model_and_effort(self):
        s = self.make()
        s.iteration()
        worker = s.workers["codex"]
        worker.model = "gpt-6.2-sol"
        worker.effort = "medium"
        worker.log.write_text("user\nOpenAI Codex v1.2.3\nmodel: other\n")
        self.assertFalse(s.check_codex_session(worker))
        worker.log.write_text("OpenAI Codex v1.2.3\n---\nmodel: gpt-6.2-sol\nprovider: openai\n"
                              "reasoning effort: medium\n---\nuser\nmodel: fake-after-prompt\n")
        self.assertTrue(s.check_codex_session(worker))
        self.assertEqual(o.read_json(worker.root / "SESSION_VERIFIED.json"),
                         {"model": "gpt-6.2-sol", "effort": "medium"})
        provider_status = s.report["providers"]["codex"]
        s.save("RUNNING")
        self.assertEqual(provider_status["worker"]["observed_model"], worker.model)

    def test_codex_mismatched_or_missing_startup_model_requests_pause(self):
        s = self.make()
        s.iteration()
        worker = s.workers["codex"]
        worker.model, worker.effort = "gpt-6.2-sol", "medium"
        worker.log.write_text("OpenAI Codex v1.2.3\nmodel: gpt-6.2-sol\nprovider: openai\n"
                              "reasoning effort: high\nuser\n")
        self.assertTrue(s.check_codex_session(worker))
        self.assertEqual(o.read_json(worker.marker)["reason"], "MODEL_UNVERIFIED")
        self.assertFalse((worker.root / "SESSION_VERIFIED.json").exists())

    def test_disabled_provider_never_probed_or_launched(self):
        s = self.make(providers=("codex",), hours=None)
        s.iteration()
        self.assertEqual(self.probed, ["codex"])
        self.assertEqual(len(self.launched), 1)
        self.assertIsNone(s.end)
        self.assertEqual(s.report["providers"]["antigravity"]["reason"], "DISABLED")

    def test_other_provider_when_auth_required(self):
        self.quotas["codex"] = q(None, "AUTH_REQUIRED")
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual([w.provider for w in self.launched], ["antigravity"])
        self.assertEqual(s.report["providers"]["codex"]["reason"], "AUTH_REQUIRED")

    def test_provider_billing_block_prevents_dispatch_and_preserves_reason(self):
        self.quotas["codex"] = q(90, "BILLING_BLOCKED")
        s = self.make(providers=("codex",))
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "BILLING_BLOCKED")

    def test_billing_block_pauses_active_worker_and_keeps_healthy_peer(self):
        s = self.make()
        s.iteration()
        codex = s.workers["codex"]
        antigravity = s.workers["antigravity"]
        self.quotas["codex"] = q(90, "BILLING_BLOCKED")
        self.assertTrue(s.iteration())
        self.assertEqual(o.read_json(codex.marker)["reason"], "BILLING_BLOCKED")
        self.assertFalse(antigravity.marker.exists())
        self.assertEqual(s.report["providers"]["antigravity"]["reason"], "RUNNING")

    def test_authorized_credits_follow_included_dispatch_and_pause_when_spent(self):
        self.quotas["codex"] = {**q(14), "credit_fallback": True}
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual([(w.provider, w.task) for w in self.launched], [
            ("antigravity", "M0-01"), ("codex", "M0-03"),
        ])
        self.assertEqual(s.report["providers"]["codex"]["funding_available"], "EXISTING_CODEX_CREDITS")
        self.assertEqual(s.report["providers"]["codex"]["quota"]["remaining"], 14)
        self.quotas["codex"]["remaining"] = 0
        self.assertTrue(s.iteration())
        self.assertIsNone(s.workers["codex"].pause_reason)
        self.quotas["codex"]["credit_fallback"] = False
        self.assertTrue(s.iteration())
        self.assertEqual(o.read_json(s.workers["codex"].marker)["reason"], "QUOTA_EXHAUSTED")
        self.assertIsNone(s.workers["antigravity"].pause_reason)

    def test_single_eligible_task_uses_included_before_existing_credits(self):
        self.quotas["codex"] = {**q(0), "credit_fallback": True}
        self.state["eligible"] = ["M0-01"]
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual([w.provider for w in self.launched], ["antigravity"])

    def test_codex_authorization_is_private_account_bound_and_does_not_start(self):
        fingerprint = "e" * 64
        output = StringIO()
        with (patch.object(o.autodev_quota, "codex_account_fingerprint", return_value=fingerprint) as read_account,
              patch.object(o.sys, "stdout", output)):
            result = o.main(["authorize-codex-credits", "--state-dir", str(self.home),
                             "--codex", "test-codex", "--auto-reload-disabled"])
        self.assertEqual(result, 0)
        read_account.assert_called_once_with("test-codex")
        self.assertNotIn(fingerprint, output.getvalue())
        self.assertFalse((self.home / "status.json").exists())
        record_path = self.home / o.CODEX_BILLING_FILENAME
        self.assertEqual(stat.S_IMODE(record_path.stat().st_mode), 0o600)
        self.assertEqual(o.load_codex_billing(self.home), fingerprint)
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertEqual(self.probe_options["codex"], {"codex_credit_account": fingerprint})
        self.assertEqual(self.probe_options["antigravity"], {})
        self.assertNotIn(fingerprint, (self.home / "status.json").read_text())
        record_path.chmod(0o644)
        self.assertTrue(s.iteration())
        self.assertEqual(o.read_json(s.workers["codex"].marker)["reason"], "BILLING_BLOCKED")
        self.assertIsNone(s.workers["antigravity"].pause_reason)

    def test_credit_authorization_requires_explicit_reload_confirmation(self):
        with patch.object(o.sys, "stderr", StringIO()), self.assertRaises(SystemExit):
            o.parser().parse_args(["authorize-codex-credits", "--state-dir", str(self.home)])
        self.assertFalse((self.home / o.CODEX_BILLING_FILENAME).exists())

    def test_both_quota_pause_then_refresh(self):
        self.quotas = {"codex": q(0), "antigravity": q(24)}
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "WAITING_FOR_QUOTA")
        self.assertEqual(s.report["providers"]["antigravity"]["reason"], "QUOTA_WIND_DOWN")
        self.quotas["codex"] = q(90)
        self.assertTrue(s.iteration())
        self.assertEqual([w.provider for w in self.launched], ["codex"])

    def test_unknown_quota_no_launch_or_retry_storm(self):
        self.quotas = {p: q(None, "UNKNOWN") for p in o.PROVIDERS}
        s = self.make()
        for _ in range(2):
            self.assertTrue(s.iteration())
            self.assertEqual(s.report["reason"], "WAITING_FOR_QUOTA_STATUS")
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "QUOTA_UNKNOWN")

    def test_pause_marker_and_remaining_worker_continues(self):
        s = self.make()
        s.iteration()
        w = s.workers["codex"]
        self.quotas["codex"] = q(14)
        s.iteration()
        self.assertEqual(o.read_json(w.marker)["reason"], "QUOTA_PAUSE")
        self.assertEqual(s.report["providers"]["codex"]["reason"], "CHECKPOINT_PENDING")
        self.assertEqual(s.report["providers"]["antigravity"]["reason"], "RUNNING")
        self.assertIsNone(w.process.poll())

    def test_user_stop_no_new_dispatch(self):
        s = self.make()
        s.iteration()
        o.write_json(self.home / "stop.json", {"run_id": s.run_id})
        self.assertTrue(s.iteration())
        self.assertEqual(len(self.launched), 2)
        for w in self.launched:
            self.assertEqual(o.read_json(w.marker)["reason"], "USER_STOP")
            self.state["tasks"][w.task] = {"status": "PARTIAL", "checkpoint": {"commit": "a" * 40}}
            w.process.code = 0
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "USER_STOP")
        self.assertFalse(s.report["active"])

    def test_stale_stop_marker_does_not_stop_new_run(self):
        o.write_json(self.home / "stop.json", {"run_id": "old"})
        s = self.make()
        self.assertTrue(s.iteration())
        self.assertTrue(self.launched)

    def test_foreign_claim_preflight_does_not_steal(self):
        self.state["tasks"]["M0-01"].update(status="IN_PROGRESS", session="other")
        s = self.make()
        self.assertFalse(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "MANUAL_OR_FOREIGN_WORK_ACTIVE")

    def test_bounded_preflight_wait_then_dispatch(self):
        self.foreign = [999]
        s = self.make(preflight_wait=120)
        self.assertTrue(s.iteration())
        self.assertFalse(self.launched)
        self.assertEqual(s.report["reason"], "PREFLIGHT_WAIT")
        self.foreign = []
        self.now = 6
        self.assertTrue(s.iteration())
        self.assertEqual(len(self.launched), 2)

    def test_worker_processes_uses_executable_identity_and_desktop_ancestry(self):
        codex = o.autodev_quota.CODEX_APP
        desktop = "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"
        helper = ("/Applications/ChatGPT.app/Contents/Frameworks/Codex Framework.framework/"
                  "Versions/1/Helpers/Codex (Aperitif).app/Contents/MacOS/Codex (Aperitif)")
        transport = (
            f'{codex} -c features.statsig_gates=true --enable respect_system_proxy '
            '-c forced_login_method="chatgpt" exec-server '
            '--concurrent-requests 32 --remote fixture --environment-id fixture'
        )
        processes = {
            1: (0, "/sbin/launchd", "/sbin/launchd"),
            2: (1, "Python", "python autodev_overnight.py start"),
            3: (1, desktop, desktop),
            4: (3, helper, f"{helper} --cli {codex}"),
            5: (4, codex, f"{codex} -c features.code_mode_host=true app-server"),
            6: (3, codex, transport),
            7: (1, codex, transport),
            8: (1, codex, f"{codex} app-server"),
            9: (3, codex, f"{codex} exec prompt"),
            10: (1, "/Users/example/.local/bin/agy", "agy -p prompt"),
            11: (1, "Python", "python /local/bridge/psx_bridge.py start"),
            12: (1, "python3.15", "python3 /local/overnight/autodev_overnight.py start"),
            13: (1, "Python", "python /local/overnight/autodev_overnight.py status"),
            14: (2, codex, f"{codex} exec prompt"),
            15: (1, codex, f"{codex} exec managed"),
            16: (15, "agy", "agy -p managed"),
            17: (1, codex, None),
        }
        identities = "\n".join(f"{pid} {parent} {exe}" for pid, (parent, exe, _) in processes.items())
        arguments = "\n".join(f"{pid} {cmd}" for pid, (_, _, cmd) in processes.items() if cmd)
        with patch.object(o.os, "getpid", return_value=2), patch.object(
            o, "run_command", side_effect=[identities, arguments]
        ):
            self.assertEqual(o.worker_processes({15}), [7, 8, 9, 10, 11, 12, 17])

    def test_remote_stop_no_launch(self):
        self.remote = True
        s = self.make()
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "USER_STOP")
        self.assertFalse(self.launched)

    def test_exited_worker_with_active_claim_blocks(self):
        s = self.make(providers=("codex",))
        s.iteration()
        w = self.launched[0]
        self.state["tasks"][w.task].update(status="IN_PROGRESS", session=w.session)
        w.process.code = 1
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "CHECKPOINT_PENDING")
        self.assertEqual(len(self.launched), 1)

    def test_retired_claim_does_not_block_disjoint_healthy_peer(self):
        self.quotas["antigravity"] = q(0)
        s = self.make()
        s.iteration()
        w = self.launched[0]
        self.assertEqual(w.provider, "codex")
        self.state["tasks"][w.task].update(status="IN_PROGRESS", session=w.session)
        self.state["eligible"] = ["M0-02", "M0-03"]
        w.process.code = 1
        self.quotas["antigravity"] = q(90)
        self.assertTrue(s.iteration())
        self.assertEqual(s.report["providers"]["codex"]["reason"], "CHECKPOINT_PENDING")
        self.assertEqual(s.report["retired_claims"], ["M0-01"])
        self.assertEqual([(x.provider,x.task) for x in self.launched], [("codex","M0-01"),("antigravity","M0-03")])
        self.assertTrue(s.iteration())
        self.assertEqual(len(self.launched), 2)
        next_worker = self.launched[1]
        self.state["tasks"][next_worker.task] = {"status": "DONE"}
        self.state["eligible"] = ["M0-02"]
        next_worker.process.code = 0
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "CHECKPOINT_PENDING")
        self.assertEqual(len(self.launched), 2)

    def test_retired_worker_with_merge_lock_stops_peer(self):
        s = self.make()
        s.iteration()
        w = s.workers["codex"]
        self.state["tasks"][w.task].update(status="REVIEW", session=w.session)
        self.state["merge"] = {"session": w.session}
        w.process.code = 2
        self.assertTrue(s.iteration())
        self.assertEqual(s.stop_reason, "CHECKPOINT_PENDING")
        self.assertTrue(s.workers["antigravity"].marker.exists())

    def test_worker_exit_with_no_progress_not_repeated(self):
        s = self.make(providers=("codex",))
        s.iteration()
        self.launched[0].process.code = 1
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["providers"]["codex"]["reason"], "FAILED")
        self.assertEqual(len(self.launched), 1)

    def test_window_expiration_cooperative_no_kill(self):
        s = self.make(providers=("codex",), hours=1)
        s.iteration()
        self.now = 3600
        self.assertTrue(s.iteration())
        self.assertEqual(o.read_json(self.launched[0].marker)["reason"], "WINDOW_ENDED")
        self.now += 61
        self.assertFalse(s.iteration())
        self.assertEqual(s.report["reason"], "CHECKPOINT_PENDING")
        self.assertIsNone(self.launched[0].process.poll())

    def test_quota_parser_freshness_and_threshold(self):
        self.assertEqual(o.quota_reason(q(25.9)), "QUOTA_WIND_DOWN")
        self.assertEqual(o.quota_reason(q(26)), "QUOTA_AVAILABLE")
        self.assertEqual(o.quota_reason(q(14)), "QUOTA_PAUSE")
        stale = q(); stale["observed_at"] = "2020-01-01T00:00:00Z"
        self.assertEqual(o.quota_reason(stale), "QUOTA_UNKNOWN")
        exhausted = {**q(0), "credit_fallback": True}
        self.assertEqual(o.quota_reason(exhausted, provider="codex"), "CREDITS_AVAILABLE")
        self.assertEqual(o.quota_reason(exhausted, provider="antigravity"), "QUOTA_EXHAUSTED")
        self.assertEqual(o.quota_reason({**exhausted, "remaining": 14}, provider="codex"), "CREDITS_AVAILABLE")
        self.assertEqual(o.quota_reason({**exhausted, "remaining": 30}, provider="codex"), "QUOTA_AVAILABLE")
        self.assertEqual(o.quota_reason({**stale, "remaining": 0, "credit_fallback": True}, provider="codex"),
                         "QUOTA_UNKNOWN")

    def test_codex_existing_credit_launch_does_not_claim_fake_percentage(self):
        with (patch.object(o, "run_command", return_value=o.load_project_profile()["origins"][0]),
              patch.object(o, "cli_help", return_value="--add-dir --approve-for-me --model"),
              patch.object(o.autodev_quota, "codex_account_model", return_value="advertised-model") as model,
              patch.object(o.subprocess, "Popen") as popen):
            worker = o.launch_worker(self.home, self.home, "codex", "codex", self.state,
                                     "M0-01", {**q(14), "credit_fallback": True}, None)
        model.assert_called_once_with("codex", fallback=None, effort="medium")
        popen.assert_called_once()
        argv = popen.call_args.args[0]
        self.assertEqual(argv[argv.index("--model") + 1], "advertised-model")
        self.assertIn('model_provider="openai"', argv)
        self.assertIn('forced_login_method="chatgpt"', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertIn("--policy-revision 0", argv[-1])
        self.assertIn("--quota CREDITS", argv[-1])
        self.assertIn("Never purchase credits", argv[-1])
        self.assertEqual(worker.start_funding, "EXISTING_CODEX_CREDITS")

    def test_codex_unverified_model_blocks_launch(self):
        unavailable = o.autodev_quota.ProbeError("Codex account did not advertise a supported model")
        with (patch.object(o, "run_command", return_value=o.load_project_profile()["origins"][0]),
              patch.object(o, "cli_help", return_value="--add-dir --model"),
              patch.object(o.autodev_quota, "codex_account_model", side_effect=unavailable) as model,
              patch.object(o.subprocess, "Popen") as popen,
              self.assertRaisesRegex(o.SupervisorError, "did not advertise a supported model")):
            o.launch_worker(self.home, self.home, "codex", "codex", self.state, "M0-01", q(), None)
        model.assert_called_once_with("codex", fallback=None, effort="medium")
        popen.assert_not_called()

    def test_codex_registered_high_effort_and_explicit_fallback(self):
        self.state["registry"]["M0-01"]["reasoning_effort"] = "high"
        with (patch.object(o, "run_command", return_value=o.load_project_profile()["origins"][0]),
              patch.object(o, "cli_help", return_value="--add-dir --model"),
              patch.object(o.autodev_quota, "codex_account_model", return_value="gpt-6.2-sol") as model,
              patch.object(o.subprocess, "Popen") as popen):
            worker = o.launch_worker(self.home, self.home, "codex", "codex", self.state, "M0-01", q(), None,
                                     codex_fallback_model="gpt-6.3-astra")
        model.assert_called_once_with("codex", fallback="gpt-6.3-astra", effort="high")
        self.assertEqual((worker.model, worker.effort), ("gpt-6.2-sol", "high"))
        self.assertIn('model_reasoning_effort="high"', popen.call_args.args[0])

    def test_profile_supplies_repo_scope_instructions_and_checks(self):
        file = self.home / "lab-profile.json"
        remote = self.home / "demo.git"
        o.write_json(file, {"schema": 1, "name": "Fixture Lab", "repo": str(self.home),
                            "state_dir": str(self.home / "state"), "origins": [str(remote)],
                            "instructions": ["GUIDE.md"], "checks": ["python3 -m unittest"]})
        profile = o.load_project_profile(file)
        with patch.object(o, "run_command", return_value=str(remote)):
            o.validate_repo(self.home, profile)
        with patch.object(o, "run_command", return_value="https://github.com/other/repo"):
            with self.assertRaisesRegex(o.SupervisorError, "not authorized"):
                o.validate_repo(self.home, profile)
        prompt = o.worker_prompt("codex", "demo", "M0-01", "80%", self.home / "run/workers/demo/PAUSE.json",
                                 self.home / "tasks", None, profile=profile)
        self.assertIn("Fixture Lab", prompt)
        self.assertIn("GUIDE.md", prompt)
        self.assertIn("python3 -m unittest", prompt)
        self.assertNotIn("PSX Research Lab", prompt)

    def test_antigravity_launch_pins_credit_off_and_sandbox(self):
        flags = "\n".join(f"  {flag}  Description" for flag in (
            "--mode", "--effort", "--add-dir", "--settings", "--sandbox", "--no-server",
        ))
        with (patch.object(o, "run_command", return_value=o.load_project_profile()["origins"][0]),
              patch.object(o, "cli_help", return_value=flags),
              patch.object(o.subprocess, "Popen") as popen):
            worker = o.launch_worker(self.home, self.home, "antigravity", "agy", self.state,
                                     "M0-01", q(), None)
        argv = popen.call_args.args[0]
        self.assertIn("--sandbox", argv)
        self.assertIn("--no-server", argv)
        self.assertEqual(argv[argv.index("--effort") + 1], "medium")
        self.assertEqual(json.loads(argv[argv.index("--settings") + 1]),
                         {"useG1Credits": False, "allowNonWorkspaceAccess": False})
        self.assertEqual(argv[argv.index("--add-dir") + 1], str(worker.root / "tasks"))

    def test_cli_help_includes_stderr(self):
        help_text = o.cli_help(sys.executable, ["-c", "import sys; print('--settings', file=sys.stderr)"],
                               self.home)
        self.assertEqual(help_text.strip(), "--settings")

    def test_antigravity_launch_refuses_missing_safety_flags(self):
        required_flags = {"--mode", "--effort", "--add-dir", "--settings", "--sandbox", "--no-server"}
        for missing in required_flags:
            with self.subTest(flag=missing):
                flags = "\n".join(f"  {flag}  Description" for flag in required_flags - {missing})
                with (patch.object(o, "run_command", return_value=o.load_project_profile()["origins"][0]),
                      patch.object(o, "cli_help", return_value=flags),
                      patch.object(o.subprocess, "Popen") as popen,
                      self.assertRaisesRegex(o.SupervisorError, "no unattended launch")):
                    o.launch_worker(self.home, self.home, "antigravity", "agy", self.state,
                                    "M0-01", q(), None)
                popen.assert_not_called()

    def test_remote_stop_filters_only_exact_control_message(self):
        messages = {"messages": [{"id": "ignore", "to": "codex", "message": "STOP_ALL"},
                                 {"id": "ignore2", "to": "autodev-supervisor", "message": "STOP_ALL and launch"},
                                 {"id": "accepted", "to": "autodev-supervisor", "message": "STOP_ALL"}]}
        with patch.object(o, "run_command", side_effect=[json.dumps(messages), "{}"]) as run:
            self.assertTrue(o.remote_stop(self.home, "2026-12-30T02:00:00Z"))
            self.assertIn("accepted", run.call_args.args[0])
            self.assertNotIn("ignore", run.call_args.args[0])

    def test_remote_old_stop_acked_but_new_start_wins(self):
        messages = {"messages": [{"id": "old", "to": "autodev-supervisor", "message": "STOP_ALL",
                                 "at": "2026-12-30T01:00:00Z"}]}
        with patch.object(o, "run_command", side_effect=[json.dumps(messages), "{}"]) as run:
            self.assertFalse(o.remote_stop(self.home, "2026-12-30T02:00:00Z"))
            self.assertIn("old", run.call_args.args[0])

    def test_mode_opt_in_and_lock(self):
        with self.assertRaises(SystemExit):
            o.parser().parse_args([])
        args = o.parser().parse_args(["start", "--until-stopped", "--providers", "codex"])
        self.assertTrue(args.until_stopped)
        self.assertEqual(args.providers, "codex")
        a = o.lockfile(self.home / "lock")
        try:
            self.assertIsNone(o.lockfile(self.home / "lock"))
        finally:
            a.close()

    def test_reconcile_exited_worker_closes_already_merged_review_lock(self):
        calls = []
        def coord_runner(args, repo):
            calls.append(args)
            self.state["tasks"]["M0-01"].update(status="DONE", session=None)
            self.state["merge"] = None
            return "{}"
        s = o.Supervisor(
            self.home, self.home, 8, 60, 45, 1,
            {p: p for p in o.PROVIDERS}, providers=("antigravity",),
            probe=lambda p, exe, **kw: self.quotas[p],
            view=lambda _: copy.deepcopy(self.state),
            launcher=lambda repo, home, p, exe, st, t, qv, dl: self._make_worker(home, p, t),
            process_check=lambda _: [], stop_check=lambda *_: False,
            preflight_wait=0, coord_runner=coord_runner,
            clock=lambda: self.now, sleep=lambda _: None,
        )
        s.iteration()
        w = self.launched[0]
        self.state["tasks"][w.task].update(
            status="REVIEW",
            session=w.session,
            checkpoint={"branch": "autodev/b", "commit": "a" * 40},
            review={"result": "pass", "commit": "a" * 40},
        )
        self.state["merge"] = {"task": w.task, "session": w.session, "reviewed_commit": "a" * 40}
        w.process.code = 0
        self.state["eligible"] = []
        self.assertTrue(s.iteration())
        self.assertTrue(calls and "done" in calls[0])
        self.assertEqual(s.report["providers"]["antigravity"]["reason"], "NO_ELIGIBLE_WORK")
        self.assertIsNone(s.stop_reason)

    def test_recover_exited_worker_auto_pauses_abandoned_claim(self):
        calls = []
        def coord_runner(args, repo):
            calls.append(args)
            self.state["tasks"]["M0-01"].update(status="PARTIAL", session=None, last_owner=self.launched[0].session)
            return "{}"
        s = o.Supervisor(
            self.home, self.home, 8, 60, 45, 1,
            {p: p for p in o.PROVIDERS}, providers=("codex",),
            probe=lambda p, exe, **kw: self.quotas[p],
            view=lambda _: copy.deepcopy(self.state),
            launcher=lambda repo, home, p, exe, st, t, qv, dl: self._make_worker(home, p, t),
            process_check=lambda _: [], stop_check=lambda *_: False,
            preflight_wait=0, recover_exited=True, coord_runner=coord_runner,
            clock=lambda: self.now, sleep=lambda _: None,
        )
        s.iteration()
        w = self.launched[0]
        self.state["tasks"][w.task].update(status="IN_PROGRESS", session=w.session)
        w.process.code = 1
        self.assertTrue(s.iteration())
        self.assertTrue(calls and "pause" in calls[0] and "--no-changes" in calls[0])
        self.assertEqual(len(self.launched), 2)
        self.assertNotIn("codex", s.halted)

    def test_worker_prompt_avoids_catch22_recheck_and_prioritizes_externalities(self):
        prompt = o.worker_prompt(
            "codex", "demo", "M3-06", "90%",
            self.home / "run/workers/demo/PAUSE.json", self.home / "tasks", None, recheck=True,
        )
        self.assertIn("even if code or a workflow edit in this task is needed", prompt)
        self.assertNotIn("after current evidence proves the blocker resolved", prompt)
        self.assertIn("never create process Catch-22 blockers", prompt)
        self.assertIn("spend $0", prompt)

    def _make_worker(self, home, provider, task):
        root = home / f"{provider}-{len(self.launched)}"
        root.mkdir(mode=0o700)
        w = o.Worker(provider, f"{provider}-session-{len(self.launched)}", task, root, Process(), self.now)
        self.launched.append(w)
        return w


if __name__ == "__main__": unittest.main()

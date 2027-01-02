"""Offline integration tests: actual bare Git remote, two authenticated-equivalent clones.

Run: python -m unittest discover -s scripts/tests -p test_autodev_coord.py -v
No network access, account tokens or real agent calls.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "autodev_coord.py"
STATE_PATH = "docs/autodev/coordination.json"
REGISTRY_PATH = "docs/autodev/task_registry.json"


def git(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, timeout=30)
    if check and r.returncode:
        raise AssertionError(f"git {args}: {r.stderr}\n{r.stdout}")
    return r.stdout.strip() if check else r


def cli(cwd, *args, success=True):
    r = subprocess.run(["python3", str(SCRIPT), *args], cwd=cwd, text=True, capture_output=True, timeout=90)
    if success is None:
        return r
    if success:
        if r.returncode:
            raise AssertionError(f"coord {args}: {r.stderr}\n{r.stdout}")
        return json.loads(r.stdout)
    if not r.returncode:
        raise AssertionError(f"Expected denial: {args}")
    return r.stderr


def spec(title, milestone, deps, paths, resources=()):
    return {"title": title, "milestone": milestone, "depends_on": deps,
            "paths": paths, "resources": list(resources)}


class CoordinationIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="coord-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.remote = self.root / "remote.git"
        self.a, self.b = self.root / "a", self.root / "b"
        git(self.root, "init", "--bare", "--initial-branch=main", str(self.remote))
        git(self.root, "clone", str(self.remote), str(self.a))
        for key, value in (("user.name", "Test Lead"), ("user.email", "test@example.invalid")):
            git(self.a, "config", key, value)
        registry = {"schema": 1, "tasks": {
            "M0-01": spec("Toolchain", "M0", [], ["tools/build"], ["build-runtime"]),
            "M0-02": spec("Toolchain security", "M0", [], ["tools"], ["security"]),
            "M0-03": spec("Cost", "M0", [], ["docs/cost.md"], ["budget"]),
            "M0-04": spec("Cost follow-up", "M0", ["M0-03"], ["docs/cost-future.md"], ["cost-followup"]),
            "M1-01": spec("Source", "M1", ["M0-01"], ["sources"], ["source"]),
        }}
        path = self.a / REGISTRY_PATH
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(registry), encoding="utf-8")
        git(self.a, "add", ".")
        git(self.a, "commit", "-m", "registry")
        git(self.a, "push", "origin", "main")
        git(self.root, "clone", str(self.remote), str(self.b))
        for key, value in (("user.name", "Test Peer"), ("user.email", "peer@example.invalid")):
            git(self.b, "config", key, value)
        cli(self.a, "init")

    def claim(self, cwd, task, session, platform="codex", *extra):
        return cli(cwd, "claim", "--task", task, "--session", session, "--platform", platform, *extra)

    def record_decision(self, cwd, platform, source, *extra, success=True):
        return cli(cwd, "decision-record", "--session", f"{platform}-lead", "--platform", platform,
                   "--source", source, "--note", "Sanitized fixture owner decision.", *extra, success=success)

    def acknowledge_decision(self, cwd, platform, revision, *, success=True):
        return cli(cwd, "decision-ack", "--session", f"{platform}-lead", "--platform", platform,
                   "--revision", str(revision), success=success)

    def branch_checkpoint(self, cwd, claimed, session, filename, content="verified test work\n"):
        branch, base, task = claimed["branch"], claimed["base_commit"], claimed["task"]
        git(cwd, "checkout", "-b", branch, base)
        path = cwd / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git(cwd, "add", filename)
        git(cwd, "commit", "-m", "bounded package")
        commit = git(cwd, "rev-parse", "HEAD")
        git(cwd, "push", "origin", f"{branch}:{branch}")
        cli(cwd, "checkpoint", "--task", task, "--session", session, "--branch", branch, "--commit", commit, "--note", "Targeted tests passed; synthetic test evidence.")
        return commit

    def accept(self, cwd, task, session, branch):
        cli(cwd, "review", "--task", task, "--session", session, "--result", "pass", "--note", "Lead inspected diff; synthetic integration test passed.")
        cli(cwd, "merge-lock", "--task", task, "--session", session, "--note", "Merge only reviewed branch.")
        git(cwd, "checkout", "main")
        git(cwd, "pull", "--ff-only", "origin", "main")
        git(cwd, "merge", "--no-ff", branch, "-m", f"accept {task}")
        merged = git(cwd, "rev-parse", "HEAD")
        git(cwd, "push", "origin", "main")
        return cli(cwd, "done", "--task", task, "--session", session, "--commit", merged, "--note", "Integration tests passed on merged code.")

    def test_initial_independent_claims_and_real_concurrent_conflict(self):
        # Simultaneous writes from two separate clones exercise the real remote CAS.
        with ThreadPoolExecutor(max_workers=2) as ex:
            x = ex.submit(self.claim, self.a, "M0-01", "codex-1")
            y = ex.submit(self.claim, self.b, "M0-03", "antigravity-1", "antigravity")
            self.assertEqual(x.result()["task"], "M0-01")
            self.assertEqual(y.result()["task"], "M0-03")
        state = cli(self.b, "status")
        self.assertEqual(state["tasks"]["M0-01"]["session"], "codex-1")
        self.assertEqual(state["tasks"]["M0-03"]["session"], "antigravity-1")
        self.assertIn("scope reserved by M0-01", " ".join(state["tasks"]["M0-02"]["blocked_by"]))
        self.assertIn("dependency M0-03", " ".join(state["tasks"]["M0-04"]["blocked_by"]))
        self.assertIn("prior milestone incomplete", " ".join(state["tasks"]["M1-01"]["blocked_by"]))
        self.assertIn("scope reserved", cli(self.b, "claim", "--task", "M0-02", "--session", "peer-2", "--platform", "antigravity", success=False))
        # Both operations leave checked-out main untouched and no staged coordination file.
        self.assertEqual(git(self.a, "status", "--porcelain"), "")
        self.assertEqual(git(self.a, "branch", "--show-current"), "main")
        self.assertFalse((self.a / STATE_PATH).exists())

    def test_disjoint_claim_race_only_one_overlapping_writer(self):
        # Competing task IDs overlap tools/; at most one can claim.
        with ThreadPoolExecutor(max_workers=2) as ex:
            a = ex.submit(cli, self.a, "claim", "--task", "M0-01", "--session", "lead-a", "--platform", "codex", success=None)
            b = ex.submit(cli, self.b, "claim", "--task", "M0-02", "--session", "lead-b", "--platform", "antigravity", success=None)
            results = [a.result(), b.result()]
        self.assertEqual(sorted(r.returncode for r in results), [0, 2])
        rows = cli(self.a, "status")["tasks"]
        self.assertEqual(sum(rows[x]["status"] == "IN_PROGRESS" for x in ("M0-01", "M0-02")), 1)

    def test_quota_pause_resume_retains_scope_and_review_merge(self):
        deny = cli(self.a, "claim", "--task", "M0-01", "--session", "low", "--platform", "codex", "--quota", "25%", success=False)
        self.assertIn("25% or less", deny)
        claimed = self.claim(self.a, "M0-01", "codex-1")
        commit = self.branch_checkpoint(self.a, claimed, "codex-1", "tools/build/config.txt")
        cli(self.a, "quota", "--task", "M0-01", "--session", "codex-1", "--quota", "15%")
        paused = cli(self.a, "pause", "--task", "M0-01", "--session", "codex-1", "--quota", "15%", "--note", "Quota low; branch verified.")
        self.assertEqual(paused["status"], "PARTIAL")
        self.assertEqual(paused["record"]["checkpoint"]["commit"], commit)
        self.assertIn("scope reserved", cli(self.b, "claim", "--task", "M0-02", "--session", "antigravity-2", "--platform", "antigravity", success=False))
        resumed = self.claim(self.b, "M0-01", "antigravity-1", "antigravity")
        self.assertEqual(resumed["checkpoint"]["commit"], commit)
        self.assertEqual(resumed["branch"], claimed["branch"])
        git(self.b, "fetch", "origin", resumed["branch"])
        git(self.b, "checkout", "-b", resumed["branch"], "FETCH_HEAD")
        failed = cli(self.b, "review", "--task", "M0-01", "--session", "antigravity-1", "--result", "fail", "--note", "One test failed.")
        self.assertEqual(failed["status"], "IN_PROGRESS")
        self.assertIn("passing review", cli(self.b, "merge-lock", "--task", "M0-01", "--session", "antigravity-1", "--note", "premature", success=False))
        result = self.accept(self.b, "M0-01", "antigravity-1", resumed["branch"])
        self.assertEqual(result["status"], "DONE")
        state = cli(self.a, "status")
        self.assertIn("M0-02", state["eligible"])
        self.assertNotIn("M1-01", state["eligible"])

    def test_existing_credits_are_distinct_and_codex_only(self):
        deny = cli(self.a, "claim", "--task", "M0-03", "--session", "peer",
                   "--platform", "antigravity", "--quota", "CREDITS", success=False)
        self.assertIn("Only Codex", deny)
        claimed = self.claim(self.a, "M0-01", "credit-lead", "codex", "--quota", "CREDITS")
        self.assertEqual(claimed["quota"], "CREDITS")
        resumed = cli(self.a, "recover", "--task", "M0-01", "--session", "credit-replacement",
                      "--from-session", "credit-lead", "--platform", "codex",
                      "--quota", "CREDITS", "--confirm-stopped", "--note", "Fixture stopped.")
        self.assertEqual(resumed["record"]["quota"], "CREDITS")
        self.claim(self.b, "M0-03", "included-peer", "antigravity", "--quota", "61%")
        self.assertIn("Only Codex", cli(self.b, "quota", "--task", "M0-03",
                      "--session", "included-peer", "--quota", "CREDITS", success=False))

    def test_owner_decisions_flow_both_ways_and_require_each_platforms_acknowledgment(self):
        self.assertEqual(cli(self.a, "status")["policy"]["revision"], 0)
        decision = self.record_decision(self.b, "antigravity", "owner-antigravity-1")
        self.assertEqual(decision["policy"]["decisions"][0]["platform"], "antigravity")
        codex_mail = cli(self.a, "inbox", "--session", "codex-lead", "--platform", "codex")["messages"]
        self.assertEqual([message["decision_revision"] for message in codex_mail], [1])
        self.assertIn("decision-ack", cli(self.a, "ack", "--session", "codex-lead", "--platform", "codex",
                      "--message-id", codex_mail[0]["id"], success=False))
        self.assertIn("must acknowledge", cli(self.a, "claim", "--task", "M0-01", "--session", "codex-lead",
                      "--platform", "codex", "--policy-revision", "1", success=False))
        self.acknowledge_decision(self.a, "codex", 1)
        self.assertEqual(cli(self.a, "inbox", "--session", "codex-lead", "--platform", "codex")["messages"], [])
        self.assertIn("must acknowledge", cli(self.b, "claim", "--task", "M0-03", "--session", "antigravity-lead",
                      "--platform", "antigravity", "--policy-revision", "1", success=False))
        self.assertEqual(self.claim(self.a, "M0-01", "codex-lead", "codex", "--policy-revision", "1")["policy_revision"], 1)

        self.record_decision(self.a, "codex", "owner-codex-2")
        policy = cli(self.b, "decision-status")["policy"]
        self.assertEqual(policy["revision"], 2)
        self.assertEqual(policy["acknowledged"], {"codex": 1, "antigravity": 0})
        self.assertEqual([entry["platform"] for entry in policy["decisions"]], ["antigravity", "codex"])
        for extra in ((), ("--policy-revision", "1")):
            self.assertIn("--policy-revision 2", cli(self.b, "claim", "--task", "M0-03",
                          "--session", "antigravity-lead", "--platform", "antigravity", *extra, success=False))
        self.assertIn("current recorded", self.acknowledge_decision(self.b, "antigravity", 1, success=False))
        peer_mail = cli(self.b, "inbox", "--session", "antigravity-lead", "--platform", "antigravity")["messages"]
        self.assertEqual([message["decision_revision"] for message in peer_mail], [1, 2])
        self.acknowledge_decision(self.b, "antigravity", 2)
        self.assertEqual(cli(self.b, "inbox", "--session", "antigravity-lead", "--platform", "antigravity")["messages"], [])
        self.assertEqual(self.claim(self.b, "M0-03", "antigravity-lead", "antigravity",
                                   "--policy-revision", "2")["policy_revision"], 2)

    def test_ordinary_backlog_notice_never_becomes_governance_from_its_id(self):
        git(self.a, "fetch", "origin", "autodev/coordination")
        remote_head = git(self.a, "rev-parse", "FETCH_HEAD")
        git(self.a, "checkout", "--detach", remote_head)
        state_file = self.a / STATE_PATH
        state = json.loads(state_file.read_text())
        state["mailbox"].append({"id": "owner-history-fixture", "from": "codex-conversation-coordinator",
                                 "to": "codex", "ack": None, "at": "2026-12-30T00:00:00Z",
                                 "message": "Ordinary fixture backlog priority."})
        state_file.write_text(json.dumps(state))
        git(self.a, "commit", "-am", "fixture legacy backlog message")
        git(self.a, "push", "origin", "HEAD:refs/heads/autodev/coordination")
        self.assertEqual(cli(self.a, "status")["governance_pending"]["codex"], [])
        self.claim(self.a, "M0-01", "codex-lead")

    def test_inbox_can_record_its_own_receipt_and_cannot_claim_or_change_policy(self):
        session = "codex-inbox-fixture"
        notice = cli(self.a, "send", "--session", "peer", "--to", "codex", "--governance",
                     "--message", "Review fixture notice.")["message_id"]
        cli(self.a, "claim", "--session", session, "--platform", "codex", "--task", "M0-01", success=False)
        cli(self.a, "decision-record", "--session", session, "--platform", "codex",
            "--source", "unauthorized-inbox-decision", "--note", "Fixture attempt.", success=False)
        cli(self.a, "send", "--session", session, "--to", "codex", "--governance",
            "--message", "Invalid inbox gate.", success=False)
        cli(self.a, "ack", "--session", session, "--platform", "antigravity", "--message-id", notice, success=False)
        cli(self.a, "ack", "--session", session, "--platform", "codex", "--message-id", notice)
        status = cli(self.b, "status")
        self.assertEqual(status["governance_receipts"][notice], session)
        self.assertEqual(status["governance_pending"]["codex"], [])
        self.claim(self.a, "M0-01", "codex-product")

    def test_only_dependency_ready_blocked_task_is_offered_for_recheck(self):
        self.claim(self.a, "M0-01", "codex-work")
        cli(self.a, "blocked", "--task", "M0-01", "--session", "codex-work", "--no-changes",
            "--reason", "OWNER_ACTION_REQUIRED", "--note", "Provisioning grant absent.")
        status = cli(self.a, "status")
        self.assertEqual(status["blocked_ready"], ["M0-01"])
        self.assertNotIn("M0-01", status["eligible"])
        self.assertNotIn("M1-01", status["eligible"])
        self.assertEqual(status["tasks"]["M0-01"]["blocker_reason"], "OWNER_ACTION_REQUIRED")

    def test_governance_delivery_requires_handling_before_claim(self):
        notice = cli(self.a, "send", "--session", "codex-lead", "--to", "antigravity",
                     "--governance", "--message", "Review the scope clarification.")
        self.assertEqual(cli(self.a, "status")["governance_pending"]["antigravity"], [notice["message_id"]])
        message = cli(self.b, "inbox", "--session", "antigravity-inbox-fixture",
                      "--platform", "antigravity")["messages"][0]
        self.assertIsNone(message["ack"])
        self.assertIn("handle its governance inbox", cli(
            self.b, "claim", "--task", "M0-03", "--session", "antigravity-fixture",
            "--platform", "antigravity", success=False))
        cli(self.b, "ack", "--session", "antigravity-inbox-fixture", "--platform", "antigravity",
            "--message-id", notice["message_id"])
        self.assertIn("Inbox-only", cli(
            self.b, "claim", "--task", "M0-03", "--session", "antigravity-inbox-fixture",
            "--platform", "antigravity", success=False))
        self.assertEqual(self.claim(self.b, "M0-03", "antigravity-fixture", "antigravity")["status"], "IN_PROGRESS")

    def test_owner_policy_hold_blocks_recovery_and_review_but_preserves_checkpoint(self):
        claimed = self.claim(self.a, "M0-01", "prior")
        self.claim(self.b, "M0-03", "peer-before-hold", "antigravity")
        self.record_decision(self.b, "antigravity", "owner-conflict", "--hold")
        self.acknowledge_decision(self.a, "codex", 1)
        self.acknowledge_decision(self.b, "antigravity", 1)
        paused = cli(self.b, "pause", "--task", "M0-03", "--session", "peer-before-hold",
                     "--no-changes", "--note", "Paused before changes because of policy hold.")
        self.assertEqual(paused["status"], "PARTIAL")
        self.assertIn("is on hold", cli(self.b, "claim", "--task", "M0-03", "--session", "antigravity-lead",
                      "--platform", "antigravity", "--policy-revision", "1", success=False))
        recovery = ("recover", "--task", "M0-01", "--session", "antigravity-lead", "--from-session", "prior",
                    "--platform", "antigravity", "--confirm-stopped", "--note", "Verified fixture process exit.")
        self.assertIn("is on hold", cli(self.b, *recovery, "--policy-revision", "1", success=False))
        commit = self.branch_checkpoint(self.a, claimed, "prior", "tools/build/config.txt")
        self.assertIn("is on hold", cli(self.a, "review", "--task", "M0-01", "--session", "prior",
                      "--result", "pass", "--note", "Verified fixture.", success=False))
        self.assertIn("--resolves 1", self.record_decision(self.a, "codex", "owner-other", success=False))
        self.assertIn("--resolves 1", self.record_decision(self.a, "codex", "owner-other",
                      "--resolves", "2", success=False))
        resolution = self.record_decision(self.a, "codex", "owner-resolution", "--resolves", "1")
        self.assertFalse(resolution["policy"]["hold"])
        self.assertIn("must acknowledge", cli(self.b, *recovery, "--policy-revision", "2", success=False))
        self.acknowledge_decision(self.b, "antigravity", 2)
        recovered = cli(self.b, *recovery, "--policy-revision", "2")
        self.assertEqual(recovered["record"]["policy_revision"], 2)
        self.assertEqual(recovered["record"]["checkpoint"]["commit"], commit)

    def test_simultaneous_decision_records_preserve_revisions_and_reject_duplicate_source(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            codex = pool.submit(self.record_decision, self.a, "codex", "owner-fixture-a")
            antigravity = pool.submit(self.record_decision, self.b, "antigravity", "owner-fixture-b")
            self.assertEqual({codex.result()["policy"]["revision"], antigravity.result()["policy"]["revision"]}, {1, 2})
        duplicate = self.record_decision(self.b, "antigravity", "owner-fixture-a", success=False)
        self.assertIn("already recorded", duplicate)
        self.assertEqual(cli(self.a, "decision-status")["policy"]["revision"], 2)
        denied = cli(self.b, "decision-record", "--session", "antigravity-lead", "--platform", "antigravity",
                     "--source", "owner-private", "--note", "password=synthetic-private-example", success=False)
        self.assertIn("Potential credential", denied)
        self.assertEqual(cli(self.b, "decision-status")["policy"]["revision"], 2)

    def test_merge_lock_serializes_and_done_rejects_unmerged_commit(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        b = self.claim(self.b, "M0-03", "b-lead", "antigravity")
        ac = self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        self.branch_checkpoint(self.b, b, "b-lead", "docs/cost.md")
        cli(self.a, "review", "--task", "M0-01", "--session", "a-lead", "--result", "pass", "--note", "Tests passed.")
        cli(self.b, "review", "--task", "M0-03", "--session", "b-lead", "--result", "pass", "--note", "Checks passed.")
        cli(self.a, "merge-lock", "--task", "M0-01", "--session", "a-lead", "--note", "Review verified.")
        self.assertIn("Merge lock held", cli(self.b, "merge-lock", "--task", "M0-03", "--session", "b-lead", "--note", "Waiting", success=False))
        self.assertIn("not reachable", cli(self.a, "done", "--task", "M0-01", "--session", "a-lead", "--commit", ac, "--note", "not merged", success=False))
        paused = cli(self.a, "pause", "--task", "M0-01", "--session", "a-lead", "--note", "Pause prior to merge.")
        self.assertIsNone(paused["merge"])
        cli(self.b, "merge-lock", "--task", "M0-03", "--session", "b-lead", "--note", "Review verified.")

    def test_pause_without_changes_mailbox_and_scope_denial(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        self.assertIn("No verified checkpoint", cli(self.a, "pause", "--task", "M0-01", "--session", "a-lead", "--note", "low quota", success=False))
        cli(self.a, "pause", "--task", "M0-01", "--session", "a-lead", "--note", "Nothing edited.", "--no-changes")
        self.assertIn("M0-02", cli(self.a, "status")["eligible"])
        message = cli(self.a, "send", "--session", "a-lead", "--to", "antigravity", "--message", "Task available; inspect latest state.")
        inbox = cli(self.b, "inbox", "--session", "b-lead", "--platform", "antigravity")
        self.assertEqual(inbox["messages"][0]["id"], message["message_id"])
        self.assertIn("different session", cli(self.a, "ack", "--session", "a-lead", "--platform", "codex", "--message-id", message["message_id"], success=False))
        cli(self.b, "ack", "--session", "b-lead", "--platform", "antigravity", "--message-id", message["message_id"])
        self.assertEqual(cli(self.b, "inbox", "--session", "b-lead", "--platform", "antigravity")["messages"], [])
        self.assertIn("Potential credential", cli(self.a, "send", "--session", "a-lead", "--to", "antigravity", "--message", "api_key=synthetic-long-secret-example", success=False))
        c = self.claim(self.a, "M0-01", "a-lead")
        git(self.a, "checkout", "-b", c["branch"], c["base_commit"])
        (self.a / "outside.txt").write_text("nonowned", encoding="utf-8")
        git(self.a, "add", "outside.txt")
        git(self.a, "commit", "-m", "wrong scope")
        commit = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", f"{c['branch']}:{c['branch']}")
        self.assertIn("outside claimed path", cli(self.a, "checkpoint", "--task", "M0-01", "--session", "a-lead", "--branch", c["branch"], "--commit", commit, "--note", "not allowed", success=False))

    def test_scope_extension_enforces_active_and_paused_reservations(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        b = self.claim(self.b, "M0-03", "b-lead", "antigravity")
        self.branch_checkpoint(self.b, b, "b-lead", "docs/cost.md")
        cli(self.b, "pause", "--task", "M0-03", "--session", "b-lead", "--note", "Preserve partial branch.")
        denied = cli(self.a, "extend-scope", "--task", "M0-01", "--session", "a-lead", "--path", "docs/cost.md",
                     "--note", "Would intersect cost work.", success=False)
        self.assertIn("conflicts with M0-03 (PARTIAL)", denied)
        accepted = cli(self.a, "extend-scope", "--task", "M0-01", "--session", "a-lead", "--path", "new-fixtures",
                       "--resource", "fixture-generation", "--note", "Additional synthetic fixture belongs to toolchain.")
        self.assertIn("new-fixtures", accepted["record"]["scope"]["paths"])
        self.branch_checkpoint(self.a, a, "a-lead", "new-fixtures/data.txt")

    def test_done_rejects_unreviewed_extra_or_reverted_reviewed_tree(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        cli(self.a, "review", "--task", "M0-01", "--session", "a-lead", "--result", "pass", "--note", "Reviewed.")
        cli(self.a, "merge-lock", "--task", "M0-01", "--session", "a-lead", "--note", "Ready.")
        git(self.a, "checkout", "main")
        git(self.a, "merge", "--no-ff", a["branch"], "-m", "merge")
        extra = self.a / "tools/build/extra"
        extra.write_text("unreviewed", encoding="utf-8")
        git(self.a, "add", "tools/build/extra")
        git(self.a, "commit", "-m", "extra path")
        bad = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", "main")
        self.assertIn("unreviewed changed paths", cli(self.a, "done", "--task", "M0-01", "--session", "a-lead", "--commit", bad, "--note", "cannot certify", success=False))
        git(self.a, "rm", "tools/build/extra")
        git(self.a, "rm", "tools/build/config")
        git(self.a, "commit", "-m", "revert both")
        bad2 = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", "main")
        self.assertIn("differs from reviewed checkpoint", cli(self.a, "done", "--task", "M0-01", "--session", "a-lead", "--commit", bad2, "--note", "cannot certify", success=False))

    def test_recovery_requires_explicit_stop_and_preserves_checkpoint(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        commit = self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        denied = cli(self.b, "recover", "--task", "M0-01", "--session", "b-lead", "--from-session", "a-lead", "--platform", "antigravity", "--note", "No confirmation.", success=False)
        self.assertIn("explicit --confirm-stopped", denied)
        recovered = cli(self.b, "recover", "--task", "M0-01", "--session", "b-lead", "--from-session", "a-lead", "--platform", "antigravity", "--confirm-stopped", "--note", "Confirmed lead exited; only pushed work recoverable.")
        self.assertEqual(recovered["record"]["session"], "b-lead")
        self.assertEqual(recovered["record"]["checkpoint"]["commit"], commit)
        self.assertIsNone(recovered["record"]["review"])
        self.assertIn("does not own", cli(self.a, "pause", "--task", "M0-01", "--session", "a-lead", "--note", "Former owner cannot write.", success=False))
        self.assertIn("protected governance", cli(self.b, "extend-scope", "--task", "M0-01", "--session", "b-lead", "--path", "docs/autodev", "--note", "Forbidden", success=False))

    def test_merged_but_unrecorded_cannot_release_merge_lock(self):
        a = self.claim(self.a, "M0-01", "a-lead")
        self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        cli(self.a, "review", "--task", "M0-01", "--session", "a-lead", "--result", "pass", "--note", "Reviewed.")
        cli(self.a, "merge-lock", "--task", "M0-01", "--session", "a-lead", "--note", "Ready.")
        git(self.a, "checkout", "main")
        git(self.a, "merge", "--no-ff", a["branch"], "-m", "merge")
        actual = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", "main")
        self.assertIn("already reached main", cli(self.a, "pause", "--task", "M0-01", "--session", "a-lead", "--note", "cannot", success=False))
        rec = cli(self.b, "recover", "--task", "M0-01", "--session", "b-lead", "--from-session", "a-lead", "--platform", "antigravity", "--confirm-stopped", "--note", "Old session exited; verified old review and remote merge.")
        self.assertEqual(rec["merge"]["session"], "b-lead")
        self.assertEqual(rec["status"], "REVIEW")
        cli(self.b, "done", "--task", "M0-01", "--session", "b-lead", "--commit", actual, "--note", "Replacement lead ran integration tests on actual main.")
        self.assertIsNone(cli(self.b, "status")["merge"])

    def test_done_accepts_post_review_task_evidence_doc_only(self):
        # Register M0-01 with its task evidence doc in scope, matching production registry entries.
        reg = json.loads((self.a / REGISTRY_PATH).read_text(encoding="utf-8"))
        reg["tasks"]["M0-01"]["paths"] = ["tools/build", "docs/autodev/evidence/M0-01.md"]
        reg["tasks"]["M0-02"]["paths"] = ["tools", "docs/autodev/evidence/M0-02.md"]
        (self.a / REGISTRY_PATH).write_text(json.dumps(reg), encoding="utf-8")
        git(self.a, "add", REGISTRY_PATH)
        git(self.a, "commit", "-m", "add evidence paths to scope")
        git(self.a, "push", "origin", "main")
        git(self.b, "pull", "--ff-only", "origin", "main")

        a = self.claim(self.a, "M0-01", "a-lead")
        self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        cli(self.a, "review", "--task", "M0-01", "--session", "a-lead", "--result", "pass", "--note", "Reviewed code.")
        cli(self.a, "merge-lock", "--task", "M0-01", "--session", "a-lead", "--note", "Ready.")

        git(self.a, "checkout", "main")
        git(self.a, "merge", "--no-ff", a["branch"], "-m", "merge reviewed code")
        ev = self.a / "docs/autodev/evidence/M0-01.md"
        ev.parent.mkdir(parents=True, exist_ok=True)
        ev.write_text("# M0-01 live proof\n", encoding="utf-8")
        git(self.a, "add", "docs/autodev/evidence/M0-01.md")
        git(self.a, "commit", "-m", "docs(m0-01): record post-merge proof")
        final_main = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", "main")

        res = cli(self.a, "done", "--task", "M0-01", "--session", "a-lead", "--commit", final_main, "--note", "Verified.")
        self.assertEqual(res["status"], "DONE")
        self.assertIsNone(res["merge"])

    def test_recover_reopen_review_clears_post_merge_fix_deadlock(self):
        git(self.a, "checkout", "main")
        (self.a / "README.md").write_text("concurrent main change\n", encoding="utf-8")
        git(self.a, "add", "README.md")
        git(self.a, "commit", "-m", "unrelated main change before merge")
        git(self.a, "push", "origin", "main")

        a = self.claim(self.a, "M0-01", "a-lead")
        self.branch_checkpoint(self.a, a, "a-lead", "tools/build/config")
        cli(self.a, "review", "--task", "M0-01", "--session", "a-lead", "--result", "pass", "--note", "Reviewed.")
        # Simulate another main change landing between claim and merge-lock, merged at integration time.
        git(self.a, "checkout", "main")
        (self.a / "AGENTS.md").write_text("governance update on main\n", encoding="utf-8")
        git(self.a, "add", "AGENTS.md")
        git(self.a, "commit", "-m", "governance update on main")
        git(self.a, "push", "origin", "main")
        git(self.a, "checkout", a["branch"])
        cli(self.a, "merge-lock", "--task", "M0-01", "--session", "a-lead", "--note", "Ready.")

        git(self.a, "checkout", "main")
        git(self.a, "merge", "--no-ff", a["branch"], "-m", "merge reviewed code")
        (self.a / "tools/build/config").write_text("fixed post-merge\n", encoding="utf-8")
        git(self.a, "add", "tools/build/config")
        git(self.a, "commit", "-m", "fix post-merge workflow")
        fix_commit = git(self.a, "rev-parse", "HEAD")
        git(self.a, "push", "origin", "main")

        # Push the merged main fix commit onto the task branch and reopen review cleanly.
        git(self.a, "push", "origin", f"{fix_commit}:{a['branch']}")
        updated_tip = fix_commit

        rec = cli(
            self.b, "recover", "--task", "M0-01", "--session", "b-lead",
            "--from-session", "a-lead", "--platform", "antigravity",
            "--confirm-stopped", "--reopen-review",
            "--note", "Prior lead exited holding merge-lock after post-merge fix.",
        )
        self.assertEqual(rec["status"], "IN_PROGRESS")
        self.assertIsNone(rec["merge"])
        self.assertEqual(rec["record"]["checkpoint"]["commit"], updated_tip)
        self.assertIsNone(rec["record"]["review"])

        cli(self.b, "review", "--task", "M0-01", "--session", "b-lead", "--result", "pass", "--note", "Reviewed fix.")
        cli(self.b, "merge-lock", "--task", "M0-01", "--session", "b-lead", "--note", "Ready.")
        git(self.b, "checkout", "main")
        git(self.b, "pull", "--ff-only", "origin", "main")
        git(self.b, "merge", "--no-ff", updated_tip, "-m", "merge reviewed fix")
        final_main = git(self.b, "rev-parse", "HEAD")
        git(self.b, "push", "origin", "main")

        done_res = cli(self.b, "done", "--task", "M0-01", "--session", "b-lead", "--commit", final_main, "--note", "Verified.")
        self.assertEqual(done_res["status"], "DONE")
        self.assertIsNone(done_res["merge"])


if __name__ == "__main__":
    unittest.main()

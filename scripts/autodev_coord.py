#!/usr/bin/env python3
"""Cooperative, Git-backed task coordination. No agent launch, quota API, or deployment.

Use from a trusted, authenticated clone. Writes only the dedicated coordination ref
via normal fast-forward Git pushes; never changes the checked-out tree or main.
Notes are public repository metadata, not a secret or market-data store.
"""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys
import tempfile
import time
import uuid

STATE_PATH = "docs/autodev/coordination.json"
REGISTRY_PATH = "docs/autodev/task_registry.json"
PROTECTED_PATHS = {
    STATE_PATH, REGISTRY_PATH, "AGENTS.md",
    "docs/autodev/AUTONOMOUS_CODING.md", "docs/autodev/OWNER_DECISIONS.md",
    "scripts/autodev_coord.py", "scripts/tests/test_autodev_coord.py",
    ".agents/skills/autonomously-code-this",
}
VERSION = 1
PLATFORMS = ("codex", "antigravity")
ACTIVE = {"IN_PROGRESS", "REVIEW"}
INBOX_SESSION = re.compile(r"^(codex|antigravity)-inbox-")
BLOCKER_REASONS = ("BLOCKED", "AUTH_REQUIRED", "APPROVAL_REQUIRED", "OWNER_ACTION_REQUIRED", "TEST_FAILED")
PAUSED = {"PARTIAL", "BLOCKED"}
STATUSES = {"TODO", "DONE"} | ACTIVE | PAUSED
IDENT = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
TASK = re.compile(r"^M([0-9]+)-[0-9]+(?:-[A-Za-z0-9]+)*$")
SECRET = re.compile(
    r"github_pat_[a-zA-Z0-9_]+|gh[pousr]_[A-Za-z0-9_]{15,}|"
    r"AIza[A-Za-z0-9_-]{20,}|"
    r"https?://(?:www\.)?hc-ping\.com/[a-f0-9-]{12,}|"
    r"bearer\s+[a-zA-Z0-9._-]{12,}|"
    r"(?:client_secret|api_key|ingest_hmac_secret|data_repo_token|password)\s*[:=]\s*\S{6,}",
    re.IGNORECASE,
)


class CoordError(Exception):
    """Action denied or unable to verify a prerequisite."""


class RemoteUnavailable(CoordError):
    """Remote Git could not be reached or read."""


def utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def note(text: str, *, limit: int = 1800) -> str:
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        raise CoordError(f"Use a nonempty sanitized note of at most {limit} characters.")
    if any(ord(c) < 32 and c not in "\n\t" for c in text) or SECRET.search(text):
        raise CoordError("Potential credential/control character in public coordination note; remove it.")
    return text.strip()


def ident(text: str, label: str) -> str:
    if not isinstance(text, str) or not IDENT.fullmatch(text):
        raise CoordError(f"Invalid {label}; use 1–100 letters, digits, dots, hyphens or underscores.")
    return text


def sha(text: str) -> str:
    if not isinstance(text, str) or not SHA.fullmatch(text):
        raise CoordError("Supply a full lowercase Git commit SHA.")
    return text


def quota_observation(text: str, platform: str) -> str:
    text = text.strip().upper()
    if text == "CREDITS":
        if platform != "codex":
            raise CoordError("Only Codex may report verified existing credits.")
        return text
    if text in {"UNKNOWN", "LOW", "EXHAUSTED"}:
        return text
    if re.fullmatch(r"\d{1,3}%", text) and int(text[:-1]) <= 100:
        return text
    raise CoordError("Quota must be an observed percentage, UNKNOWN, LOW, EXHAUSTED or verified Codex CREDITS.")


def low_quota(text: str) -> bool:
    return text in {"LOW", "EXHAUSTED"} or (text.endswith("%") and int(text[:-1]) <= 25)


def initial_state() -> dict:
    return {"schema": VERSION, "tasks": {}, "mailbox": [], "merge": None, "history": []}


def owner_policy(state: dict) -> dict:
    # Loaded legacy ledgers without a decision remain readable at revision zero.
    if "policy" not in state:
        return {"revision": 0, "hold": False, "acknowledged": dict.fromkeys(PLATFORMS, 0), "decisions": []}
    return state["policy"]


def validate_policy(policy: dict) -> None:
    if not isinstance(policy, dict):
        raise CoordError("Invalid owner decision ledger.")
    revision = policy.get("revision")
    decisions = policy.get("decisions")
    acknowledged = policy.get("acknowledged")
    if (
        type(revision) is not int or not isinstance(decisions, list) or revision != len(decisions)
        or type(policy.get("hold")) is not bool or not isinstance(acknowledged, dict)
        or set(acknowledged) != set(PLATFORMS)
        or any(type(value) is not int or not 0 <= value <= revision for value in acknowledged.values())
    ):
        raise CoordError("Invalid owner policy revision or acknowledgments.")
    sources = set()
    hold = False
    for number, row in enumerate(decisions, start=1):
        if (
            not isinstance(row, dict) or type(row.get("revision")) is not int or row["revision"] != number
            or row.get("platform") not in PLATFORMS or type(row.get("hold")) is not bool
            or not isinstance(row.get("at"), str)
        ):
            raise CoordError("Invalid owner decision record.")
        resolution = row.get("resolves")
        if (hold and (type(resolution) is not int or resolution != number - 1 or row["hold"])) or (
            not hold and resolution is not None
        ):
            raise CoordError("Invalid owner policy hold resolution.")
        source = ident(note(row.get("source")), "decision source")
        if source in sources:
            raise CoordError("Duplicate owner decision source.")
        sources.add(source)
        ident(row.get("session"), "decision session")
        note(row.get("note"))
        hold = row["hold"]
    if hold != policy["hold"]:
        raise CoordError("Owner policy hold does not match the latest decision.")


def require_current_policy(state: dict, platform: str, revision: int | None) -> int:
    policy = owner_policy(state)
    current = policy["revision"]
    if policy["hold"]:
        raise CoordError(f"Owner policy revision {current} is on hold. Reconcile the conflict before new work.")
    if (current or revision is not None) and (type(revision) is not int or revision != current):
        raise CoordError(f"Read decision-status and supply current --policy-revision {current} before new work.")
    if current and policy["acknowledged"].get(platform) != current:
        raise CoordError(f"{platform} must acknowledge owner policy revision {current} before new work.")
    if pending_governance(state, platform):
        raise CoordError(f"{platform} must handle its governance inbox before new work.")
    return current


def is_governance(message: dict) -> bool:
    return message.get("governance") is True or "decision_revision" in message


def pending_governance(state: dict, platform: str) -> list[str]:
    return [m["id"] for m in state["mailbox"]
            if m["to"] == platform and not m.get("ack") and is_governance(m)]


def path_prefix(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise CoordError("Registry locks must be repository-relative paths.")
    p = PurePosixPath(path)
    if path in {".", ".."} or ".." in p.parts or p.as_posix() != path or path.endswith("/"):
        raise CoordError(f"Non-canonical lock path: {path!r}")
    return p.parts


def path_within_scope(path: str, paths: list[str]) -> bool:
    p = path_prefix(path)
    return any(p[:len(path_prefix(prefix))] == path_prefix(prefix) for prefix in paths)


def task_evidence_paths(task_id: str, paths: list[str]) -> set[str]:
    candidates = (f"docs/autodev/evidence/{task_id}.md", f"docs/autodev/checkpoints/{task_id}.md")
    return {path for path in candidates if path_within_scope(path, paths)}


def overlap(a: str, b: str) -> bool:
    aa, bb = path_prefix(a), path_prefix(b)
    return aa[:len(bb)] == bb or bb[:len(aa)] == aa


def validate_registry(raw: dict) -> dict:
    if not isinstance(raw, dict) or raw.get("schema") != VERSION or not isinstance(raw.get("tasks"), dict):
        raise CoordError("Invalid task registry schema.")
    tasks = raw["tasks"]
    for task_id, task in tasks.items():
        match = TASK.fullmatch(task_id)
        if not match or not isinstance(task, dict) or task.get("milestone") != f"M{match[1]}":
            raise CoordError(f"Invalid task registry entry: {task_id}")
        if not isinstance(task.get("title"), str) or not task["title"]:
            raise CoordError(f"Missing registry title: {task_id}")
        for key in ("depends_on", "paths", "resources"):
            if not isinstance(task.get(key), list) or not all(isinstance(v, str) for v in task[key]):
                raise CoordError(f"Invalid registry {key}: {task_id}")
        if not task["paths"] and not task["resources"]:
            raise CoordError(f"Task has no lock scope: {task_id}")
        if any(dep not in tasks or dep == task_id for dep in task["depends_on"]):
            raise CoordError(f"Unknown or self dependency: {task_id}")
        for dep in task["depends_on"]:
            if int(tasks[dep]["milestone"][1:]) > int(task["milestone"][1:]):
                raise CoordError(f"Future-milestone dependency: {task_id} -> {dep}")
        for path in task["paths"]:
            path_prefix(path)
        for resource in task["resources"]:
            ident(resource, "resource")
    visiting, visited = set(), set()

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise CoordError(f"Registry dependency cycle at {task_id}")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dep in tasks[task_id]["depends_on"]:
            visit(dep)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in tasks:
        visit(task_id)
    return tasks


def validate_state(state: dict, registry: dict) -> dict:
    if not isinstance(state, dict) or state.get("schema") != VERSION:
        raise CoordError("Invalid coordination state schema; do not overwrite.")
    if not isinstance(state.get("tasks"), dict) or not isinstance(state.get("mailbox"), list) or not isinstance(state.get("history"), list):
        raise CoordError("Invalid coordination state collections; do not overwrite.")
    if state.get("merge") is not None and not isinstance(state["merge"], dict):
        raise CoordError("Invalid merge lock.")
    if "merge" not in state:
        raise CoordError("Missing merge lock field.")
    validate_policy(owner_policy(state))
    for task_id, row in state["tasks"].items():
        if task_id not in registry or not isinstance(row, dict) or row.get("status") not in STATUSES:
            raise CoordError(f"Unknown task or invalid status in state: {task_id}")
        if row["status"] in ACTIVE and not row.get("session"):
            raise CoordError(f"Active task {task_id} lacks ownership.")
        if row["status"] == "DONE" and not row.get("merged_commit"):
            raise CoordError(f"DONE task {task_id} lacks merged commit.")
    retained = [(tid, row) for tid, row in state["tasks"].items() if row_holds_scope(row)]
    for i, (tid, row) in enumerate(retained):
        if any(scopes_conflict(task_scope(state, registry, tid), task_scope(state, registry, other))
               for other, _ in retained[i+1:]):
            raise CoordError(f"State has overlapping retained scope for {tid}; inspect coordination history.")
    lock = state["merge"]
    if lock:
        row = state["tasks"].get(lock.get("task"), {})
        cp = row.get("checkpoint", {})
        if row.get("status") != "REVIEW" or row.get("session") != lock.get("session") or cp.get("commit") != lock.get("reviewed_commit"):
            raise CoordError("Merge lock does not match the active reviewed claim; inspect coordination history.")
    return state


def task_status(state: dict, tid: str) -> str:
    return state["tasks"].get(tid, {}).get("status", "TODO")


def row_holds_scope(row: dict) -> bool:
    return row.get("status") in ACTIVE or (row.get("status") in PAUSED and bool(row.get("checkpoint")))


def scopes_conflict(a: dict, b: dict) -> bool:
    return bool(set(a["resources"]) & set(b["resources"])) or any(
        overlap(pa, pb) for pa in a["paths"] for pb in b["paths"]
    )


def task_scope(state: dict, registry: dict, tid: str) -> dict:
    original = registry[tid]
    retained = state["tasks"].get(tid, {}).get("scope", {})
    result = {
        "paths": sorted(set(original["paths"]) | set(retained.get("paths", []))),
        "resources": sorted(set(original["resources"]) | set(retained.get("resources", []))),
    }
    for path in result["paths"]:
        path_prefix(path)
    for resource in result["resources"]:
        ident(resource, "resource")
    return result


def prerequisites(state: dict, registry: dict, tid: str) -> list[str]:
    task = registry[tid]
    reasons = [
        f"dependency {dep} is {task_status(state, dep)}"
        for dep in task["depends_on"]
        if task_status(state, dep) != "DONE"
    ]
    earlier = [
        other for other, spec in registry.items()
        if int(spec["milestone"][1:]) < int(task["milestone"][1:])
        and task_status(state, other) != "DONE"
    ]
    if earlier:
        reasons.append("prior milestone incomplete: " + ", ".join(earlier))
    return reasons


def blockers(state: dict, registry: dict, tid: str) -> list[str]:
    row = state["tasks"].get(tid, {})
    if row.get("status") == "DONE":
        return ["already DONE"]
    if row.get("status") in ACTIVE:
        return [f"owned by {row['session']}; no automatic takeover"]
    task = task_scope(state, registry, tid)
    reasons = prerequisites(state, registry, tid)
    for other, active in state["tasks"].items():
        if other != tid and row_holds_scope(active) and scopes_conflict(task, task_scope(state, registry, other)):
            reasons.append(f"scope reserved by {other} ({active['status']})")
    return reasons


class Git:
    def __init__(self, remote: str, coord_branch: str, base_branch: str):
        self.remote = ident(remote, "remote")
        self.coord_branch = self.validate_branch(coord_branch)
        self.base_branch = self.validate_branch(base_branch)
        if self.coord_branch == self.base_branch:
            raise CoordError("Coordination and application base branches must differ.")
        self.run("rev-parse", "--git-dir")
        self.run("remote", "get-url", remote)

    @staticmethod
    def run(*args: str, input_text: str | None = None, env: dict | None = None, check: bool = True):
        try:
            result = subprocess.run(
                ["git", *args], input=input_text, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=90,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = RemoteUnavailable if args[0] in {"ls-remote", "fetch"} else CoordError
            raise failure(f"Git command unavailable or timed out ({args[0]}).") from exc
        if check and result.returncode:
            # Git errors can include URLs/credentials. Do not echo them into public notes.
            failure = RemoteUnavailable if args[0] == "fetch" else CoordError
            raise failure(f"Git {args[0]} failed (exit {result.returncode}); inspect locally without exposing credentials.")
        return result

    @classmethod
    def validate_branch(cls, branch: str) -> str:
        if not isinstance(branch, str) or not branch or branch.startswith("-"):
            raise CoordError("Invalid branch name.")
        # --branch resolves @{-N}; full refs deliberately avoid shorthand expansion.
        if cls.run("check-ref-format", f"refs/heads/{branch}", check=False).returncode:
            raise CoordError("Invalid branch name.")
        return branch

    def remote_head(self, branch: str, *, allow_missing: bool = False) -> str | None:
        branch = self.validate_branch(branch)
        ref = f"refs/heads/{branch}"
        for _ in range(4):
            r = self.run("ls-remote", "--exit-code", "--refs", self.remote, ref, check=False)
            if r.returncode == 2 and not r.stdout and allow_missing:
                return None
            if r.returncode:
                failure = CoordError if r.returncode == 2 else RemoteUnavailable
                raise failure(f"Remote ref {branch} unavailable; cannot verify durability.")
            items = [line.split() for line in r.stdout.splitlines() if line.strip()]
            if len(items) != 1 or len(items[0]) != 2 or items[0][1] != ref:
                raise CoordError(f"Ambiguous remote ref {branch}.")
            head = sha(items[0][0])
            if self.run("cat-file", "-e", f"{head}^{{commit}}", check=False).returncode == 0:
                return head
            self.run("fetch", "--no-tags", "--no-write-fetch-head", self.remote, ref)
            if self.run("cat-file", "-e", f"{head}^{{commit}}", check=False).returncode == 0:
                return head
            # Ref could have advanced between ls-remote and fetch.
        raise RemoteUnavailable(f"Remote ref {branch} kept moving; retry safely.")

    def read_json(self, commit: str, path: str) -> dict:
        r = self.run("show", f"{sha(commit)}:{path}", check=False)
        if r.returncode:
            raise CoordError(f"Required file missing from verified commit: {path}")
        try:
            result = json.loads(r.stdout)
        except json.JSONDecodeError as exc:
            raise CoordError(f"Invalid JSON in {path}; refusing to overwrite.") from exc
        return result

    def is_ancestor(self, old: str, new: str) -> bool:
        r = self.run("merge-base", "--is-ancestor", sha(old), sha(new), check=False)
        if r.returncode not in (0, 1):
            raise CoordError("Cannot prove Git commit ancestry; fetch full history if shallow.")
        return r.returncode == 0

    def checkpoint_verified(self, branch: str, commit: str) -> None:
        self.validate_branch(branch)
        if branch in {self.base_branch, self.coord_branch} or not branch.startswith("autodev/"):
            raise CoordError("Checkpoint must use an autodev/ task branch, never main or coordination.")
        if self.remote_head(branch) != sha(commit):
            raise CoordError("Checkpoint SHA is not the current remote task-branch tip; push and verify first.")

    def changed_paths(self, base: str, commit: str) -> set[str]:
        if not self.is_ancestor(base, commit):
            raise CoordError("Commit must contain its assigned base commit.")
        return {
            path for path in self.run("diff", "--name-only", "--no-renames", "-z", sha(base), sha(commit)).stdout.split("\0")
            if path
        }

    def check_scope(self, base: str, commit: str, paths: list[str]) -> set[str]:
        changed = self.changed_paths(base, commit)
        protected = sorted(path for path in changed if any(overlap(path, control) for control in PROTECTED_PATHS))
        if protected:
            raise CoordError("Task branch modifies protected governance controls: " + ", ".join(protected))
        outside = [path for path in changed if not path_within_scope(path, paths)]
        if outside:
            raise CoordError("Checkpoint changes files outside claimed path scope: " + ", ".join(sorted(outside)))
        return changed

    def tree_entry(self, commit: str, path: str) -> str | None:
        raw = self.run("--literal-pathspecs", "ls-tree", "-z", sha(commit), "--", path).stdout
        matches = [line.split("\t", 1)[0] for line in raw.split("\0") if line and line.split("\t", 1)[1] == path]
        if len(matches) > 1:
            raise CoordError("Ambiguous integration tree entry.")
        return matches[0] if matches else None  # mode, type and object SHA; None means deleted/absent.

    def verify_integration(
        self,
        task_base: str,
        reviewed: str,
        main_base: str,
        merged: str,
        paths: list[str],
        allowed_evidence_paths: set[str] | None = None,
    ) -> None:
        evidence = allowed_evidence_paths or set()
        accepted_paths = self.check_scope(task_base, reviewed, paths)
        integration_paths = self.check_scope(main_base, merged, paths)
        extra = sorted(integration_paths - accepted_paths - evidence)
        if extra:
            raise CoordError("Integration includes unreviewed changed paths: " + ", ".join(extra))
        mismatch = sorted(
            path for path in accepted_paths
            if path not in evidence and self.tree_entry(reviewed, path) != self.tree_entry(merged, path)
        )
        if mismatch:
            raise CoordError("Integration tree differs from reviewed checkpoint: " + ", ".join(mismatch))

    def make_commit(self, parent: str, state: dict, message: str) -> str:
        # Use alternate index; never modify working tree, current index or checked-out branch.
        with tempfile.TemporaryDirectory(prefix="psx-coord-index-") as d:
            env = dict(os.environ, GIT_INDEX_FILE=os.path.join(d, "index"))
            env.setdefault("GIT_AUTHOR_NAME", "PSX AutoDev Coordinator")
            env.setdefault("GIT_AUTHOR_EMAIL", "autodev-coordinator@users.noreply.github.com")
            env.setdefault("GIT_COMMITTER_NAME", env["GIT_AUTHOR_NAME"])
            env.setdefault("GIT_COMMITTER_EMAIL", env["GIT_AUTHOR_EMAIL"])
            self.run("read-tree", sha(parent), env=env)
            payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
            blob = self.run("hash-object", "-w", "--stdin", input_text=payload, env=env).stdout.strip()
            self.run("update-index", "--add", "--cacheinfo", f"100644,{blob},{STATE_PATH}", env=env)
            tree = self.run("write-tree", env=env).stdout.strip()
            return sha(self.run("commit-tree", tree, "-p", parent, "-m", message, env=env).stdout.strip())

    def push(self, commit: str) -> None:
        # No force, no rebase of coordination state. Competing writer's different tree
        # prevents fast-forward; caller must fetch, re-evaluate and reconstruct.
        self.run("push", "--porcelain", self.remote, f"{sha(commit)}:refs/heads/{self.coord_branch}", check=False)

    def contains_coord_commit(self, commit: str) -> tuple[bool, str | None]:
        head = self.remote_head(self.coord_branch, allow_missing=True)
        return bool(head and self.is_ancestor(commit, head)), head

    def snapshot(self) -> tuple[str, dict, str | None, dict]:
        base = self.remote_head(self.base_branch)
        assert base
        registry = validate_registry(self.read_json(base, REGISTRY_PATH))
        head = self.remote_head(self.coord_branch, allow_missing=True)
        state = validate_state(self.read_json(head, STATE_PATH), registry) if head else initial_state()
        return base, registry, head, state

    def init(self) -> dict:
        for attempt in range(6):
            base, _, head, _ = self.snapshot()
            if head:
                return {"initialized": True, "coordination_commit": head, "existing": True}
            commit = self.make_commit(base, initial_state(), "chore(autodev): initialize coordination state")
            self.push(commit)
            accepted, verified_head = self.contains_coord_commit(commit)
            if accepted:
                return {"initialized": True, "coordination_commit": verified_head, "existing": False}
            if verified_head:
                # Another initializer won. Verify contents on next read.
                continue
            time.sleep(0.1 * (attempt + 1))
        raise CoordError("Cannot initialize coordination ref; no success claimed.")

    def transact(self, args: argparse.Namespace) -> dict:
        for attempt in range(6):
            base, registry, head, current = self.snapshot()
            if not head:
                raise CoordError("Coordination ref not initialized; run init.")
            state = copy.deepcopy(current)
            result = transition(state, registry, args, self, base)
            validate_state(state, registry)
            commit = self.make_commit(head, state, f"chore(autodev): {args.command}")
            self.push(commit)
            accepted, verified_head = self.contains_coord_commit(commit)
            if accepted:
                # A newer commit may already encompass ours; return the operation's
                # immutable committed state result, not misleadingly the newer task state.
                verified = self.read_json(commit, STATE_PATH)
                if verified != state:
                    raise CoordError("Coordination readback differs from the submitted state.")
                return {**result, "coordination_commit": commit, "remote_coordination_head": verified_head}
            time.sleep(0.1 * (attempt + 1))
        raise CoordError("Coordination changed repeatedly or push denied; no successful update verified.")


def event(state: dict, args: argparse.Namespace, **extra) -> None:
    state["history"].append({"at": utc(), "action": args.command, "session": args.session, **extra})
    # Full historical snapshots live in branch commits. Keep head compact.
    del state["history"][:-300]


def add_mailbox_messages(state: dict, *messages: dict) -> None:
    # Prior acknowledged messages remain in the coordination branch's commits.
    outstanding = [message for message in state["mailbox"] if not message.get("ack")]
    recent = [message for message in state["mailbox"] if message.get("ack")][-50:]
    if len(outstanding) + len(recent) + len(messages) > 300:
        raise CoordError("Mailbox full; acknowledge outstanding messages before adding more.")
    state["mailbox"] = outstanding + recent + list(messages)


def record_decision(state: dict, args: argparse.Namespace) -> dict:
    policy = owner_policy(state)
    source = ident(note(args.source), "decision source")
    summary = note(args.note)
    if any(decision["source"] == source for decision in policy["decisions"]):
        raise CoordError("Owner decision source is already recorded. Read decision-status.")
    if policy["hold"]:
        if args.resolves != policy["revision"]:
            raise CoordError(f"Resolve the current owner policy hold with --resolves {policy['revision']}.")
    elif args.resolves is not None:
        raise CoordError("No owner policy hold to resolve.")

    revision = policy["revision"] + 1
    authored_at = utc()
    decision = {"revision": revision, "platform": args.platform, "session": args.session,
                "source": source, "note": summary, "hold": args.hold, "resolves": args.resolves, "at": authored_at}
    notification = f"Read the shared owner decision log and acknowledge revision {revision} before new work."
    if args.hold:
        notification = f"Shared owner policy is on hold at revision {revision}. Reconcile before new work."
    add_mailbox_messages(state, *(
        {"id": uuid.uuid4().hex, "from": args.session, "to": provider, "message": notification,
         "decision_revision": revision, "at": authored_at, "ack": None}
        for provider in PLATFORMS
    ))
    policy["decisions"].append(decision)
    policy.update(revision=revision, hold=args.hold)
    state["policy"] = policy
    event(state, args, revision=revision, platform=args.platform, hold=args.hold)
    return {"policy": policy}


def acknowledge_decision(state: dict, args: argparse.Namespace) -> dict:
    policy = owner_policy(state)
    current = policy["revision"]
    if not current or args.revision != current:
        raise CoordError("Read decision-status and acknowledge the current recorded owner policy revision.")
    if policy["acknowledged"][args.platform] == current:
        raise CoordError("This platform already acknowledged the current owner policy revision.")
    policy["acknowledged"][args.platform] = current
    acknowledgment = {"session": args.session, "at": utc()}
    for message in state["mailbox"]:
        revision = message.get("decision_revision")
        if message["to"] == args.platform and not message.get("ack") and type(revision) is int and revision <= current:
            message["ack"] = acknowledgment
    event(state, args, revision=current, platform=args.platform)
    return {"policy": policy}


def owned(state: dict, tid: str, session: str) -> dict:
    row = state["tasks"].get(tid)
    if not row or row.get("status") not in ACTIVE or row.get("session") != session:
        raise CoordError(f"{session} does not own active task {tid}; no automatic takeover.")
    return row


def claim(state: dict, registry: dict, args: argparse.Namespace, git: Git, base: str) -> dict:
    policy_revision = require_current_policy(state, args.platform, args.policy_revision)
    quota = quota_observation(args.quota, args.platform)
    if low_quota(quota):
        raise CoordError("Do not start work at 25% or less (or observed LOW/EXHAUSTED); hand off instead.")
    if any(row.get("session") == args.session and row.get("status") in ACTIVE for row in state["tasks"].values()):
        raise CoordError("Session already owns an active task; complete or pause it first.")
    candidates = [args.task] if args.task else list(registry)
    eligible = [tid for tid in candidates if not blockers(state, registry, tid) and (task_status(state, tid) != "BLOCKED" or args.resume_blocked)]
    if not eligible:
        details = {tid: blockers(state, registry, tid) for tid in candidates}
        raise CoordError("No eligible task: " + json.dumps(details))
    tid = eligible[0]
    previous = state["tasks"].get(tid, {})
    if previous.get("status") == "BLOCKED" and not args.resume_blocked:
        raise CoordError("Task has a recorded blocker. Inspect it and pass --resume-blocked only after resolving it.")
    checkpoint = previous.get("checkpoint")
    if checkpoint:
        git.checkpoint_verified(checkpoint["branch"], checkpoint["commit"])
        branch = checkpoint["branch"]
        if args.branch and args.branch != branch:
            raise CoordError("Resume existing checkpoint branch; do not replace durable partial work.")
    else:
        branch = args.branch or f"autodev/{tid.lower()}-{args.session.lower()}"
        git.validate_branch(branch)
        if not branch.startswith("autodev/") or branch in {git.coord_branch, git.base_branch}:
            raise CoordError("Task branch must be an autodev/ branch distinct from coordination and main.")
        if git.remote_head(branch, allow_missing=True):
            raise CoordError("Unrecorded branch already exists; inspect it and choose an unused branch explicitly.")
    row = {
        **previous,
        "status": "IN_PROGRESS",
        "session": args.session,
        "platform": args.platform,
        "branch": branch,
        "base_commit": previous.get("base_commit", base) if checkpoint else base,
        "claimed_at": utc(),
        "updated_at": utc(),
        "scope": task_scope(state, registry, tid),
        "quota": quota,
        "policy_revision": policy_revision,
        "review": None,
    }
    row.pop("blocker_reason", None)
    state["tasks"][tid] = row
    event(state, args, task=tid, branch=branch)
    return {"task": tid, "status": row["status"], "branch": branch, "base_commit": row["base_commit"], "checkpoint": checkpoint,
            "paths": row["scope"]["paths"], "resources": row["scope"]["resources"], "quota": quota,
            "policy_revision": policy_revision}


def transition(state: dict, registry: dict, args: argparse.Namespace, git: Git, base: str) -> dict:
    command = args.command
    ident(args.session, "session")
    tid = getattr(args, "task", None)
    if tid is not None and tid not in registry:
        raise CoordError(f"Unknown task {tid}; consult registry.")
    inbox_session = INBOX_SESSION.match(args.session)
    if inbox_session:
        if command not in {"ack", "decision-ack", "send"}:
            raise CoordError("Inbox-only sessions may only acknowledge or reply.")
        if getattr(args, "platform", inbox_session[1]) != inbox_session[1]:
            raise CoordError("Inbox-only sessions must use their own provider identity.")
        if command == "send" and args.governance:
            raise CoordError("Inbox-only replies cannot create governance gates.")
    if command == "claim":
        return claim(state, registry, args, git, base)
    if command == "decision-record":
        return record_decision(state, args)
    if command == "decision-ack":
        return acknowledge_decision(state, args)
    if command == "send":
        msg = {"id": uuid.uuid4().hex, "from": args.session, "to": ident(args.to, "recipient"),
               "message": note(args.message), "at": utc(), "ack": None}
        if args.governance:
            if msg["to"] not in PLATFORMS:
                raise CoordError("Address governance messages to a provider mailbox.")
            msg["governance"] = True
        add_mailbox_messages(state, msg)
        event(state, args, message_id=msg["id"], recipient=msg["to"])
        return {"message_id": msg["id"], "to": msg["to"]}
    if command == "ack":
        msg = next((m for m in state["mailbox"] if m["id"] == args.message_id), None)
        if not msg or msg["to"] not in {args.session, args.platform}:
            raise CoordError("Message not found or addressed to a different session/platform.")
        if inbox_session and msg["to"] != args.platform:
            raise CoordError("Inbox-only sessions may only handle their own provider mailbox.")
        if msg.get("ack"):
            raise CoordError("Message already acknowledged.")
        if "decision_revision" in msg:
            raise CoordError("Read decision-status and use decision-ack for a policy notice.")
        msg["ack"] = {"session": args.session, "at": utc()}
        event(state, args, message_id=msg["id"])
        return {"ack": msg["id"]}
    assert tid
    if command == "recover":
        policy_revision = require_current_policy(state, args.platform, args.policy_revision)
        old = ident(args.from_session, "prior session")
        if old == args.session or not args.confirm_stopped:
            raise CoordError("Hard-cutoff recovery requires another session and explicit --confirm-stopped based on actual evidence.")
        quota = quota_observation(args.quota, args.platform)
        if low_quota(quota):
            raise CoordError("Insufficient observed quota to resume a task safely.")
        if any(row.get("session") == args.session and row.get("status") in ACTIVE for row in state["tasks"].values()):
            raise CoordError("Replacement session already owns a task.")
        reason = note(args.note)
        row = owned(state, tid, old)
        cp = row.get("checkpoint")
        branch = row["branch"]
        head = git.remote_head(branch, allow_missing=True)
        if not head and cp:
            raise CoordError("Prior durable checkpoint disappeared; investigate instead of overwriting.")
        lock = state["merge"]
        owns_lock = bool(lock and lock.get("task") == tid and lock.get("session") == old)
        remote_main = git.remote_head(git.base_branch)
        assert remote_main
        merged_before_recovery = bool(owns_lock and cp and git.is_ancestor(cp["commit"], remote_main))
        scope_base = row["base_commit"]
        if merged_before_recovery and args.reopen_review and lock.get("main_base") and head and git.is_ancestor(lock["main_base"], head):
            scope_base = lock["main_base"]
        if head:
            git.checkpoint_verified(branch, head)
            git.check_scope(scope_base, head, task_scope(state, registry, tid)["paths"])
            if cp and not git.is_ancestor(cp["commit"], head):
                raise CoordError("Prior branch rewrote verified checkpoint history.")
        if merged_before_recovery:
            if args.reopen_review:
                row["base_commit"] = scope_base
                if head and (not cp or cp["commit"] != head):
                    row["checkpoint"] = {"branch": branch, "commit": head, "note": "Recovered pushed branch tip for fresh review.", "at": utc()}
                row["review"] = None
                row["status"] = "IN_PROGRESS"
                state["merge"] = None
            elif head != cp["commit"]:
                raise CoordError("Reviewed code reached main but task branch also advanced; isolate extra work manually (or use --reopen-review).")
            else:
                lock["session"] = args.session
                lock["recovered_from"] = old
                # Preserve reviewed checkpoint and lock until replacement independently verifies merged tree/tests.
        else:
            if head and (not cp or cp["commit"] != head):
                row["checkpoint"] = {"branch": branch, "commit": head, "note": "Recovered pushed branch tip only; independent review required.", "at": utc()}
            row["review"] = None
            row["status"] = "IN_PROGRESS"
            if owns_lock:
                state["merge"] = None
        row.update(session=args.session, platform=args.platform, quota=quota, recovered_from=old,
                   recovery_note=reason, updated_at=utc(), policy_revision=policy_revision)
        event(state, args, task=tid, status=row["status"], recovered_from=old)
        return {"task": tid, "status": row["status"], "record": row, "merge": state["merge"],
                "warning": "Prior session stop was asserted, not process-verified. Unpushed work is not recovered."}
    row = owned(state, tid, args.session)
    if command in {"extend-scope", "review", "merge-lock"}:
        require_current_policy(state, row["platform"], row.get("policy_revision", 0))
    lock = state["merge"]
    owns_lock = bool(lock and lock.get("task") == tid and lock.get("session") == args.session)
    if command == "extend-scope":
        if owns_lock or row["status"] != "IN_PROGRESS":
            raise CoordError("Only widen an active implementation claim before review and merge authorization.")
        if not args.path and not args.resource:
            raise CoordError("Specify at least one --path or --resource.")
        for path in args.path:
            path_prefix(path)
            if any(overlap(path, control) for control in PROTECTED_PATHS):
                raise CoordError("Cannot extend scope across protected governance controls.")
        for resource in args.resource:
            ident(resource, "resource")
        scope = task_scope(state, registry, tid)
        widened = {
            "paths": sorted(set(scope["paths"]) | set(args.path)),
            "resources": sorted(set(scope["resources"]) | set(args.resource)),
        }
        for other, active in state["tasks"].items():
            if other != tid and row_holds_scope(active) and scopes_conflict(widened, task_scope(state, registry, other)):
                raise CoordError(f"Scope extension conflicts with {other} ({active['status']}); defer or split work.")
        row["scope"] = widened
        row["scope_rationale"] = note(args.note)
        row["review"] = None
    elif command == "checkpoint":
        if owns_lock:
            raise CoordError("Merge lock held. Complete merge or pause before changing reviewed code.")
        if args.branch != row["branch"]:
            raise CoordError("Checkpoint branch must match the claimed task branch.")
        git.checkpoint_verified(args.branch, args.commit)
        git.check_scope(row["base_commit"], args.commit, task_scope(state, registry, tid)["paths"])
        if row.get("checkpoint") and not git.is_ancestor(row["checkpoint"]["commit"], args.commit):
            raise CoordError("Checkpoint rewrites previous work; only fast-forward task checkpoints are allowed.")
        row.update(status="IN_PROGRESS", checkpoint={"branch": args.branch, "commit": args.commit, "note": note(args.note), "at": utc()}, review=None)
        if args.quota is not None:
            row["quota"] = quota_observation(args.quota, row["platform"])
    elif command == "review":
        if owns_lock:
            raise CoordError("Cannot change review while merge lock is held.")
        cp = row.get("checkpoint")
        if not cp:
            raise CoordError("Publish and verify a checkpoint before independent review.")
        git.checkpoint_verified(cp["branch"], cp["commit"])
        # The human-facing lead asserts review; this script cannot itself run or certify the checks.
        row["review"] = {"result": args.result, "session": args.session, "commit": cp["commit"],
                         "evidence": note(args.note), "at": utc()}
        row["status"] = "REVIEW" if args.result == "pass" else "IN_PROGRESS"
    elif command == "merge-lock":
        missing = prerequisites(state, registry, tid)
        if missing:
            raise CoordError("Prerequisites no longer satisfied: " + "; ".join(missing))
        if lock:
            raise CoordError(f"Merge lock held by {lock['session']} for {lock['task']}; no automatic takeover.")
        cp, review = row.get("checkpoint"), row.get("review")
        if row["status"] != "REVIEW" or not cp or not review or review["result"] != "pass" or review["commit"] != cp["commit"]:
            raise CoordError("Independent passing review tied to current checkpoint is required.")
        git.checkpoint_verified(cp["branch"], cp["commit"])
        if git.remote_head(git.base_branch) != base:
            raise CoordError("Main moved during authorization; retry and re-check current integration.")
        state["merge"] = {"task": tid, "session": args.session, "main_base": base,
                          "reviewed_commit": cp["commit"], "note": note(args.note), "at": utc()}
    elif command == "done":
        missing = prerequisites(state, registry, tid)
        if missing:
            raise CoordError("Prerequisites no longer satisfied: " + "; ".join(missing))
        cp, review = row.get("checkpoint"), row.get("review")
        if not owns_lock or not cp or not review or review["result"] != "pass":
            raise CoordError("Task requires a passing review and its own merge lock to finish.")
        merged = sha(args.commit)
        main = git.remote_head(git.base_branch)
        assert main
        if not git.is_ancestor(merged, main):
            raise CoordError("Claimed integration commit is not reachable from current remote main.")
        if not git.is_ancestor(cp["commit"], merged) or not git.is_ancestor(lock["main_base"], merged):
            raise CoordError("Integration must contain both the reviewed checkpoint and merge-base main (no squash/rewrite).")
        if lock["reviewed_commit"] != cp["commit"] or review["commit"] != cp["commit"]:
            raise CoordError("Merge lock/review doesn't match checkpoint.")
        if merged != main:
            raise CoordError("Remote main moved past integration commit; reconcile and verify the actual current tip.")
        scope_paths = task_scope(state, registry, tid)["paths"]
        git.verify_integration(
            row["base_commit"],
            cp["commit"],
            lock["main_base"],
            merged,
            scope_paths,
            allowed_evidence_paths=task_evidence_paths(tid, scope_paths),
        )
        row.update(status="DONE", merged_commit=merged, integration_evidence=note(args.note),
                   completed_at=utc(), completed_by=args.session, session=None)
        state["merge"] = None
    elif command in {"pause", "blocked"}:
        cp = row.get("checkpoint")
        if cp:
            git.checkpoint_verified(cp["branch"], cp["commit"])
        elif not args.no_changes:
            raise CoordError("No verified checkpoint. Push one first, or explicitly affirm --no-changes.")
        elif git.remote_head(row["branch"], allow_missing=True):
            raise CoordError("Task branch already exists remotely; checkpoint it before releasing ownership.")
        if owns_lock:
            main = git.remote_head(git.base_branch)
            assert main
            if cp and git.is_ancestor(cp["commit"], main):
                raise CoordError("Reviewed work already reached main; record integration evidence with done before releasing merge lock.")
            state["merge"] = None
        row.update(status="BLOCKED" if command == "blocked" else "PARTIAL", session=None,
                   last_owner=args.session, pause_note=note(args.note), review=None)
        if command == "blocked":
            row["blocker_reason"] = args.reason
        else:
            row.pop("blocker_reason", None)
        if args.quota is not None:
            row["quota"] = quota_observation(args.quota, row["platform"])
    elif command == "quota":
        row["quota"] = quota_observation(args.quota, row["platform"])
    else:
        raise CoordError(f"Unknown transition {command}")
    row["updated_at"] = utc()
    event(state, args, task=tid, status=row["status"])
    return {"task": tid, "status": row["status"], "record": row, "merge": state["merge"]}


def status(git: Git) -> dict:
    base, registry, head, state = git.snapshot()
    if not head:
        return {"initialized": False, "main_commit": base, "next": "run init"}
    tasks, blocked_ready = {}, []
    for tid, spec in registry.items():
        row = state["tasks"].get(tid, {})
        reasons = blockers(state, registry, tid)
        if row.get("status") == "BLOCKED" and not reasons:
            blocked_ready.append(tid)
            reasons = ["resolve recorded blocker and explicitly claim --resume-blocked"]
        tasks[tid] = {"title": spec["title"], "status": task_status(state, tid), "blocked_by": reasons, **row}
    return {"initialized": True, "main_commit": base, "coordination_commit": head,
            "eligible": [tid for tid, row in tasks.items() if not row["blocked_by"]],
            "blocked_ready": blocked_ready,
            "merge": state["merge"], "tasks": tasks, "policy": owner_policy(state),
            "governance_receipts": {m["id"]: m["ack"]["session"] for m in state["mailbox"]
                                    if m.get("ack") and is_governance(m)},
            "decision_receipts": {p: next((e["session"] for e in reversed(state["history"])
                                         if e["action"] == "decision-ack" and e.get("platform") == p
                                         and e.get("revision") == owner_policy(state)["revision"]), None)
                                  for p in PLATFORMS},
            "governance_pending": {provider: pending_governance(state, provider) for provider in PLATFORMS},
            "unacknowledged_messages": sum(not m.get("ack") for m in state["mailbox"])}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--remote", default="origin")
    p.add_argument("--coord-branch", default="autodev/coordination")
    p.add_argument("--base-branch", default="main")
    commands = p.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("status")
    commands.add_parser("decision-status", help="Read the shared owner decision log, hold and acknowledgments.")

    def session(command: str, *, task: bool = False, required: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(command)
        sub.add_argument("--session", required=True)
        if task:
            sub.add_argument("--task", required=required)
        return sub

    c = session("claim", task=True, required=False)
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c.add_argument("--policy-revision", type=int, help="Current acknowledged owner policy revision.")
    c.add_argument("--quota", default="UNKNOWN")
    c.add_argument("--branch")
    c.add_argument("--resume-blocked", action="store_true")
    c = session("recover", task=True)
    c.add_argument("--from-session", required=True)
    c.add_argument("--confirm-stopped", action="store_true", help="Use only after verifying the old session actually stopped, never based on timeout.")
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c.add_argument("--policy-revision", type=int, help="Current acknowledged owner policy revision.")
    c.add_argument("--quota", default="UNKNOWN")
    c.add_argument("--reopen-review", action="store_true", help="Clear a stale merge lock after a prior reviewed commit merged so the current branch tip can be freshly reviewed.")
    c.add_argument("--note", required=True, help="Sanitized evidence that old lead stopped and takeover is safe.")
    c = session("extend-scope", task=True)
    c.add_argument("--path", action="append", default=[], help="Additional canonical repo-relative file or directory; repeat as needed.")
    c.add_argument("--resource", action="append", default=[], help="Additional logical resource; repeat as needed.")
    c.add_argument("--note", required=True, help="Why widening remains within the current task intent.")
    c = session("checkpoint", task=True)
    c.add_argument("--branch", required=True)
    c.add_argument("--commit", required=True)
    c.add_argument("--note", required=True)
    c.add_argument("--quota")
    c = session("review", task=True)
    c.add_argument("--result", choices=["pass", "fail"], required=True)
    c.add_argument("--note", required=True, help="Actual test commands/results or review findings; no sensitive content.")
    c = session("merge-lock", task=True)
    c.add_argument("--note", required=True)
    c = session("done", task=True)
    c.add_argument("--commit", required=True, help="Actual remote-main integration commit SHA (not squash-only patch).")
    c.add_argument("--note", required=True, help="Integration evidence on actual main code.")
    for name in ("pause", "blocked"):
        c = session(name, task=True)
        c.add_argument("--note", required=True)
        c.add_argument("--quota")
        c.add_argument("--no-changes", action="store_true", help="Affirm nothing edited only if no checkpointed work exists.")
        if name == "blocked":
            c.add_argument("--reason", choices=BLOCKER_REASONS, default="BLOCKED")
    c = session("quota", task=True)
    c.add_argument("--quota", required=True)
    c = session("send")
    c.add_argument("--to", required=True, help="Recipient session ID or platform.")
    c.add_argument("--message", required=True)
    c.add_argument("--governance", action="store_true", help="Require this provider to handle the notice before new work.")
    c = session("inbox")
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c = session("ack")
    c.add_argument("--message-id", required=True)
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c = session("decision-record")
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c.add_argument("--source", required=True, help="Opaque reference to the verified owner instruction.")
    c.add_argument("--note", required=True, help="Sanitized owner decision summary, never private chat text.")
    hold = c.add_mutually_exclusive_group()
    hold.add_argument("--hold", action="store_true", help="Block new work on a shared owner policy conflict.")
    hold.add_argument("--resolves", type=int, help="Resolve the identified current hold with verified owner direction.")
    c = session("decision-ack")
    c.add_argument("--platform", choices=PLATFORMS, required=True)
    c.add_argument("--revision", type=int, required=True, help="Current owner policy revision read and understood.")
    return p


def main() -> int:
    args = parser().parse_args()
    try:
        git = Git(args.remote, args.coord_branch, args.base_branch)
        if args.command == "init":
            result = git.init()
        elif args.command == "status":
            result = status(git)
        elif args.command == "decision-status":
            _, _, head, state = git.snapshot()
            if not head:
                raise CoordError("Coordination ref not initialized; run init.")
            result = {"policy": owner_policy(state), "coordination_commit": head}
        elif args.command == "inbox":
            ident(args.session, "session")
            inbox_session = INBOX_SESSION.match(args.session)
            if inbox_session and inbox_session[1] != args.platform:
                raise CoordError("Inbox-only sessions must read their own provider mailbox.")
            _, _, head, state = git.snapshot()
            if not head:
                raise CoordError("Coordination ref not initialized; run init.")
            result = {"messages": [m for m in state["mailbox"] if not m.get("ack") and m["to"] in {args.session, args.platform}]}
        else:
            result = git.transact(args)
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
        return 0
    except RemoteUnavailable:
        print("autodev coordination unavailable: remote Git read failed.", file=sys.stderr)
        return 3
    except (CoordError, KeyError, TypeError, ValueError) as exc:
        # Fail closed on malformed state/registry. Avoid traceback of private config.
        print(f"autodev coordination refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

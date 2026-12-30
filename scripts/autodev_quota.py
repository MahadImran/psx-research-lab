"""Read-only, fail-closed subscription quota probes for opt-in local automation.

Official transports:
  https://antigravity.google/docs/cli/commands/usage/
  https://antigravity.google/docs/settings/
  https://learn.chatgpt.com/docs/app-server
No OAuth tokens, emails, raw provider payloads or exception strings are returned.
This module is not a billing control. The supervisor requires explicit owner
confirmation of no purchased credits, auto-reload OFF, and AGY overages OFF.
A missing optional Codex wallet field is not evidence that the balance is zero.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import time
from typing import Any


CODEX_APP = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
# Prevent API auth/base-URL overrides in the child environment without changing
# the user's login or shell configuration. No auth material is inspected.
OVERRIDES = frozenset({
    "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN",
    "OPENAI_ACCESS_TOKEN", "CHATGPT_ACCESS_TOKEN", "CODEX_AUTH_TOKEN",
    "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_API_BASE",
    "OPENAI_BASE_URL", "OPENAI_ORGANIZATION", "OPENAI_PROJECT",
    "OPENAI_ORG_ID", "OPENAI_PROJECT_ID",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "AGY_API_KEY", "GOOGLE_GEMINI_BASE_URL",
    "GEMINI_BASE_URL", "GOOGLE_OAUTH_ACCESS_TOKEN",
    "AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION", "ANTHROPIC_API_KEY",
    "ANTHROPIC_BASE_URL", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT",
})
MAX_OUTPUT = 2 * 1024 * 1024
UTC = timezone.utc


class ProbeError(Exception):
    """Expected failure, with a fixed safe reason (no provider output)."""

    def __init__(self, reason: str, state: str = "UNKNOWN") -> None:
        super().__init__(reason)
        self.reason = reason
        self.state = state


def safe_env() -> dict[str, str]:
    """Preserve standard local credential-store access; strip API overrides."""
    return {k: v for k, v in os.environ.items() if k not in OVERRIDES}


def resolve_cli(provider: str, executable: str | None = None) -> str | None:
    """Discover installed executables; explicit overrides do not fall back."""
    if provider not in ("codex", "antigravity"):
        return None
    if executable is not None:
        return shutil.which(os.path.expanduser(executable))
    if provider == "codex":
        candidates = ("codex", CODEX_APP, "~/.local/bin/codex", "/opt/homebrew/bin/codex")
    else:
        candidates = ("agy", "~/.local/bin/agy", "~/.gemini/bin/agy", "/opt/homebrew/bin/agy")
    for name in candidates:
        found = shutil.which(os.path.expanduser(name))
        if found:
            return found
    return None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _fmt(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _result(state: str, reason: str, windows: list[dict] | None = None,
            billing_observation: str = "unverified") -> dict:
    windows = windows or []
    limiting = min(windows, key=lambda w: (w["remaining"], w["reset_at"] or "~")) if windows else None
    return {
        "state": state, "reason": reason,
        "remaining": limiting["remaining"] if limiting is not None and state == "OK" else None,
        "reset_at": limiting["reset_at"] if limiting is not None and state == "OK" else None,
        "windows": windows, "observed_at": _fmt(_utc_now()),
        "billing_observation": billing_observation,
    }


def _num(value: Any, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProbeError("invalid quota number")
    if not math.isfinite(value) or not 0 <= value <= maximum:
        raise ProbeError("quota number outside expected bounds")
    return float(value)


def _reset(value: Any, remaining: float, *, epoch: bool = False) -> str | None:
    # New, completely unused buckets can lack a timer or use epoch zero.
    if value is None and remaining == 100:
        return None
    try:
        if epoch:
            if type(value) is not int:
                raise ValueError
            dt = datetime.fromtimestamp(value, UTC)
        else:
            if not isinstance(value, str) or len(value) > 64:
                raise ValueError
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError
            dt = dt.astimezone(UTC)
    except (TypeError, ValueError, OSError, OverflowError):
        raise ProbeError("invalid quota reset timestamp") from None
    if dt.timestamp() == 0 and remaining == 100:
        return None
    # CLI snapshots near a reset may contain a just-expired observation.
    # Re-probe rather than treating the expiry as automatic replenishment.
    if dt <= _utc_now():
        raise ProbeError("quota reset elapsed; a fresh observation is required")
    return _fmt(dt)


def _agy_settings_safe(path: Path | None = None) -> None:
    path = path or (Path.home() / ".gemini/antigravity-cli/settings.json")
    try:
        if path.stat().st_size > MAX_OUTPUT:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError, UnicodeError):
        raise ProbeError("Antigravity credits setting not verified; set Use AI Credits OFF") from None
    if data.get("useG1Credits", False) is not False:
        raise ProbeError("Antigravity useG1Credits is enabled or malformed; set Use AI Credits OFF")
    # Reject custom model endpoints or alternate API providers when explicitly set.
    if data.get("modelProvider") not in (None, "", "antigravity"):
        raise ProbeError("Antigravity configured alternate model provider", "AUTH_REQUIRED")


def parse_agy(payload: Any) -> dict:
    """Parse observed official --json envelope; unknown schemas never authorize.

    Field names are from observed agy CLI v1.5.30/31 usage JSON, rather than
    an undocumented network endpoint. Both 5h and weekly windows must exist.
    Conservative minimum over reported model groups prevents a default model
    change from accidentally selecting a depleted group.
    """
    windows: list[dict] = []
    try:
        if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
            raise ProbeError("Antigravity quota response not successful")
        cmd = payload["command"]
        if cmd.get("name") != "usage" or payload.get("num_turns", 0) != 0:
            raise ProbeError("Antigravity response was not a usage-only observation")
        groups = cmd["data"]["groups"]
        if not isinstance(groups, list) or not groups or len(groups) > 32:
            raise ProbeError("Antigravity quota groups missing")
        seen_groups: set[str] = set()
        gemini_present = False
        for group_index, group in enumerate(groups):
            if not isinstance(group, dict):
                raise ProbeError("malformed Antigravity model group")
            name = group.get("name")
            if not isinstance(name, str) or not name or name in seen_groups:
                raise ProbeError("ambiguous Antigravity model group")
            seen_groups.add(name)
            if name == "Gemini Models":
                gemini_present = True
            # Never echo an arbitrary model-group label in sanitized reports.
            label = {"Gemini Models": "Gemini Models", "Claude and GPT models": "Claude and GPT models"}.get(name, f"model-group-{group_index + 1}")
            buckets = group["buckets"]
            if not isinstance(buckets, list) or len(buckets) != 2:
                raise ProbeError("Antigravity expected both 5h and weekly quota windows")
            # Non-Gemini model groups that are entirely disabled do not
            # govern a work session. A disabled Gemini bucket still fails
            # closed. Partly disabled, active groups are not ignored.
            if name != "Gemini Models" and all(
                isinstance(entry, dict) and entry.get("disabled") is True for entry in buckets
            ):
                continue
            observed: set[str] = set()
            for entry in buckets:
                window = entry["window"]
                if window not in ("5h", "weekly") or window in observed:
                    raise ProbeError("Antigravity returned unknown or duplicate quota window")
                observed.add(window)
                remaining = _num(entry["remaining_fraction"], 1) * 100
                # Disabled buckets cannot be considered available, even when
                # their displayed balance is nominally full.
                disabled = entry.get("disabled", False)
                if not isinstance(disabled, bool):
                    raise ProbeError("Antigravity returned invalid quota enablement")
                if disabled:
                    remaining = 0.0
                windows.append({
                    "name": f"{label} {window}",
                    "remaining": remaining,
                    "reset_at": None if disabled and entry.get("reset_time") is None else _reset(entry.get("reset_time"), remaining),
                    "duration_minutes": 300 if window == "5h" else 10080,
                })
        if not gemini_present:
            raise ProbeError("Antigravity Gemini model quota not present")
    except ProbeError as exc:
        return _result(exc.state, exc.reason, windows)
    except (KeyError, TypeError, AttributeError):
        return _result("UNKNOWN", "unrecognized Antigravity quota schema", windows)
    return _result("OK", "fresh included-allowance quota observation", windows,
                   "AGY manual overages-off preflight required")


def _credit_observation(snapshot: dict) -> str:
    credits = snapshot.get("credits")
    if credits is None:
        # The official response field is optional. This is not a verification
        # of zero credits. The supervisor requires owner billing preflight.
        return "credits-unobservable; owner billing preflight required"
    if not isinstance(credits, dict):
        raise ProbeError("Codex purchased-credit metadata malformed")
    has_credits, unlimited = credits.get("hasCredits"), credits.get("unlimited")
    if has_credits is True or unlimited is True:
        return "credits-available"
    if has_credits is not False or unlimited is not False:
        raise ProbeError("Codex credit availability flags malformed")
    balance = credits.get("balance")
    if balance is not None:
        try:
            if not isinstance(balance, str):
                raise ValueError
            amount = float(balance)
            if not math.isfinite(amount) or amount < 0.0:
                raise ValueError
        except ValueError:
            raise ProbeError("Codex purchased-credit balance is not confirmed zero") from None
        if amount > 0.0:
            return "credits-available"
    return "credits-confirmed-zero"


def parse_codex(account: Any, limits: Any) -> dict:
    windows: list[dict] = []
    billing = "unverified"
    try:
        if not isinstance(account, dict):
            raise ProbeError("Codex account state unavailable")
        identity = account.get("account")
        if not isinstance(identity, dict) or identity.get("type") != "chatgpt":
            raise ProbeError("Codex requires ChatGPT subscription OAuth login, not an API key", "AUTH_REQUIRED")
        if identity.get("planType") not in ("plus", "pro", "prolite", "promax"):
            raise ProbeError("Codex paid consumer subscription not verified", "AUTH_REQUIRED")
        if account.get("requiresOpenaiAuth") is not True:
            raise ProbeError("Codex default OpenAI authentication not verified", "AUTH_REQUIRED")
        if not isinstance(limits, dict):
            raise ProbeError("Codex quota response invalid")
        base = limits.get("rateLimits")
        if not isinstance(base, dict):
            raise ProbeError("Codex primary quota snapshot missing")
        mapped = limits.get("rateLimitsByLimitId")
        if mapped is not None:
            if not isinstance(mapped, dict) or not mapped or len(mapped) > 32:
                raise ProbeError("Codex quota bucket map invalid")
            canonical = mapped.get("codex")
            if not isinstance(canonical, dict):
                raise ProbeError("Codex account quota bucket not found")
            # Reject inconsistent duplicate canonical snapshots rather than
            # using the view that happens to be more favorable.
            if base.get("limitId") in (None, "codex"):
                for key in ("primary", "secondary", "rateLimitReachedType"):
                    if base.get(key) != canonical.get(key):
                        raise ProbeError("Codex quota views disagree")
            snapshots = list(mapped.values())
        else:
            if base.get("limitId") not in (None, "codex"):
                raise ProbeError("Codex account quota bucket not found")
            canonical = base
            snapshots = [base]
        if not isinstance(canonical.get("primary"), dict) or not isinstance(canonical.get("secondary"), dict):
            raise ProbeError("Codex primary or weekly allowance missing")
        if canonical["primary"].get("windowDurationMins") != 300 or canonical["secondary"].get("windowDurationMins") != 10080:
            raise ProbeError("Codex expected 5h and weekly quota windows")
        # Even the backward-compatible view must not advertise paid credits.
        # Check both independently before accepting any absent/zero status.
        if any(not isinstance(snapshot, dict) for snapshot in snapshots):
            raise ProbeError("Codex quota bucket invalid")
        credit_observations = {_credit_observation(snapshot) for snapshot in [base, *snapshots]}
        billing = next(observation for observation in (
            "credits-available", "credits-confirmed-zero",
            "credits-unobservable; owner billing preflight required",
        ) if observation in credit_observations)
        reached_types = []
        for i, snapshot in enumerate(snapshots):
            if snapshot.get("rateLimitReachedType") is not None:
                reached_types.append(snapshot["rateLimitReachedType"])
            for key in ("primary", "secondary"):
                row = snapshot.get(key)
                if row is None and snapshot is not canonical:
                    continue
                if not isinstance(row, dict):
                    raise ProbeError("Codex quota window invalid")
                used = _num(row["usedPercent"], 100)
                duration = row["windowDurationMins"]
                if type(duration) is not int or not 1 <= duration <= 525600:
                    raise ProbeError("Codex quota window duration invalid")
                rem = 100 - used
                label = "codex" if snapshot is canonical else f"meter-{i+1}"
                windows.append({
                    "name": f"{label} {key}",
                    "remaining": rem,
                    "reset_at": _reset(row.get("resetsAt"), rem, epoch=True),
                    "duration_minutes": duration,
                })
        exhausted = any(w["remaining"] == 0 for w in windows)
        ordinary_allowed = limits.get("ordinaryUsageAllowed")
        if ordinary_allowed is not None and type(ordinary_allowed) is not bool:
            raise ProbeError("Codex ordinary quota status malformed")
        if any(x != "rate_limit_reached" for x in reached_types):
            raise ProbeError("Codex reports a non-baseline or unrecognized account limit")
        if (reached_types or limits.get("ordinaryUsageAllowed") is False) and not exhausted:
            raise ProbeError("Codex reports a reached account limit inconsistent with baseline windows")
    except (ProbeError, KeyError, AttributeError, TypeError) as exc:
        if billing != "credits-available":
            if isinstance(exc, ProbeError):
                return _result(exc.state, exc.reason, windows, billing)
            return _result("UNKNOWN", "unrecognized Codex usage schema", windows, billing)
    if billing == "credits-available":
        return _result("BILLING_BLOCKED", "Codex reports spendable credits; unattended launch disabled",
                       windows, billing)
    return _result("OK", "baseline quota exhausted" if exhausted else "fresh subscription windows",
                   windows, billing)


class _RPC:
    """Bounded JSONL protocol over a private stdio child, no listener."""

    def __init__(self, executable: str, timeout: float):
        self.proc = subprocess.Popen(
            [executable, "app-server"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=safe_env(),
        )
        self.sel = selectors.DefaultSelector()
        assert self.proc.stdout is not None
        self.sel.register(self.proc.stdout, selectors.EVENT_READ)
        self.buf = b""
        self.deadline = time.monotonic() + timeout
        self.read_bytes = 0

    def send(self, message: dict) -> None:
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.write(json.dumps(message, allow_nan=False).encode() + b"\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise ProbeError("Codex App Server write failed") from None

    def request(self, method: str, ident: int, params: dict | None = None) -> dict:
        request = {"method": method, "id": ident}
        if params is not None:
            request["params"] = params
        self.send(request)
        while True:
            if b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                if not line.strip():
                    continue
                try:
                    msg = json.loads(line)
                except (UnicodeError, ValueError):
                    raise ProbeError("Codex App Server emitted malformed JSON") from None
                if not isinstance(msg, dict):
                    raise ProbeError("Codex App Server emitted invalid response")
                if msg.get("id") == ident and type(msg.get("id")) is int:
                    if "error" in msg or not isinstance(msg.get("result"), dict):
                        raise ProbeError(f"Codex App Server {method} failed")
                    return msg["result"]
                # Notifications have no id. Unexpected server-issued requests
                # must fail closed, never accept a login or send credentials.
                if "id" in msg and "method" in msg:
                    raise ProbeError("Codex App Server needs an unexpected interactive action")
                continue
            left = self.deadline - time.monotonic()
            if left <= 0 or not self.sel.select(left):
                raise ProbeError("Codex App Server quota query timed out")
            assert self.proc.stdout is not None
            part = os.read(self.proc.stdout.fileno(), 65536)
            if not part:
                raise ProbeError("Codex App Server closed before replying")
            self.read_bytes += len(part)
            if self.read_bytes > MAX_OUTPUT:
                raise ProbeError("Codex App Server quota output exceeded size limit")
            self.buf += part

    def close(self) -> None:
        self.sel.close()
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=0.5)
        if self.proc.stdout:
            self.proc.stdout.close()


def _query_agy(executable: str, timeout: float) -> dict:
    _agy_settings_safe()
    started = time.monotonic()
    login = subprocess.run(
        [executable, "login", "--status"], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=safe_env(),
        timeout=timeout, check=False,
    )
    if login.returncode == 1:
        raise ProbeError("Antigravity Google subscription login required", "AUTH_REQUIRED")
    if login.returncode != 0:
        raise ProbeError("Antigravity auth status command failed")
    left = timeout - (time.monotonic() - started)
    if left <= 0:
        raise ProbeError("Antigravity quota probe timed out")
    data = subprocess.run(
        [executable, "usage", "--json"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=safe_env(),
        timeout=left, check=False,
    )
    if data.returncode != 0 or len(data.stdout) > MAX_OUTPUT:
        raise ProbeError("Antigravity read-only usage command failed")
    try:
        return parse_agy(json.loads(data.stdout))
    except (ValueError, UnicodeError):
        raise ProbeError("Antigravity usage command emitted malformed JSON") from None


def _query_codex(executable: str, timeout: float) -> dict:
    rpc = _RPC(executable, timeout)
    try:
        rpc.request("initialize", 0, {"clientInfo": {
            "name": "psx-autodev-quota", "title": "PSX AutoDev quota", "version": "1.0.0"
        }})
        rpc.send({"method": "initialized", "params": {}})
        auth = rpc.request("account/read", 1, {"refreshToken": False})
        # Never request rate-limit information for a non-ChatGPT auth mode.
        identity = auth.get("account")
        if not isinstance(identity, dict) or identity.get("type") != "chatgpt":
            return _result("AUTH_REQUIRED", "Codex ChatGPT subscription OAuth login required")
        return parse_codex(auth, rpc.request("account/rateLimits/read", 2))
    finally:
        rpc.close()


def probe(provider: str, executable: str | None = None, timeout: float = 15.0) -> dict:
    """Return sanitized quota status.
    State OK is not billing authorization: scheduler-supplied explicit
    preflight confirming disabled overages/auto-reload and no extra credits
    remains mandatory before dispatch.
    """
    exe = resolve_cli(provider, executable)
    if exe is None:
        return _result("UNKNOWN", "supported provider CLI not found")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        return _result("UNKNOWN", "invalid quota probe timeout")
    try:
        if provider == "codex":
            return _query_codex(exe, timeout)
        return _query_agy(exe, timeout)
    except ProbeError as exc:
        return _result(exc.state, exc.reason)
    except subprocess.TimeoutExpired:
        return _result("UNKNOWN", "provider quota query timed out")
    except (OSError, ValueError, OverflowError):
        return _result("UNKNOWN", "provider quota query failed")

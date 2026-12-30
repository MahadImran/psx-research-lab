"""Read-only, fail-closed subscription quota probes for opt-in local automation.

Official transports:
  https://antigravity.google/docs/cli/commands/usage/
  https://antigravity.google/docs/settings/
  https://learn.chatgpt.com/docs/app-server
No OAuth tokens, emails, raw provider payloads or exception strings are returned.
Codex credit use requires the owner's local, account-bound authorization and
confirmation that automatic reload is off. Antigravity stays included-only.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from hmac import compare_digest
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import subprocess
import time
from typing import Any


CODEX_APP = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
CODEX_SUBSCRIPTION_CONFIG = ("-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"')
CODEX_PREFERRED_MODEL = "gpt-6.2-sol"
CODEX_EFFORTS = frozenset({"low", "medium", "high"})
MODEL_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
AGY_SUBSCRIPTION_CONFIG = (
    "--no-server", "--settings", '{"useG1Credits":false,"allowNonWorkspaceAccess":false}',
)
INCLUDED_DISPATCH_RESERVE = 25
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
        candidates = (CODEX_APP, "codex", "~/.local/bin/codex", "/opt/homebrew/bin/codex")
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
            billing_observation: str = "unverified", *, credit_fallback: bool = False) -> dict:
    windows = windows or []
    limiting = min(windows, key=lambda w: (w["remaining"], w["reset_at"] or "~")) if windows else None
    return {
        "state": state, "reason": reason,
        "remaining": limiting["remaining"] if limiting is not None and state == "OK" else None,
        "reset_at": limiting["reset_at"] if limiting is not None and state == "OK" else None,
        "windows": windows, "observed_at": _fmt(_utc_now()),
        "billing_observation": billing_observation,
        "credit_fallback": credit_fallback,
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
        raise ProbeError("Antigravity credits setting not verified; set Use AI Credits OFF", "BILLING_BLOCKED") from None
    if data.get("useG1Credits", False) is not False:
        raise ProbeError("Antigravity useG1Credits is enabled or malformed; set Use AI Credits OFF", "BILLING_BLOCKED")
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
    return _result("OK", "fresh included-allowance quota observation", windows)


def _check_reload(*sources: dict) -> None:
    # The current official response omits reload settings. The owner attestation
    # covers that case. Observable contradictory or malformed settings fail closed.
    if any(key in row and row[key] is not False for row in sources
           for key in ("autoReload", "autoReloadEnabled")):
        raise ProbeError("Codex automatic reload is enabled or its setting is invalid", "BILLING_BLOCKED")


def _credit_observation(snapshot: dict) -> str:
    credits = snapshot.get("credits")
    if credits is None:
        return "credits-unobservable"
    if not isinstance(credits, dict):
        raise ProbeError("Codex credit metadata malformed", "BILLING_BLOCKED")
    _check_reload(credits)
    has_credits, unlimited = credits.get("hasCredits"), credits.get("unlimited")
    if unlimited is True:
        raise ProbeError("Codex reports unlimited credits rather than a bounded balance", "BILLING_BLOCKED")
    if type(has_credits) is not bool or unlimited is not False:
        raise ProbeError("Codex credit availability flags malformed", "BILLING_BLOCKED")
    balance = credits.get("balance")
    if balance is None:
        return "credits-unobservable" if has_credits else "credits-unavailable"
    try:
        if not isinstance(balance, str) or len(balance) > 64:
            raise ValueError
        amount = Decimal(balance)
        if not amount.is_finite() or amount < 0 or (amount > 0) != has_credits:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ProbeError("Codex credit availability and finite balance could not be reconciled",
                         "BILLING_BLOCKED") from None
    return "credits-available" if has_credits else "credits-unavailable"


def _codex_identity(account: Any) -> dict:
    if not isinstance(account, dict):
        raise ProbeError("Codex account state unavailable")
    identity = account.get("account")
    if not isinstance(identity, dict) or identity.get("type") != "chatgpt":
        raise ProbeError("Codex requires ChatGPT subscription OAuth login, not an API key", "AUTH_REQUIRED")
    if identity.get("planType") not in ("plus", "pro", "prolite", "promax"):
        raise ProbeError("Codex paid consumer subscription not verified", "AUTH_REQUIRED")
    if account.get("requiresOpenaiAuth") is not True:
        raise ProbeError("Codex default OpenAI authentication not verified", "AUTH_REQUIRED")
    return identity


def _fingerprint(identity: dict) -> str:
    email = identity.get("email")
    if not isinstance(email, str) or not 1 <= len(email) <= 320 or "@" not in email:
        raise ProbeError("Codex login identity could not be bound to the owner's billing authorization",
                         "BILLING_BLOCKED")
    return sha256(b"psx-autodev-codex-account-v1\0" + email.strip().casefold().encode()).hexdigest()


def parse_codex(account: Any, limits: Any, *, codex_credit_account: str | None = None) -> dict:
    windows: list[dict] = []
    billing = "unverified"
    try:
        identity = _codex_identity(account)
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
        if any(not isinstance(snapshot, dict) for snapshot in snapshots):
            raise ProbeError("Codex quota bucket invalid")
        reached_types = []
        canonical_remaining = 100.0
        other_remaining = 100.0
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
                if snapshot is canonical:
                    canonical_remaining = min(canonical_remaining, rem)
                else:
                    other_remaining = min(other_remaining, rem)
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
        credit_views = [base, *snapshots]
        _check_reload(account, identity, limits, *credit_views)
        for snapshot in credit_views:
            individual = snapshot.get("individualLimit")
            if individual is not None and (
                not isinstance(individual, dict) or type(individual.get("remainingPercent")) is not int
                or not 0 < individual["remainingPercent"] <= 100
            ):
                raise ProbeError("Codex individual spending limit is exhausted or unverified", "BILLING_BLOCKED")
        confirmed_credits = {_credit_observation(snapshot) for snapshot in credit_views} - {"credits-unobservable"}
        if len(confirmed_credits) > 1:
            raise ProbeError("Codex credit observations disagree", "BILLING_BLOCKED")
        billing = next(iter(confirmed_credits), "credits-unobservable")
        if codex_credit_account is None:
            raise ProbeError("Codex needs owner-confirmed automatic reload off for this account", "BILLING_BLOCKED")
        if not isinstance(codex_credit_account, str) or not codex_credit_account.isascii() \
                or not compare_digest(codex_credit_account, _fingerprint(identity)):
            raise ProbeError("Codex account differs from the owner's local billing authorization", "BILLING_BLOCKED")
        # The provider uses included quota first. A worker may start near the
        # reserve if verified existing credits can cover subsequent exhaustion.
        # Other meters and individual spending limits are never bypassed.
        fallback = (
            canonical_remaining <= other_remaining
            and other_remaining > INCLUDED_DISPATCH_RESERVE
            and _credit_observation(canonical) == "credits-available"
        )
    except (ProbeError, KeyError, AttributeError, TypeError) as exc:
        if isinstance(exc, ProbeError):
            return _result(exc.state, exc.reason, windows, billing)
        return _result("UNKNOWN", "unrecognized Codex usage schema", windows, billing)
    reason = "baseline quota exhausted" if exhausted else "fresh subscription windows"
    return _result("OK", reason, windows, f"{billing}. Owner confirmed automatic reload off",
                   credit_fallback=fallback)


class _RPC:
    """Bounded JSONL protocol over a private stdio child, no listener."""

    def __init__(self, executable: str, timeout: float):
        self.proc = subprocess.Popen(
            [executable, "app-server", *CODEX_SUBSCRIPTION_CONFIG], stdin=subprocess.PIPE,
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
        [executable, *AGY_SUBSCRIPTION_CONFIG, "usage", "--json"], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=safe_env(),
        timeout=left, check=False,
    )
    if data.returncode == 2:
        raise ProbeError("Antigravity could not verify usage with AI credits disabled", "BILLING_BLOCKED")
    if data.returncode != 0 or len(data.stdout) > MAX_OUTPUT:
        raise ProbeError("Antigravity read-only usage command failed")
    try:
        result = parse_agy(json.loads(data.stdout))
    except (ValueError, UnicodeError):
        raise ProbeError("Antigravity usage command emitted malformed JSON") from None
    if result["state"] == "OK":
        result["billing_observation"] = "Antigravity no-credits override used for the included-quota query"
    return result


def _read_codex_session(rpc: _RPC) -> tuple[dict, dict]:
    rpc.request("initialize", 0, {"clientInfo": {
        "name": "psx-autodev-quota", "title": "PSX AutoDev quota", "version": "1.0.0"
    }})
    rpc.send({"method": "initialized", "params": {}})
    config = rpc.request("config/read", 1, {"includeLayers": False}).get("config")
    if not isinstance(config, dict) or config.get("model_provider") != "openai" \
            or config.get("forced_login_method") != "chatgpt":
        raise ProbeError("Codex first-party ChatGPT billing configuration could not be verified", "BILLING_BLOCKED")
    # The bundled CLI explicitly reports the first-party backend as a default.
    # The standalone CLI leaves it absent. Neither can select an OpenAI API URL.
    if config.get("openai_base_url") is not None or config.get("chatgpt_base_url") not in (
        None, "https://chatgpt.com/backend-api", "https://chatgpt.com/backend-api/",
    ):
        raise ProbeError("Codex has a configured endpoint override", "BILLING_BLOCKED")
    account = rpc.request("account/read", 2, {"refreshToken": False})
    _codex_identity(account)
    return config, account


def _query_codex(executable: str, timeout: float, codex_credit_account: str | None) -> dict:
    with closing(_RPC(executable, timeout)) as rpc:
        _, auth = _read_codex_session(rpc)
        return parse_codex(auth, rpc.request("account/rateLimits/read", 3),
                           codex_credit_account=codex_credit_account)


def _valid_timeout(timeout: Any) -> bool:
    return type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0


def codex_account_fingerprint(executable: str | None = None, timeout: float = 15.0) -> str:
    """Read the currently authenticated first-party Codex account for local binding."""
    exe = resolve_cli("codex", executable)
    if exe is None or not _valid_timeout(timeout):
        raise ProbeError("Codex account could not be verified with the selected CLI")
    try:
        with closing(_RPC(exe, timeout)) as rpc:
            _, account = _read_codex_session(rpc)
            identity = account["account"]
            _check_reload(account, identity)
            return _fingerprint(identity)
    except (OSError, ValueError, OverflowError):
        raise ProbeError("Codex account query failed") from None


def _catalog_model(catalog: dict, fallback: str | None, effort: str) -> str:
    models = catalog.get("data")
    if not isinstance(models, list) or not models or catalog.get("nextCursor") is not None:
        raise ProbeError("Codex did not return a complete supported model catalog")
    advertised: dict[str, dict] = {}
    for row in models:
        if not isinstance(row, dict) or type(row.get("hidden")) is not bool:
            raise ProbeError("Codex model catalog metadata is malformed")
        if row["hidden"]:
            continue
        slug = row.get("model")
        if not isinstance(slug, str) or not MODEL_SLUG.fullmatch(slug) or slug in advertised:
            raise ProbeError("Codex model catalog contains an invalid or ambiguous model identifier")
        advertised[slug] = row
    for candidate in (CODEX_PREFERRED_MODEL, fallback):
        if candidate is None or candidate not in advertised:
            continue
        efforts = advertised[candidate].get("supportedReasoningEfforts")
        if not isinstance(efforts, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("reasoningEffort"), str) for item in efforts
        ):
            raise ProbeError("Codex did not verify reasoning effort for the requested subscription model")
        if any(item["reasoningEffort"] == effort for item in efforts):
            return candidate
    raise ProbeError("Neither GPT-6.2 Sol nor an explicit subscription fallback supports the requested reasoning effort")


def codex_account_model(executable: str | None = None, timeout: float = 15.0, *,
                        fallback: str | None = None, effort: str = "medium") -> str:
    """Choose GPT-6.2 Sol or an explicit fallback verified with the subscription CLI."""
    if not isinstance(effort, str) or effort not in CODEX_EFFORTS:
        raise ProbeError("Codex reasoning effort must be low, medium, or high")
    if fallback is not None and (not isinstance(fallback, str) or not MODEL_SLUG.fullmatch(fallback)):
        raise ProbeError("Codex subscription fallback must be a single valid model identifier")
    exe = resolve_cli("codex", executable)
    if exe is None or not _valid_timeout(timeout):
        raise ProbeError("Codex model could not be verified with the selected CLI")
    try:
        with closing(_RPC(exe, timeout)) as rpc:
            _read_codex_session(rpc)
            catalog = rpc.request("model/list", 3, {"includeHidden": False, "limit": 128})
            return _catalog_model(catalog, fallback, effort)
    except (OSError, ValueError, OverflowError):
        raise ProbeError("Codex model catalog query failed") from None


def probe(provider: str, executable: str | None = None, timeout: float = 15.0, *,
          codex_credit_account: str | None = None) -> dict:
    """Return sanitized quota status and whether the existing-credit fallback is safe."""
    exe = resolve_cli(provider, executable)
    if exe is None:
        return _result("UNKNOWN", "supported provider CLI not found")
    if not _valid_timeout(timeout):
        return _result("UNKNOWN", "invalid quota probe timeout")
    try:
        if provider == "codex":
            return _query_codex(exe, timeout, codex_credit_account)
        return _query_agy(exe, timeout)
    except ProbeError as exc:
        return _result(exc.state, exc.reason)
    except subprocess.TimeoutExpired:
        return _result("UNKNOWN", "provider quota query timed out")
    except (OSError, ValueError, OverflowError):
        return _result("UNKNOWN", "provider quota query failed")

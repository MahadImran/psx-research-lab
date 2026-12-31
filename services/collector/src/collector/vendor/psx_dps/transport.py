"""HTTP transport: node selection, connection reuse, throttling, retries.

The node problem is the reason this module is not thirty lines of requests.
See docs/DISCOVERY.md for the full story; the short version is that
dps.psx.com.pk is served by several nodes, some of which answer 404 for every
JSON/XHR data route while serving ordinary HTML pages with 200 -- and the
zone publishes a single rotating A record, so DNS will happily hand you only
a broken one. We keep a candidate pool, probe it for a node that actually
serves data, pin the winner, and re-probe when a pinned node starts 404ing.

Connections are kept alive (PSX supports it; verified) so a burst of calls
costs one TLS handshake instead of N.
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import gzip
import http.client
import json
import math
import os
import socket
import ssl
import tempfile
import threading
import time
from typing import NamedTuple, Optional
import zlib

from .cache import Cache
from .errors import (
    CoolingDown,
    NoHealthyNode,
    TransportError,
    UpstreamError,
)
from .ratelimit import Breaker, Throttle, backoff_delays

try:
    from ...cooldown import parse_retry_after_seconds as _parse_retry_after_seconds
except ImportError:  # pragma: no cover - standalone vendor usage
    _parse_retry_after_seconds = None

HOST = "dps.psx.com.pk"
USER_AGENT = os.environ.get(
    "PSX_DPS_USER_AGENT",
    "psx-dps/0.1 (+https://github.com/umairsandhu/psx-dps)",
)
# Primary health probe route: /indices returns 200 reliably across active PSX nodes
PROBE_PATH = os.environ.get("PSX_PROBE_PATH", "/indices")
# Addresses observed serving data, tried when the rotating A record hides one.
SEED_NODES = ["52.128.23.16", "52.128.23.6"]
NODE_TTL = 6 * 3600


class ResponseBody(NamedTuple):
    raw_bytes: bytes
    content_type: Optional[str]


class Transport:
    def __init__(
        self,
        cache=None,
        throttle=None,
        timeout=30.0,
        retries=3,
        state_dir=None,
        user_agent=None,
        breaker=None,
        cooldown_manager=None,
    ):
        self.cache = cache if cache is not None else Cache()
        self.throttle = throttle if throttle is not None else Throttle()
        self.breaker = breaker if breaker is not None else Breaker(
            directory=self.cache.dir if cache is not None else None
        )
        self.timeout = timeout
        self.retries = max(1, int(retries))
        self.user_agent = user_agent or USER_AGENT
        self.token_provider = None
        self.budget_recorder = None
        self.cooldown_manager = cooldown_manager
        self.single_response_limit: Optional[int] = None
        self.state_dir = os.path.expanduser(state_dir or self.cache.dir)
        self.node_path = os.path.join(self.state_dir, "node.json")
        self._node = None
        self._conn = None
        self._lock = threading.RLock()
        self._response_state = threading.local()
        self.requests_made = 0
        self.bytes_downloaded = 0

    @property
    def last_response_body(self) -> Optional[ResponseBody]:
        """Exact bytes from this thread's latest successful uncached request, if available."""
        return getattr(self._response_state, "body", None)

    def clear_response_body(self):
        self._response_state.body = None

    # -- node bookkeeping ------------------------------------------------

    def _state(self):
        try:
            with open(self.node_path) as fh:
                state = json.load(fh)
            return state if isinstance(state, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_node_state(self, data):
        abs_path = os.path.abspath(self.node_path)
        target_dir = os.path.dirname(abs_path)
        os.makedirs(target_dir, exist_ok=True)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target_dir,
                prefix=".node_state_",
                suffix=".tmp",
                delete=False,
            ) as tf:
                tmp_path = tf.name
                json.dump(data, tf)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, abs_path)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    def record_observation(self, ip, serves_data):
        """Keep a dated record of what each address was doing.

        This is what makes "when did the IP change?" answerable after the
        fact. Without it, a renumbering is invisible until everything breaks
        and nobody can say what the old address was or when it stopped
        working. Bounded by the number of addresses ever seen, so it cannot
        grow without limit.
        """
        now = time.time()
        state = self._state()
        history = state.get("history", {})
        entry = history.get(ip) or {"first_seen": now, "last_ok": None}
        entry["last_seen"] = now
        entry["serves_data"] = bool(serves_data)
        if serves_data:
            entry["last_ok"] = now
        history[ip] = entry
        state["history"] = history
        try:
            self._write_node_state(state)
        except OSError:
            pass

    def history(self):
        return self._state().get("history", {})

    def _save_state(self, ip, candidates=()):
        state = self._state()
        known = state.get("known", [])
        for cand in list(candidates) + [ip]:
            if cand and cand not in known:
                known.append(cand)
        try:
            self._write_node_state({"ip": ip, "at": time.time(), "known": known})
        except OSError:
            pass

    @staticmethod
    def dns():
        try:
            infos = socket.getaddrinfo(HOST, 443, socket.AF_INET, socket.SOCK_STREAM)
        except socket.gaierror:
            return []
        out = []
        for info in infos:
            ip = info[4][0]
            if ip not in out:
                out.append(ip)
        return out

    def candidates(self):
        """Nodes to try, best guess first: env pin, DNS, remembered, seeds."""
        env = os.environ.get("PSX_NODE")
        out = []
        for ip in (
            ([env] if env else [])
            + self.dns()
            + self._state().get("known", [])
            + SEED_NODES
        ):
            if ip and ip not in out:
                out.append(ip)
        return out

    def pinned_node(self):
        state = self._state()
        if time.time() - state.get("at", 0) > NODE_TTL:
            return None
        return state.get("ip")

    def _check_cooldown_preflight(self):
        """Ensure neither local breaker nor CooldownManager is in cooldown."""
        self.breaker.check()
        if self.cooldown_manager is not None:
            self.cooldown_manager.check_preflight()

    def probe(self, ip):
        """Does this node serve the data routes? Returns (ok, status_or_err)."""
        self._check_cooldown_preflight()
        try:
            status = self._raw(ip, "GET", PROBE_PATH, None, timeout=12,
                               reuse=False)[0]
            self.record_observation(ip, status == 200)
            return status == 200, status
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            self.record_observation(ip, False)
            return False, exc

    def verify_tls(self, ip, timeout=10):
        """Confirm the cert is valid for HOST even though we dial an IP.

        Pinning by address must never mean trusting the address: the TLS
        handshake still uses SNI for the real hostname, so a wrong or
        hijacked node fails here rather than silently serving us data.
        """
        try:
            ctx = ssl.create_default_context()
            with socket.create_connection((ip, 443), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=HOST) as tls:
                    cert = tls.getpeercert()
            subject = dict(x[0] for x in cert["subject"])
            return True, subject.get("commonName", HOST)
        except (OSError, ssl.SSLError, KeyError, TypeError) as exc:
            return False, exc

    def select_node(self, force=False, report=None):
        self._check_cooldown_preflight()
        with self._lock:
            if not force:
                pinned = self.pinned_node()
                if pinned:
                    self._node = pinned
                    return pinned
            tried = self.candidates()
            unreachable = 0
            for ip in tried:
                ok, detail = self.probe(ip)
                if report:
                    report(ip, ok, detail)
                if ok:
                    self._save_state(ip, tried)
                    self._set_node(ip)
                    return ip
                if isinstance(detail, Exception):
                    unreachable += 1
            # Two very different failures wear the same exception, so say
            # which one happened: "every node refused to connect" is almost
            # always a local network problem, not PSX changing its addresses.
            if tried and unreachable == len(tried):
                raise NoHealthyNode(
                    f"could not connect to any of {', '.join(tried)} on port 443. "
                    "This usually means no network, a proxy, or a firewall -- "
                    f"not a {HOST} problem."
                )
            raise NoHealthyNode(
                f"no {HOST} node served {PROBE_PATH}; tried "
                f"{', '.join(tried) or 'nothing'}. PSX may have renumbered its "
                "nodes. Force one with PSX_NODE=<ip>, or run `psx-dps doctor`."
            )

    def _set_node(self, ip):
        if ip != self._node:
            self._close()
            self._node = ip

    # -- connection handling ---------------------------------------------

    def _close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _open(self, ip, timeout):
        """TLS to a pinned IP, still validated against the real hostname."""
        ctx = ssl.create_default_context()
        sock = socket.create_connection((ip, 443), timeout=timeout)
        conn = http.client.HTTPSConnection(HOST, timeout=timeout)
        conn.sock = ctx.wrap_socket(sock, server_hostname=HOST)
        return conn

    @staticmethod
    def _normalize_retry_after(value):
        """Normalize Retry-After (seconds or HTTP-date string) into int seconds or None."""
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            if not math.isfinite(value):
                return None
            return max(0, int(math.ceil(value)))
        if _parse_retry_after_seconds is not None:
            return _parse_retry_after_seconds(value)
        if isinstance(value, str):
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
        return None

    @staticmethod
    def _retry_after(resp):
        """Seconds PSX asked us to wait, if it said so. Supports both forms."""
        raw = resp.getheader("Retry-After")
        if not raw:
            return None
        raw = raw.strip()
        if raw.isdigit():
            return float(raw)
        try:  # HTTP-date form
            target = parsedate_to_datetime(raw)
            if target is None:
                return None
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            else:
                target = target.astimezone(timezone.utc)
            now = datetime.now(timezone.utc)
            return max(0.0, (target - now).total_seconds())
        except (TypeError, ValueError, IndexError):
            return None

    @staticmethod
    def _decode_content(resp, raw):
        """Remove HTTP content encoding before any charset decoding."""
        encoding = (resp.getheader("Content-Encoding") or "").lower()
        try:
            if "gzip" in encoding:
                raw = gzip.decompress(raw)
            elif "deflate" in encoding:
                try:
                    raw = zlib.decompress(raw)
                except zlib.error:
                    raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        except (OSError, zlib.error):
            pass  # not actually compressed; fall through to the raw bytes
        return raw

    def _read_body(self, resp):
        if self.single_response_limit is None:
            return self._decode_content(resp, resp.read())
        if resp.status != 200:
            return b""
        encoding = (resp.getheader("Content-Encoding") or "identity").lower().strip()
        if encoding != "identity":
            raise UpstreamError("Bounded official request received unexpected HTTP encoding")
        body = resp.read(self.single_response_limit + 1)
        if len(body) > self.single_response_limit:
            raise UpstreamError("Bounded official response exceeds the byte limit")
        return body

    def _raw(self, ip, method, path, body, timeout=None, reuse=True):
        """One HTTP round trip. Returns (status, response_body, retry_after)."""
        self._check_cooldown_preflight()
        timeout = timeout or self.timeout
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            # PSX gzips on request and the win is large -- the market watch
            # drops from ~476 KB to ~60 KB. At polling cadences that is the
            # difference between tens of megabytes a day and a few.
            "Accept-Encoding": "gzip, deflate" if self.single_response_limit is None else "identity",
            "Referer": f"https://{HOST}/",
            "X-Requested-With": "XMLHttpRequest",
        }
        if self.token_provider:
            token = self.token_provider.get_token()
            if token:
                headers["X-Req-Id"] = token
        payload = None
        if body is not None:
            from urllib.parse import urlencode

            payload = urlencode(body).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        budget_recorder = getattr(self, "budget_recorder", None)
        if budget_recorder is not None:
            budget_recorder.record_request(f"{method} {path}")

        if not reuse:
            conn = self._open(ip, timeout)
            try:
                conn.request(method, path, body=payload, headers=headers)
                resp = conn.getresponse()
                raw_bytes = self._read_body(resp)
                response_body = ResponseBody(raw_bytes, resp.getheader("Content-Type"))
                return resp.status, response_body, self._retry_after(resp)
            finally:
                conn.close()

        with self._lock:
            if self._conn is None:
                self._conn = self._open(ip, timeout)
            try:
                self._conn.request(method, path, body=payload, headers=headers)
                resp = self._conn.getresponse()
                raw_bytes = self._read_body(resp)
            except (http.client.HTTPException, OSError):
                # A kept-alive socket the server has since dropped: one clean
                # retry on a fresh connection before treating it as an error.
                self._close()
                self._check_cooldown_preflight()
                self.throttle.acquire()
                if budget_recorder is not None:
                    budget_recorder.record_request(f"{method} {path}")
                self._conn = self._open(ip, timeout)
                self._conn.request(method, path, body=payload, headers=headers)
                resp = self._conn.getresponse()
                raw_bytes = self._read_body(resp)
            if resp.will_close:
                self._close()
            response_body = ResponseBody(raw_bytes, resp.getheader("Content-Type"))
            return resp.status, response_body, self._retry_after(resp)

    # -- public API --------------------------------------------------------

    def request(self, path, body=None, ttl=0, force_refresh=False):
        """Fetch `path`, honouring the cache, throttle, retries and node pool."""
        self.clear_response_body()
        method = "POST" if body is not None else "GET"
        if not force_refresh:
            cached = self.cache.get(method, path, body, ttl)
            if cached is not None:
                return cached

        # Stand down before spending a request if PSX pushed back recently.
        self._check_cooldown_preflight()

        single_response = self.single_response_limit is not None
        node = HOST if single_response else self._node or self.select_node()
        last_error = None
        last_status = None
        reprobed = False

        attempts = 1 if single_response else self.retries
        for delay in backoff_delays(attempts):
            if delay:
                time.sleep(delay)
            self.throttle.acquire()
            try:
                if single_response:
                    status, response_body, retry_after = self._raw(node, method, path, body, reuse=False)
                else:
                    status, response_body, retry_after = self._raw(node, method, path, body)
                text = response_body.raw_bytes.decode("utf-8", "replace")
                self.requests_made += 1
                self.bytes_downloaded += len(text)
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                last_error = exc
                last_status = None
                self._close()
                if not single_response and not reprobed:
                    reprobed = True
                    try:
                        node = self.select_node(force=True)
                    except NoHealthyNode:
                        pass
                continue

            if status == 200:
                self.breaker.record_success()
                if self.cooldown_manager is not None:
                    self.cooldown_manager.record_success()
                if ttl > 0:
                    self.cache.set(method, path, body, text)
                self._response_state.body = response_body
                return text

            if status == 404 and not single_response and not reprobed:
                # Overwhelmingly this is the wrong-node failure, not a real
                # 404 -- re-probe the pool once before believing it.
                node, reprobed = self.select_node(force=True), True
                last_error = UpstreamError(f"{path}: HTTP 404 on node {node}")
                continue

            if status in (429, 503):
                # An explicit "you are asking too much". Do not burn the
                # remaining retries on it -- stand down so the next poll,
                # and every other project on this machine, backs off too.
                normalized_retry_after = self._normalize_retry_after(retry_after)
                reason = f"HTTP {status} on {path}"
                waited = self.breaker.record_failure(reason, normalized_retry_after)
                if self.cooldown_manager is not None:
                    self.cooldown_manager.record_error(
                        status,
                        retry_after=normalized_retry_after,
                        reason=reason,
                    )
                raise CoolingDown(
                    f"{path}: PSX returned HTTP {status}. Standing down for "
                    f"{int(waited)}s across all psx-dps processes here."
                )

            if status in (502, 504) and not single_response and not reprobed:
                # One node's gateway down is not the portal down. On 2026-10-23
                # 52.128.23.16 answered the main site's maintenance 502 while
                # 52.128.23.6 served data: ask the other address once. If no
                # node serves, keep this one: the failure must still reach the
                # breaker below, or a caller in a loop is never slowed.
                reprobed = True
                try:
                    node = self.select_node(force=True)
                except NoHealthyNode:
                    pass

            if status in (500, 502, 504):
                last_status = status
                last_error = UpstreamError(f"{path}: HTTP {status}")
                continue

            raise UpstreamError(f"{path}: HTTP {status}")

        # Repeated failure is itself a signal; cool down rather than let the
        # next scheduled run walk straight back into it.
        reason = (
            f"{attempts} failed attempts on {path}"
            + (f" (last: HTTP {last_status})" if last_status else "")
        )
        self.breaker.record_failure(
            reason,
            gateway=last_status in (502, 504))
        if self.cooldown_manager is not None:
            self.cooldown_manager.record_error(last_status or 503, reason=reason)
        raise TransportError(
            f"{path} failed after {attempts} attempts: {last_error}"
        )

    def close(self):
        with self._lock:
            self._close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

"""
The local token-less gateway.

CLI code agents that can point at another base URL (Codex ``model_providers``,
Claude Code ``ANTHROPIC_BASE_URL``, Gemini CLI ``GOOGLE_GEMINI_BASE_URL``) are
pointed here instead of at the vendor. The gateway:

  * listens on 127.0.0.1 only, on a free port;
  * opens one session per job with a random key; a request must carry that key
    (``Authorization: Bearer``, ``x-api-key``, ``x-goog-api-key`` or ``?key=``),
    so other local processes cannot use it, and the key dies with the job;
  * passes the request through unchanged (no translation) to the session's
    upstream base, through the Transport: the real secret is added there (by the
    host vault in platform mode), never in the CLI process;
  * drops whatever auth headers the CLI sent.

2xx answers are relayed as they arrive (SSE included, chunked to the CLI), with a
copy kept for usage accounting; other answers are returned whole. Only each
protocol's own model-call and model-listing paths are forwarded. A 2xx answer
whose usage cannot be read is booked at the request's estimate, never at $0.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socketserver
from pathlib import Path
import secrets as pysecrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from .credentials import Credential
from .errors import MeshError
from .transport.base import AuthSpec, HttpRequest, Transport
from .util import MAX_OUT_TOKENS, cost_number, finite_usd

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host"}
CLIENT_AUTH = {"authorization", "x-api-key", "x-goog-api-key", "api-key"}
#: not forwarded upstream: answers must come back as plain bytes (redaction, usage)
NOT_FORWARDED = {"accept-encoding", "range", "if-range"}
UPSTREAM_TIMEOUT = 900.0


class _Relay:
    """Writes an upstream answer to the CLI as it arrives, in HTTP/1.1 chunks."""

    def __init__(self, h: BaseHTTPRequestHandler) -> None:
        self.h, self.started = h, False

    def head(self, status: int, headers: dict[str, str]) -> None:
        h = self.h
        h.close_connection = True
        h._mesh_started = True  # type: ignore[attr-defined]
        h.send_response(status)
        for k, v in headers.items():
            if k.lower() not in HOP and k.lower() not in ("set-cookie", "content-encoding"):
                h.send_header(k, v)
        h.send_header("Transfer-Encoding", "chunked")
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.flush()
        self.started = True

    def write(self, data: bytes) -> None:
        if data:
            self.h.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self.h.wfile.flush()

    def end(self) -> None:
        self.h.wfile.write(b"0\r\n\r\n")
        self.h.wfile.flush()


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@dataclass
class GatewaySession:
    key_hash: str
    prefix: str  # "/s/<id>"
    credential: Credential
    upstream: str  # e.g. https://api.anthropic.com
    auth: AuthSpec | None
    extra_headers: dict[str, str] = field(default_factory=dict)
    expires: float = 0.0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    #: models this job's routing member allows; an empty set allows none
    allowed_models: frozenset[str] = frozenset()
    #: (model, tokens_in, tokens_out) -> USD or None
    pricer: Any = None
    #: (cost so far) -> reason to stop, or None (the spend guard, per request)
    guard: Any = None
    cost: float = 0.0
    unpriced: int = 0
    #: 2xx answers without readable usage, booked at their estimate
    estimated: int = 0
    #: model -> {"context": tokens, "output": tokens} (models.dev limits) or None
    limits: Any = None
    #: vendor-side tools (web search / fetch, code execution) allowed for this job's group
    vendor_tools: bool = True
    #: vendor-side remote MCP servers allowed (off by default: the vendor would reach any URL)
    remote_mcp: bool = False
    #: extra anthropic-beta names (without date) allowed on top of ANTHROPIC_BETAS
    extra_betas: frozenset[str] = frozenset()
    #: tool kind -> USD per use, from the catalog; tools without a price are an unpriced part
    tool_prices: dict[str, float] = field(default_factory=dict)
    cache_read: int = 0
    cache_write: int = 0
    stopped: str = ""
    #: served only on its own Unix socket (CLIs inside a credential's namespace), never on TCP
    unix_server: Any = None
    unix_dir: Any = None
    #: openai | anthropic | gemini: where the request names its model
    protocol: str = ""
    #: estimates of requests in flight (reserved before forwarding, settled after)
    reserved: float = 0.0
    #: shown in the 403 for a model outside the allow-list
    deny_hint: str = ""
    lock: Any = field(default_factory=threading.Lock)


class LocalGateway:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self._sessions: dict[str, GatewaySession] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    # ---- lifecycle ----
    def _handler(self, via_unix: bool) -> type:
        gw = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            timeout = 60  # socket read timeout: a slow or stuck client cannot hold a thread forever

            def log_message(self, *a: Any) -> None:
                pass

            def address_string(self) -> str:  # Unix sockets have no client address
                return "local"

            def _any(self) -> None:
                self.via_unix = via_unix
                try:
                    gw._handle(self)
                except Exception:  # never a silent dead connection: answer 500 if nothing was sent yet
                    self.close_connection = True
                    if not getattr(self, "_mesh_started", False):
                        try:
                            gw._err(self, 500, "gateway_error", "the gateway could not handle this request")
                        except OSError:
                            pass

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any  # noqa: N815

        return H

    def _ensure(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            H = self._handler(False)
            self._server = ThreadingHTTPServer(("127.0.0.1", 0), H)
            self._server.daemon_threads = True
            self.port = self._server.server_address[1]
            threading.Thread(target=self._server.serve_forever, name="mesh-gateway", daemon=True).start()

    def close(self) -> None:
        with self._lock:
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
                self._server = None

    # ---- sessions ----
    def open(self, credential: Credential, upstream: str, auth: AuthSpec | None, ttl: float = 6 * 3600,
             extra_headers: dict[str, str] | None = None, allowed_models: "set[str] | frozenset[str] | None" = None,
             pricer: Any = None, guard: Any = None, protocol: str = "", deny_hint: str = "", limits: Any = None,
             vendor_tools: bool = True, remote_mcp: bool = False, extra_betas: Any = (), tool_prices: dict[str, float] | None = None) -> tuple[str, str]:
        """Return (base_url, key) for one job."""
        self._ensure()
        key = "mesh-" + pysecrets.token_urlsafe(32)
        sid = pysecrets.token_hex(8)
        sess = GatewaySession(hashlib.sha256(key.encode()).hexdigest(), f"/s/{sid}", credential, upstream.rstrip("/"), auth,
                              dict(extra_headers or {}), time.time() + ttl, allowed_models=frozenset(allowed_models or ()),
                              pricer=pricer, guard=guard, protocol=protocol, deny_hint=deny_hint, limits=limits,
                              vendor_tools=vendor_tools, remote_mcp=remote_mcp, extra_betas=frozenset(extra_betas or ()),
                              tool_prices={k: float(v) for k, v in (tool_prices or {}).items() if finite_usd(v)})
        with self._lock:
            self._sessions[sess.key_hash] = sess
        return f"http://127.0.0.1:{self.port}/s/{sid}", key

    def open_unix(self, credential: Credential, upstream: str, auth: AuthSpec | None, unix_dir: Path, **kw: Any) -> tuple[str, str, str]:
        """A session served only on its own Unix socket ``<unix_dir>/gw.sock`` (folder 0700,
        socket 0600). Path-based Unix sockets are not scoped by network namespace, so a CLI
        inside the credential's netns reaches it through a forwarder on the namespace's own
        loopback. Returns (path prefix, key, socket path)."""
        url, key = self.open(credential, upstream, auth, **kw)
        prefix = urlsplit(url).path
        unix_dir = Path(unix_dir)
        unix_dir.parent.mkdir(parents=True, exist_ok=True)
        unix_dir.mkdir(mode=0o700)  # a fresh folder: nobody else can reach the socket before its chmod
        os.chmod(unix_dir, 0o700)
        sock = unix_dir / "gw.sock"
        # never os.umask: it is process-wide, and other threads create files meanwhile
        server = _UnixHTTPServer(str(sock), self._handler(True))
        os.chmod(sock, 0o600)
        threading.Thread(target=server.serve_forever, name="mesh-gateway-unix", daemon=True).start()
        with self._lock:
            s = self._sessions[hashlib.sha256(key.encode()).hexdigest()]
            s.unix_server, s.unix_dir = server, unix_dir
        return prefix, key, str(sock)

    def close_session(self, key: str) -> dict[str, Any] | None:
        """End a job's session; returns what went through it (for spend accounting)."""
        with self._lock:
            s = self._sessions.pop(hashlib.sha256(key.encode()).hexdigest(), None)
        if s is None:
            return None
        if s.unix_server is not None:
            s.unix_server.shutdown()
            s.unix_server.server_close()
            shutil.rmtree(s.unix_dir, ignore_errors=True)
        return {"credential": s.credential.id, "model": s.model, "requests": s.requests, "input_tokens": s.input_tokens,
                "output_tokens": s.output_tokens, "cache_read_tokens": s.cache_read, "cache_write_tokens": s.cache_write,
                # the known part stays (it counts toward caps); ``unpriced`` says how many requests had no price
                "cost_usd": round(s.cost, 6) if s.pricer else None, "unpriced": s.unpriced,
                "estimated": s.estimated, "stopped": s.stopped}

    def stopped(self, key: str) -> str:
        with self._lock:
            s = self._sessions.get(hashlib.sha256(key.encode()).hexdigest())
        return s.stopped if s else ""

    def active(self) -> int:
        now = time.time()
        with self._lock:
            return sum(1 for s in self._sessions.values() if s.expires > now)

    # ---- request handling ----
    @staticmethod
    def _client_key(h: BaseHTTPRequestHandler, query: list[tuple[str, str]]) -> str:
        auth = h.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        for name in ("x-api-key", "x-goog-api-key", "api-key"):
            if h.headers.get(name):
                return str(h.headers.get(name)).strip()
        return next((v for k, v in query if k == "key"), "")

    def _reply(self, h: BaseHTTPRequestHandler, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        h.close_connection = True  # one request per connection: no framing carried over
        h._mesh_started = True  # type: ignore[attr-defined]
        h.send_response(status)
        for k, v in (headers or {"Content-Type": "application/json"}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.send_header("Connection", "close")
        h.end_headers()
        h.wfile.write(body)

    def _err(self, h: BaseHTTPRequestHandler, status: int, kind: str, message: str) -> None:
        self._reply(h, status, json.dumps({"error": {"type": kind, "message": message}}).encode())

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        parts = urlsplit(h.path)
        query = parse_qsl(parts.query, keep_blank_values=True)
        key = self._client_key(h, query)
        with self._lock:
            sess = self._sessions.get(hashlib.sha256(key.encode()).hexdigest()) if key else None
        # key and path are checked before a single body byte is read
        via_unix = bool(getattr(h, "via_unix", False))
        if sess is None or sess.expires < time.time() or not parts.path.startswith(sess.prefix + "/") \
                or (sess.unix_server is not None) != via_unix or (via_unix and h.server is not sess.unix_server):
            # a Unix-socket session is only served on its own socket, a TCP one only on TCP
            self._err(h, 401, "authentication_error", "unknown or expired gateway key")
            return
        if sess.stopped:
            self._err(h, 402, "spend_limit", sess.stopped)
            return
        try:
            body = _read_body(h)
        except _BadBody as exc:
            self._err(h, exc.status, "invalid_request_error", str(exc))
            return
        try:
            rest = normalise_path(parts.path[len(sess.prefix):])
            model = request_model(rest, body, sess.protocol, h.command)
        except _BadBody as exc:
            self._err(h, exc.status, "invalid_request_error", str(exc))
            return
        if model is None and not (h.command == "GET" and not body):
            self._err(h, 403, "permission_error", "requests through Mesh must name a model")
            return
        if model is not None and not model_allowed(model, sess.allowed_models):
            allowed = sorted(sess.allowed_models) or ["(none)"]
            hint = sess.deny_hint or "add it to the routing member's auxiliary models on the routing-group page"
            self._err(h, 403, "permission_error", f"model {model!r} was refused for this job (allowed: {allowed}); to allow it, {hint}")
            return
        # vendor-side tools: remote MCP and unknown betas refused; search / fetch / code execution
        # allowed by the group's switch, priced from the catalog or counted as an unpriced part
        try:
            tools = check_vendor_tools(sess, body, h.headers)
        except _BadBody as exc:
            self._err(h, exc.status, "permission_error", str(exc))
            return
        # reserve this request's estimate before forwarding, so parallel requests cannot all pass the guard
        kind = request_kind(rest, sess.protocol)
        est, est_priced, tools_unpriced = 0.0, False, False
        if model is not None and sess.pricer is not None and kind != "count":
            try:
                e = request_estimate(sess.pricer, model, body, kind=kind, unpriced=None,
                                     limits=(sess.limits(model) if sess.limits else None), protocol=sess.protocol)
            except _BadBody as exc:
                self._err(h, exc.status, "invalid_request_error", str(exc))
                return
            est, est_priced = (0.0, False) if e is None else (e, True)
            for tkind, uses in tools:
                price = sess.tool_prices.get(tkind)
                if price is None:
                    tools_unpriced = True
                elif est_priced:
                    est += uses * price
        if sess.protocol == "openai" and kind == "generate" and rest.endswith("/completions"):
            body = with_stream_usage(body)  # a chat stream reports its usage only when asked to
        if not finite_usd(est):  # fail closed: never add a value the guard cannot compare
            self._err(h, 402, "spend_limit", "this request's spend estimate is not a finite amount")
            return
        with sess.lock:
            if sess.guard is not None:
                reason = sess.guard(sess.cost + sess.reserved + est)
                if reason:
                    sess.stopped = reason
                    self._err(h, 402, "spend_limit", reason)
                    return
            sess.reserved += est
        q = [(k, v) for k, v in query if k != "key"]
        url = sess.upstream + rest + (("?" + urlencode(q)) if q else "")
        headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP and k.lower() not in CLIENT_AUTH and k.lower() not in NOT_FORWARDED}
        headers.update(sess.extra_headers)
        relay = _Relay(h)
        try:
            resp = self.transport.request(HttpRequest(h.command, url, headers, body, UPSTREAM_TIMEOUT, auth=sess.auth, sink=relay),
                                          sess.credential)
        except MeshError as exc:
            with sess.lock:
                sess.reserved -= est
                if relay.started:
                    # cut off mid-answer (the CLI went away, or the stream broke): the vendor may
                    # have billed it, so the estimate is booked; without a price it is unpriced
                    sess.requests += 1
                    sess.estimated += 1
                    if est_priced:
                        sess.cost += est
                    if not est_priced or tools_unpriced:
                        sess.unpriced += 1
            if not relay.started:
                self._reply(h, 502, ('{"error":{"type":"gateway_error","code":"%s","message":%s}}' % (exc.code, _json_str(str(exc)))).encode())
            return
        tin, tout, cr, cw, found = read_usage(resp.body)
        with sess.lock:
            sess.requests += 1
            sess.reserved -= est
            if model and not sess.model:
                sess.model = model
            sess.input_tokens += tin
            sess.output_tokens += tout
            sess.cache_read += cr
            sess.cache_write += cw
            if model and sess.pricer is not None and kind != "count":
                # each request priced by its own model; cache tokens at the cache prices
                if 200 <= resp.status < 300 and not found:
                    # billed, but its usage cannot be read (e.g. a stream that does not report it):
                    # book the estimate, so the caps still hold
                    c = est if est_priced else None
                    sess.estimated += 1
                elif cr or cw:
                    c = sess.pricer(model, tin, tout, cache_read=cr, cache_write=cw)
                else:
                    c = sess.pricer(model, tin, tout) if (tin or tout) else 0.0
                if c is not None and not finite_usd(c):
                    c = None
                    sess.stopped = "a request's price is not a finite amount; the job is stopped"
                if c is not None and found and 200 <= resp.status < 300:
                    # priced vendor tools are booked at their conservative estimate (uses x price)
                    c += sum(uses * sess.tool_prices[t] for t, uses in tools if t in sess.tool_prices)
                if c is None or (tools_unpriced and 200 <= resp.status < 300):
                    sess.unpriced += 1  # no price, or a vendor tool fee that is not known
                if c is not None:
                    sess.cost += c
            if sess.guard is not None:
                reason = sess.guard(sess.cost + sess.reserved)
                if reason:
                    sess.stopped = reason  # the next request is refused; the job is stopped
        if relay.started:
            return  # already relayed piece by piece
        out = {k: v for k, v in resp.headers.items() if k.lower() not in HOP and k.lower() != "set-cookie"}
        self._reply(h, resp.status, resp.body, out)


def _json_str(s: str) -> str:
    return json.dumps(s)


MAX_BODY = 64 * 1024 * 1024
MAX_CHUNK = 16 * 1024 * 1024
HEX_RE = re.compile(r"^[0-9A-Fa-f]{1,8}$")
CL_RE = re.compile(r"^[0-9]{1,12}$", re.ASCII)


class _BadBody(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _read_body(h: BaseHTTPRequestHandler) -> bytes | None:
    """Content-Length or chunked, with limits enforced while reading."""
    tes = h.headers.get_all("Transfer-Encoding") or []
    cls = h.headers.get_all("Content-Length") or []
    if len(tes) > 1:
        raise _BadBody(400, "more than one Transfer-Encoding header")
    if len({c.strip() for c in cls}) > 1:
        raise _BadBody(400, "two different Content-Length headers")
    te = (tes[0] if tes else "").strip().lower()
    cl = cls[0] if cls else None
    if te and cl is not None:
        raise _BadBody(400, "Transfer-Encoding and Content-Length together are refused")
    if te:
        if te != "chunked":
            raise _BadBody(400, "only chunked transfer encoding is accepted")
        out = bytearray()
        while True:
            line = h.rfile.readline(64)
            size_txt = line.split(b";", 1)[0].strip().decode("ascii", "replace")
            if not HEX_RE.fullmatch(size_txt):
                raise _BadBody(400, "bad chunk size")
            size = int(size_txt, 16)
            if size > MAX_CHUNK or len(out) + size > MAX_BODY:
                raise _BadBody(413, "request body too large")
            if size == 0:
                for _ in range(32):  # trailers, bounded
                    if h.rfile.readline(1024) in (b"\r\n", b"\n", b""):
                        break
                break
            data = h.rfile.read(size)
            if len(data) != size:
                raise _BadBody(400, "truncated chunk")
            out += data
            if h.rfile.readline(4) not in (b"\r\n", b"\n"):
                raise _BadBody(400, "bad chunk terminator")
        return bytes(out)
    if cl is None:
        return None
    if not CL_RE.fullmatch(cl.strip()):
        raise _BadBody(400, "bad Content-Length")
    length = int(cl)
    if length > MAX_BODY:
        raise _BadBody(413, "request body too large")
    data = h.rfile.read(length) if length else b""
    if len(data) != length:
        raise _BadBody(400, "truncated body")
    return data or None


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _BadBody(400, f"duplicate JSON key {k!r}")
        out[k] = v
    return out


_SEG_SAFE = ":@-._~!$&'()*+,="
GEMINI_METHODS = ("generateContent", "streamGenerateContent", "countTokens", "embedContent")
GEMINI_CALL = re.compile(r"^/v1[a-z0-9]*/models/([A-Za-z0-9._-]+):(" + "|".join(GEMINI_METHODS) + r")$")
GEMINI_READ = re.compile(r"^/v1[a-z0-9]*/models(?:/[A-Za-z0-9._-]+)?$")
#: OpenAI-style bases already end in /v1 (or the subscription's backend path), so the CLI
#: sends /responses etc.; a leading /v1 is accepted as well
OPENAI_CALL = re.compile(r"^(?:/v1)?/(?:responses|responses/compact|responses/input_tokens|chat/completions|completions|embeddings)$")
OPENAI_READ = re.compile(r"^(?:/v1)?/models(?:/[A-Za-z0-9._:-]+)?$")
ANTHROPIC_CALL = re.compile(r"^/v1/messages(?:/count_tokens)?$")
ANTHROPIC_READ = re.compile(r"^/v1/models(?:/[A-Za-z0-9._-]+)?$")
ALLOWED_PATHS = {"openai": (OPENAI_CALL, OPENAI_READ), "anthropic": (ANTHROPIC_CALL, ANTHROPIC_READ)}


#: anthropic-beta names (the date suffix removed) the CLIs send in normal use; any other
#: value is refused (the catalog's ``gateway.anthropic_betas`` can add names). Remote MCP
#: (``mcp-client``) is allowed only when the group allows remote MCP.
ANTHROPIC_BETAS = frozenset({
    "claude-code", "interleaved-thinking", "fine-grained-tool-streaming", "context-management", "context-1m", "oauth",
    "token-counting", "prompt-caching", "extended-cache-ttl", "token-efficient-tools", "output-128k", "effort",
    "structured-outputs", "tool-search-tool", "advanced-tool-use", "web-search", "web-fetch", "code-execution", "computer-use",
})
_DATE_TAIL = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")
#: vendor-side tool types -> tool kind
_OPENAI_TOOLS = {"web_search": "web_search", "web_search_preview": "web_search", "file_search": "file_search",
                 "code_interpreter": "code_execution", "image_generation": "image_generation"}
_ANTHROPIC_TOOLS = (("web_search_", "web_search"), ("web_fetch_", "web_fetch"), ("code_execution_", "code_execution"))
_GEMINI_TOOLS = {"googleSearch": "web_search", "google_search": "web_search", "googleSearchRetrieval": "web_search",
                 "google_search_retrieval": "web_search", "enterpriseWebSearch": "web_search", "enterprise_web_search": "web_search",
                 "urlContext": "web_fetch", "url_context": "web_fetch", "codeExecution": "code_execution",
                 "code_execution": "code_execution", "googleMaps": "maps", "google_maps": "maps"}
DEFAULT_TOOL_USES = 10


def check_vendor_tools(sess: Any, body: bytes | None, headers: Any) -> list[tuple[str, int]]:
    """The vendor-side tools a request asks for, as (kind, conservative number of uses).
    Remote MCP (OpenAI ``mcp`` tools, Anthropic ``mcp_servers`` or the ``mcp-client`` beta)
    and anthropic-beta values outside the allow-list are refused (403); search, fetch and
    code execution are refused only when the group switched vendor tools off."""
    protocol = getattr(sess, "protocol", "")
    try:
        doc = json.loads(body) if body else {}
    except ValueError:
        doc = {}
    doc = doc if isinstance(doc, dict) else {}
    found: list[tuple[str, int]] = []
    mcp = False

    def uses(t: dict[str, Any]) -> int:
        n = t.get("max_uses")
        return int(n) if isinstance(n, int) and not isinstance(n, bool) and 0 < n <= 1000 else DEFAULT_TOOL_USES

    tools = doc.get("tools") if isinstance(doc.get("tools"), list) else []
    if protocol == "openai":
        for t in tools:
            typ = str((t or {}).get("type") or "") if isinstance(t, dict) else ""
            if typ == "mcp":
                mcp = True
            kind = _OPENAI_TOOLS.get(typ) or ("web_search" if typ.startswith("web_search") else None)
            if kind:
                found.append((kind, uses(t)))
        if doc.get("web_search_options") is not None:
            found.append(("web_search", DEFAULT_TOOL_USES))
    elif protocol == "anthropic":
        if doc.get("mcp_servers"):
            mcp = True
        for t in tools:
            typ = str((t or {}).get("type") or "") if isinstance(t, dict) else ""
            for prefix, kind in _ANTHROPIC_TOOLS:
                if typ.startswith(prefix):
                    found.append((kind, uses(t)))
        allowed = ANTHROPIC_BETAS | getattr(sess, "extra_betas", frozenset())
        for raw in (headers.get_all("anthropic-beta") if hasattr(headers, "get_all") else [headers.get("anthropic-beta")]) or []:
            for v in str(raw or "").split(","):
                v = v.strip()
                if not v:
                    continue
                name = _DATE_TAIL.sub("", v.lower())
                if name == "mcp-client":
                    mcp = True
                elif name not in allowed:
                    raise _BadBody(403, f"anthropic-beta {v!r} is not allowed through Mesh (allowed: Mesh's list plus the catalog's "
                                        "gateway.anthropic_betas)")
    elif protocol == "gemini":
        for t in tools:
            if isinstance(t, dict):
                for key in t:
                    if key in _GEMINI_TOOLS:
                        found.append((_GEMINI_TOOLS[key], DEFAULT_TOOL_USES))
    if mcp and not getattr(sess, "remote_mcp", False):
        raise _BadBody(403, "remote MCP servers run by the vendor are off for this routing group (the vendor would reach any "
                            "address for the agent); allow them in the group's settings if you trust them")
    if found and not getattr(sess, "vendor_tools", True):
        raise _BadBody(403, f"vendor-side tools ({', '.join(sorted({k for k, _ in found}))}) are off for this routing group; "
                            "turn on 允许厂商端联网工具 for the group to use them")
    return found


def request_kind(path: str, protocol: str = "") -> str:
    """count (free token counting), embed (no output tokens) or generate."""
    if path.endswith(("/messages/count_tokens", ":countTokens", "/responses/input_tokens")):
        return "count"
    if path.endswith(("/embeddings", ":embedContent")):
        return "embed"
    return "generate"


def with_stream_usage(body: bytes | None) -> bytes | None:
    """An OpenAI chat or completions request that streams, asked to report its usage in the
    last event."""
    try:
        doc = json.loads(body) if body else None
    except ValueError:
        return body
    if not isinstance(doc, dict) or doc.get("stream") is not True:
        return body
    so = doc.get("stream_options")
    if so is None:
        doc["stream_options"] = {"include_usage": True}
    elif isinstance(so, dict) and so.get("include_usage") is not True:
        so["include_usage"] = True
    else:
        return body
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()


def normalise_path(path: str) -> str:
    """The path forwarded upstream, rebuilt from decoded segments. Refused: parameters (;),
    backslashes, empty or dot segments, and any percent-encoded '.', '/', '\\' or '%'
    (a double encoding), so every parser sees the same path."""
    from urllib.parse import quote

    if not path.startswith("/") or ";" in path or "\\" in path or "//" in path:
        raise _BadBody(400, "request path with parameters, backslashes or empty segments")
    if re.search(r"%(2e|2f|5c|25)", path, re.I):
        raise _BadBody(400, "request path with encoded dots or separators")
    segs = path[1:].split("/")
    out = []
    for i, seg in enumerate(segs):
        d = unquote(seg)
        if d in (".", "..") or (not d and i != len(segs) - 1) or any(c in d for c in "/\\%") or any(not c.isprintable() for c in d):
            raise _BadBody(400, "request path with dot segments or unprintable characters")
        out.append(quote(d, safe=_SEG_SAFE))
    return "/" + "/".join(out)


def request_model(path: str, body: bytes | None, protocol: str = "", method: str = "POST") -> str | None:
    """The model a request asks for, by the vendor's shape: Gemini names it in the path
    (``/models/<m>:verb``), OpenAI and Anthropic in the JSON body. Paths with parameters
    (``;``) or encoded separators, bodies with duplicate keys, and requests whose path and
    body name different models are refused."""
    low = path.lower()
    if ";" in path or "%2f" in low or "%5c" in low or "\\" in path or "/../" in path + "/" or "/./" in path + "/":
        raise _BadBody(400, "request path with parameters or encoded separators")
    doc: Any = None
    if body:
        try:
            doc = json.loads(body, object_pairs_hook=_no_duplicates)
        except _BadBody:
            raise
        except ValueError:
            doc = None
    body_model = doc.get("model") if isinstance(doc, dict) else None
    if body_model is not None and not isinstance(body_model, str):
        raise _BadBody(400, "model must be a string")
    m = re.search(r"/models/([^/:?]+)(?::[A-Za-z]+)?$", path)
    path_model = unquote(m.group(1)) if m else None
    if path_model is not None and body_model is not None and path_model != body_model:
        raise _BadBody(400, "the path and the body name different models")
    if protocol == "gemini":
        # only /v1*/models/<id>:<method> with a known method; read-only model listing by GET
        call = GEMINI_CALL.match(path)
        if call is None:
            if method == "GET" and not body and GEMINI_READ.match(path):
                return None
            raise _BadBody(403, "this Gemini request path is not allowed through Mesh")
        if method != "POST":
            raise _BadBody(403, "this request method is not allowed through Mesh")
        pm = call.group(1)
        if body_model is not None and body_model.removeprefix("models/") != pm:
            raise _BadBody(400, "the path and the body name different models")
        return pm
    if protocol in ALLOWED_PATHS:
        # only the protocol's own model calls (POST, model in the body) and model listing (GET)
        call, read = ALLOWED_PATHS[protocol]
        if call.match(path):
            if method != "POST":
                raise _BadBody(403, "this request method is not allowed through Mesh")
            if protocol == "openai" and isinstance(doc, dict) and doc.get("background") is not None and doc.get("background") is not False:
                # answered later, billed later, read only through /responses/<id>: never seen here
                raise _BadBody(403, "background responses are not allowed through Mesh (their cost cannot be seen)")
            return body_model
        if method == "GET" and not body and read.match(path):
            return None
        raise _BadBody(403, f"this {protocol} request path is not allowed through Mesh")
    return body_model or path_model


def model_allowed(model: str, allowed: "frozenset[str] | set[str]") -> bool:
    """Exact match only. A CLI's own expansions (an alias to a dated id) are added to the
    allow-list from the catalog's ``model_aliases``, never guessed from the name."""
    return model in allowed


def request_estimate(pricer: Any, model: str, body: bytes | None, kind: str = "generate", unpriced: Any = 0.0,
                     limits: dict[str, Any] | None = None, protocol: str = "") -> Any:
    """Upper estimate for one request before it is sent: its input size plus its own
    output limit (when it names none: the model's own maximum output from ``limits``, else
    32768 tokens; none for embeddings), times the number of answers it asks for (OpenAI
    ``n``, Gemini ``candidateCount``). Input the vendor keeps on its side (OpenAI
    ``previous_response_id`` / ``conversation``, Gemini ``cachedContent``) is estimated at
    the model's context limit, and refused when that is unknown. Values over the limits
    are refused. ``unpriced`` is returned when the model has no price."""
    from .util import MAX_COUNT

    def limit(name: str) -> float | None:
        v = (limits or {}).get(name)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 < v <= MAX_OUT_TOKENS * 10 else None

    out_tokens = 0.0 if kind == "embed" else min(limit("output") or UNKNOWN_OUTPUT_TOKENS, MAX_OUT_TOKENS)
    in_tokens = len(body or b"") / 3.0
    answers = 1.0

    def bad_constant(name: str) -> Any:
        raise _BadBody(400, f"{name} is not a valid JSON number")

    def check(v: Any, name: str) -> float:
        try:
            return cost_number(v, name, MAX_OUT_TOKENS)
        except MeshError as exc:
            raise _BadBody(400, str(exc)) from None

    try:
        doc = json.loads(body, parse_constant=bad_constant) if body else {}
    except ValueError:
        # not JSON the estimate can read (e.g. a number with thousands of digits): the limits
        # in it cannot be checked, so it is refused rather than estimated at the defaults
        raise _BadBody(400, "the request body is not valid JSON") from None
    def count(v: Any, name: str) -> float:
        try:
            return max(1.0, cost_number(v, name, MAX_COUNT))
        except MeshError as exc:
            raise _BadBody(400, str(exc)) from None

    if isinstance(doc, dict):
        outs = [check(doc[k], k) for k in ("max_tokens", "max_output_tokens", "max_completion_tokens") if doc.get(k) is not None]
        for nk in ("n", "best_of"):  # best_of: legacy completions generate that many server-side
            if doc.get(nk) is not None:
                answers = max(answers, count(doc[nk], nk))
        for gk in ("generationConfig", "generation_config"):  # Gemini accepts both spellings
            gen = doc.get(gk)
            if isinstance(gen, dict):
                outs += [check(gen[k], k) for k in ("maxOutputTokens", "max_output_tokens") if gen.get(k) is not None]
                for ck in ("candidateCount", "candidate_count"):
                    if gen.get(ck) is not None:
                        answers = max(answers, count(gen[ck], ck))
        if outs:
            out_tokens = max(outs)
        stored = [k for k in ("previous_response_id", "conversation", "cachedContent", "cached_content") if doc.get(k)]
        if stored:
            ctx = limit("context")
            if ctx is None:
                raise _BadBody(403, f"{stored[0]} refers to input kept by the vendor, and this model's context size is unknown, "
                                    "so its cost cannot be estimated")
            in_tokens = max(in_tokens, ctx)
    c = pricer(model, in_tokens, out_tokens * answers)
    if c is None:
        return unpriced
    return float(c) if finite_usd(c) else float("nan")  # the caller refuses a non-finite estimate


#: estimated output when a request names no limit and the model's own maximum is unknown
UNKNOWN_OUTPUT_TOKENS = 32768.0


def _tok(v: Any) -> int:
    """A token count from a vendor answer: a finite number, not negative, else 0."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0 or v > 1e12:
        return 0
    return int(v)


def _usage_docs(body: bytes) -> list[Any]:
    """The JSON documents of an answer: one object, a JSON array of them (Gemini's stream
    without alt=sse), or SSE ``data:`` lines."""
    docs: list[Any] = []
    text = body.decode("utf-8", "replace") if body else ""
    try:
        d = json.loads(text)
        docs.extend(d if isinstance(d, list) else [d])
    except ValueError:
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    docs.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    return docs


def cache_usage_of(body: bytes, docs: list[Any] | None = None) -> tuple[int, int]:
    """(cache read, cache write) tokens, which Anthropic counts apart from input_tokens."""
    cr = cw = 0
    for d in docs if docs is not None else _usage_docs(body):
        if not isinstance(d, dict):
            continue
        for u in (d.get("usage"), (d.get("message") or {}).get("usage") if isinstance(d.get("message"), dict) else None):
            if isinstance(u, dict):
                cr = max(cr, _tok(u.get("cache_read_input_tokens")))
                cw = max(cw, _tok(u.get("cache_creation_input_tokens")))
    return cr, cw


def usage_of(body: bytes) -> tuple[int, int]:
    return read_usage(body)[:2]


def read_usage(body: bytes) -> tuple[int, int, int, int, bool]:
    """(input, output, cache read, cache write, usage found) from an OpenAI / Anthropic /
    Gemini answer, JSON, JSON array or SSE. Gemini's thinking tokens are billed as output
    and counted so. ``found`` is False when no usage block was there at all."""
    docs = _usage_docs(body)
    tin = tout = 0
    found = False
    for d in docs:
        if not isinstance(d, dict):
            continue
        for u in (d.get("usage"), (d.get("response") or {}).get("usage") if isinstance(d.get("response"), dict) else None,
                  (d.get("message") or {}).get("usage") if isinstance(d.get("message"), dict) else None):
            if isinstance(u, dict) and any(_is_count(u.get(k)) for k in USAGE_KEYS):
                found = True
                tin = max(tin, _tok(u.get("input_tokens") or u.get("prompt_tokens")))
                tout = max(tout, _tok(u.get("output_tokens") or u.get("completion_tokens")))
        g = d.get("usageMetadata")
        if isinstance(g, dict) and any(_is_count(g.get(k)) for k in ("promptTokenCount", "candidatesTokenCount", "totalTokenCount")):
            found = True
            tin = max(tin, _tok(g.get("promptTokenCount")))
            tout = max(tout, _tok(g.get("candidatesTokenCount")) + _tok(g.get("thoughtsTokenCount")))
    types = {d.get("type") for d in docs if isinstance(d, dict)}
    if "message_start" in types and "message_stop" not in types and "message_delta" not in types:
        found = False  # an Anthropic stream that ended before its final usage: not the real count
    cr, cw = cache_usage_of(body, docs)
    return tin, tout, cr, cw, found


USAGE_KEYS = ("input_tokens", "prompt_tokens", "output_tokens", "completion_tokens")


def _is_count(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and 0 <= v <= 1e12

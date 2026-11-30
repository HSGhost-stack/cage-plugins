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

Responses are buffered, then returned (streaming responses still arrive whole).
"""

from __future__ import annotations

import hashlib
import json
import secrets as pysecrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from .credentials import Credential
from .errors import MeshError
from .transport.base import AuthSpec, HttpRequest, Transport

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host"}
CLIENT_AUTH = {"authorization", "x-api-key", "x-goog-api-key", "api-key"}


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


class LocalGateway:
    def __init__(self, transport: Transport) -> None:
        self.transport = transport
        self._sessions: dict[str, GatewaySession] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    # ---- lifecycle ----
    def _ensure(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            gw = self

            class H(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, *a: Any) -> None:
                    pass

                def _any(self) -> None:
                    gw._handle(self)

                do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _any  # noqa: N815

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
             extra_headers: dict[str, str] | None = None) -> tuple[str, str]:
        """Return (base_url, key) for one job."""
        self._ensure()
        key = "mesh-" + pysecrets.token_urlsafe(32)
        sid = pysecrets.token_hex(8)
        sess = GatewaySession(hashlib.sha256(key.encode()).hexdigest(), f"/s/{sid}", credential, upstream.rstrip("/"), auth,
                              dict(extra_headers or {}), time.time() + ttl)
        with self._lock:
            self._sessions[sess.key_hash] = sess
        return f"http://127.0.0.1:{self.port}/s/{sid}", key

    def close_session(self, key: str) -> dict[str, Any] | None:
        """End a job's session; returns what went through it (for spend accounting)."""
        with self._lock:
            s = self._sessions.pop(hashlib.sha256(key.encode()).hexdigest(), None)
        if s is None:
            return None
        return {"credential": s.credential.id, "model": s.model, "requests": s.requests,
                "input_tokens": s.input_tokens, "output_tokens": s.output_tokens}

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
        h.send_response(status)
        for k, v in (headers or {"Content-Type": "application/json"}).items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    def _handle(self, h: BaseHTTPRequestHandler) -> None:
        parts = urlsplit(h.path)
        query = parse_qsl(parts.query, keep_blank_values=True)
        key = self._client_key(h, query)
        body = _read_body(h)
        with self._lock:
            sess = self._sessions.get(hashlib.sha256(key.encode()).hexdigest()) if key else None
        if sess is None or sess.expires < time.time() or not parts.path.startswith(sess.prefix + "/"):
            self._reply(h, 401, b'{"error":{"type":"authentication_error","message":"unknown or expired gateway key"}}')
            return
        rest = parts.path[len(sess.prefix):]
        q = [(k, v) for k, v in query if k != "key"]
        url = sess.upstream + rest + (("?" + urlencode(q)) if q else "")
        headers = {k: v for k, v in h.headers.items() if k.lower() not in HOP and k.lower() not in CLIENT_AUTH}
        headers.update(sess.extra_headers)
        sess.requests += 1
        try:
            resp = self.transport.request(HttpRequest(h.command, url, headers, body, 900.0, auth=sess.auth), sess.credential)
        except MeshError as exc:
            self._reply(h, 502, ('{"error":{"type":"gateway_error","code":"%s","message":%s}}' % (exc.code, _json_str(str(exc)))).encode())
            return
        if body and not sess.model:
            try:
                sess.model = str((json.loads(body) or {}).get("model") or "")
            except (ValueError, AttributeError):
                pass
        tin, tout = usage_of(resp.body)
        sess.input_tokens += tin
        sess.output_tokens += tout
        out = {k: v for k, v in resp.headers.items() if k.lower() not in HOP and k.lower() != "set-cookie"}
        self._reply(h, resp.status, resp.body, out)


def _json_str(s: str) -> str:
    return json.dumps(s)


def _read_body(h: BaseHTTPRequestHandler, limit: int = 64 * 1024 * 1024) -> bytes | None:
    """Content-Length or chunked transfer encoding."""
    if "chunked" in (h.headers.get("Transfer-Encoding") or "").lower():
        out = bytearray()
        while True:
            size = int(h.rfile.readline().split(b";", 1)[0].strip() or b"0", 16)
            if size == 0:
                while h.rfile.readline() not in (b"\r\n", b"\n", b""):
                    pass
                break
            out += h.rfile.read(size)
            h.rfile.readline()
            if len(out) > limit:
                raise ValueError("request body too large")
        return bytes(out)
    length = int(h.headers.get("Content-Length") or 0)
    return h.rfile.read(length) if length else None


def usage_of(body: bytes) -> tuple[int, int]:
    """(input, output) tokens from an OpenAI / Anthropic / Gemini answer, JSON or SSE."""
    docs: list[Any] = []
    text = body.decode("utf-8", "replace") if body else ""
    try:
        docs.append(json.loads(text))
    except ValueError:
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    docs.append(json.loads(line[5:].strip()))
                except ValueError:
                    continue
    tin = tout = 0
    for d in docs:
        if not isinstance(d, dict):
            continue
        for u in (d.get("usage"), (d.get("response") or {}).get("usage") if isinstance(d.get("response"), dict) else None,
                  (d.get("message") or {}).get("usage") if isinstance(d.get("message"), dict) else None):
            if isinstance(u, dict):
                tin = max(tin, int(u.get("input_tokens") or u.get("prompt_tokens") or 0))
                tout = max(tout, int(u.get("output_tokens") or u.get("completion_tokens") or 0))
        g = d.get("usageMetadata")
        if isinstance(g, dict):
            tin = max(tin, int(g.get("promptTokenCount") or 0))
            tout = max(tout, int(g.get("candidatesTokenCount") or 0))
    return tin, tout

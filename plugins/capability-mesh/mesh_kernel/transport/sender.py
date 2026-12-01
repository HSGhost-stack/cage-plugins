"""
Low-level HTTP senders used by transports.

``UrllibSender`` is the stdlib implementation with:
  * per-request proxy (or the environment's proxy settings, or none for loopback),
  * immediate cancellation: open sockets are tracked and shut down when the
    cancel event fires, even while waiting for response headers,
  * streaming to disk with a size cap.

``ReplaySender`` serves recorded fixtures and never touches the network.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..errors import Cancelled, TransportError
from ..util import write_bytes_atomic
from .base import HttpResponse


@dataclass
class Outgoing:
    """A fully prepared request (secret already applied by the transport)."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    timeout: float
    proxy: str | None = None  # explicit proxy URL; None = environment settings
    stream_to: Path | None = None
    max_bytes: int = 512 * 1024 * 1024
    #: follow redirects (only key-less requests do; auth headers are dropped on the way)
    follow_redirects: bool = False
    sink: Any = None


Sender = Callable[[Outgoing, "threading.Event | None"], HttpResponse]


def is_loopback(host: str) -> bool:
    h = (host or "").strip("[]").lower()
    if h in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _close_now(conn: http.client.HTTPConnection) -> None:
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
    try:
        conn.close()
    except Exception:
        pass


AUTH_HEADERS = ("authorization", "x-api-key", "x-goog-api-key", "api-key", "cookie", "proxy-authorization")


class _Redirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect of a request that carried a secret: the 3xx comes back
    as is (as on the platform). Key-less requests may follow, minus any auth header."""

    def __init__(self, follow: bool) -> None:
        self.follow = follow

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if not self.follow:
            return None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            for h in list(new.headers):
                if h.lower() in AUTH_HEADERS:
                    del new.headers[h]
            for h in list(new.unredirected_hdrs):
                if h.lower() in AUTH_HEADERS:
                    del new.unredirected_hdrs[h]
        return new


def _build_opener(cancel: threading.Event | None, proxy: str | None, loopback: bool, follow: bool = False):
    lock = threading.Lock()
    conns: set[http.client.HTTPConnection] = set()

    def _abort() -> None:
        with lock:
            items = list(conns)
        for c in items:
            _close_now(c)

    def _mixin(base: type) -> type:
        class Tracked(base):  # type: ignore[misc, valid-type]
            def connect(self) -> None:
                if cancel is not None and cancel.is_set():
                    raise InterruptedError("cancelled")
                with lock:
                    conns.add(self)
                super().connect()

            def close(self) -> None:
                with lock:
                    conns.discard(self)
                super().close()

        return Tracked

    http_cls = _mixin(http.client.HTTPConnection)
    https_cls = _mixin(http.client.HTTPSConnection)

    class H(urllib.request.HTTPHandler):
        def http_open(self, req):  # type: ignore[override]
            return self.do_open(http_cls, req)

    class HS(urllib.request.HTTPSHandler):
        def https_open(self, req):  # type: ignore[override]
            return self.do_open(https_cls, req, context=self._context)

    handlers: list[Any] = [H(), HS(), _Redirects(follow)]
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    elif loopback:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers), _abort


def relay(resp: Any, status: int, headers: dict[str, str], sink: Any, max_bytes: int, url: str) -> HttpResponse:
    """Pass a 2xx answer to ``sink`` piece by piece as it arrives (SSE included), keeping a
    copy for usage accounting."""
    read = getattr(resp, "read1", None) or resp.read
    sink.head(status, headers)
    body = bytearray()
    while True:
        chunk = read(1 << 16)
        if not chunk:
            break
        body += chunk
        if len(body) > max_bytes:
            raise TransportError(f"response exceeds {max_bytes} bytes", retryable=False)
        sink.write(chunk)
    end = getattr(sink, "end", None)
    if end is not None:
        end()
    return HttpResponse(status, headers, bytes(body), url, streamed=True)


class RedactingSink:
    """A sink that replaces a secret before it is relayed, holding back only a tail that is
    a beginning of the secret (as the platform does), so other bytes are never delayed."""

    def __init__(self, inner: Any, secret: str) -> None:
        self.inner, self.secret, self.buf = inner, secret.encode(), b""

    def head(self, status: int, headers: dict[str, str]) -> None:
        self.inner.head(status, headers)

    def write(self, data: bytes) -> None:
        buf = (self.buf + data).replace(self.secret, b"[redacted]")
        # hold back only the longest tail that is still the start of the secret; everything
        # before it can no longer become the secret, so it goes out now
        keep = next((n for n in range(min(len(self.secret) - 1, len(buf)), 0, -1) if buf.endswith(self.secret[:n])), 0)
        out, self.buf = buf[:len(buf) - keep], buf[len(buf) - keep:]
        if out:
            self.inner.write(out)

    def end(self) -> None:
        if self.buf:
            self.inner.write(self.buf.replace(self.secret, b"[redacted]"))
            self.buf = b""
        end = getattr(self.inner, "end", None)
        if end is not None:
            end()


def urllib_send(out: Outgoing, cancel: threading.Event | None = None) -> HttpResponse:
    host = urlparse(out.url).hostname or ""
    opener, abort = _build_opener(cancel, out.proxy, is_loopback(host), out.follow_redirects)
    watcher_stop = threading.Event()
    if cancel is not None:
        def _watch() -> None:
            while not watcher_stop.is_set():
                if cancel.wait(0.2):
                    abort()
                    return

        threading.Thread(target=_watch, daemon=True).start()
    req = urllib.request.Request(out.url, data=out.body, headers=out.headers, method=out.method)
    try:
        try:
            resp = opener.open(req, timeout=out.timeout)
            status = resp.status
        except urllib.error.HTTPError as exc:
            resp = exc
            status = exc.code
        headers = {k.lower(): v for k, v in (resp.headers.items() if resp.headers else [])}
        try:
            if out.sink is not None and out.stream_to is None and 200 <= status < 300:
                return relay(resp, status, headers, out.sink, out.max_bytes, out.url)
            if out.stream_to is not None and 200 <= status < 300:
                total = 0
                tmp = Path(str(out.stream_to) + ".part")
                tmp.parent.mkdir(parents=True, exist_ok=True)
                with tmp.open("wb") as f:
                    while True:
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > out.max_bytes:
                            raise TransportError(f"download exceeds {out.max_bytes} bytes", retryable=False)
                        f.write(chunk)
                tmp.replace(out.stream_to)
                return HttpResponse(status, headers, b"", out.url, Path(out.stream_to))
            body = resp.read(out.max_bytes + 1)
            if len(body) > out.max_bytes:
                raise TransportError(f"response exceeds {out.max_bytes} bytes", retryable=False)
            return HttpResponse(status, headers, body, out.url)
        finally:
            try:
                resp.close()
            except Exception:
                pass
    except (InterruptedError, OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        if cancel is not None and cancel.is_set():
            raise Cancelled("request cancelled") from None
        if isinstance(exc, TransportError):
            raise
        raise TransportError(f"network error talking to {host}: {exc.__class__.__name__}: {exc}") from None
    finally:
        watcher_stop.set()


# ---------------------------------------------------------------------------
# Replay (fixtures)
# ---------------------------------------------------------------------------
class ReplaySender:
    """
    Serve recorded responses. Each route: {"method": "GET", "url": "...", "status": 200,
    "headers": {...}, "json": {...} | "body_file": "x.glb" | "text": "..."}.
    ``url`` may end with ``*`` for prefix matching. Routes may be sequences to
    simulate polling (a list under "responses", consumed in order, last repeats).
    Unmatched requests raise, so a test can never fall through to the network.
    """

    def __init__(self, routes: list[dict[str, Any]], base_dir: Path | None = None) -> None:
        self.routes = routes
        self.base_dir = Path(base_dir) if base_dir else None
        self.calls: list[Outgoing] = []
        self._cursor: dict[int, int] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_file(cls, path: Path) -> "ReplaySender":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(data["routes"], base_dir=Path(path).parent)

    def _match(self, out: Outgoing) -> tuple[int, dict[str, Any]]:
        for idx, r in enumerate(self.routes):
            if r.get("method", "GET").upper() != out.method.upper():
                continue
            pat = r["url"]
            if pat.endswith("*") and out.url.startswith(pat[:-1]) or pat == out.url:
                return idx, r
        raise TransportError(f"replay: no fixture for {out.method} {out.url}", retryable=False)

    def __call__(self, out: Outgoing, cancel: threading.Event | None = None) -> HttpResponse:
        if cancel is not None and cancel.is_set():
            raise Cancelled("request cancelled")
        with self._lock:
            self.calls.append(out)
            idx, route = self._match(out)
            seq = route.get("responses")
            if seq:
                pos = self._cursor.get(idx, 0)
                self._cursor[idx] = pos + 1
                spec = seq[min(pos, len(seq) - 1)]
            else:
                spec = route
        if spec.get("raise") == "network":
            raise TransportError("replay: simulated network failure")
        status = int(spec.get("status", 200))
        headers = {k.lower(): v for k, v in (spec.get("headers") or {}).items()}
        if "json" in spec:
            body = json.dumps(spec["json"]).encode("utf-8")
            headers.setdefault("content-type", "application/json")
        elif "body_file" in spec:
            assert self.base_dir is not None, "body_file needs base_dir"
            body = (self.base_dir / spec["body_file"]).read_bytes()
        elif "body_bytes" in spec:
            body = spec["body_bytes"]
        else:
            body = str(spec.get("text", "")).encode("utf-8")
        if out.stream_to is not None and 200 <= status < 300:
            write_bytes_atomic(Path(out.stream_to), body)
            return HttpResponse(status, headers, b"", out.url, Path(out.stream_to))
        return HttpResponse(status, headers, body, out.url)

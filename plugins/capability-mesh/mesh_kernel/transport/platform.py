"""
Platform transport: secrets stay in the host's vault, traffic leaves through the
credential's egress node. Implements the plugin platform contract v1
(Cage docs/plugins.md, "密钥与节点出口"):

  * detection     PLUGIN_PLATFORM_TOKEN / _URL / _SOCKET, then GET /v1/capabilities
  * inject-send   POST /v1/http with X-Plugin-Request (base64url JSON) and the raw
                  body; upstream answers carry X-Plugin-Upstream: 1, platform
                  errors carry X-Plugin-Error: <code>
  * secrets       POST /v1/secrets/request opens the host's own entry window; the
                  value never reaches this process (except an approved release)
  * egress        PUT /v1/credentials/{id}/node, GET /v1/nodes, SSE /v1/events
  * namespaces    POST /v1/credentials/{id}/netns returns an exec prefix; CLI runs
                  and key-less downloads for node-bound credentials run under it

Requests that carry no secret and whose credential follows the environment
egress are sent directly from this process.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..credentials import Credential
from ..errors import (
    ApprovalRequired,
    AuthFailed,
    Cancelled,
    EgressUnavailable,
    HostNotAllowed,
    InvalidRequest,
    MeshError,
    NotSupported,
    SecretMissing,
    TransportError,
)
from .base import AuthSpec, CliLaunch, EgressStatus, HttpRequest, HttpResponse, Transport
from .sender import relay, Outgoing, Sender, urllib_send
from ..util import child_env, store_stream

PLATFORM_HOST = "platform.invalid"
#: request field for a recipe sent inline to /v1/oauth/login (extra_hosts feature)
INLINE_RECIPE_FIELD = "inline_recipe"  # contract §4.10


class PlatformError(MeshError):
    def __init__(self, code: str, message: str, status: int = 0) -> None:
        super().__init__(message, platform_code=code, status=status)
        self.code = code
        self.status = status


_EGRESS_CODES = {"node_offline", "node_not_approved", "node_not_found", "egress_closed", "netns_failed"}
_TRANSIENT_CODES = {"upstream_unreachable", "upstream_timeout", "internal", "busy", "unauthorized"}


def map_platform_error(code: str, message: str, status: int = 0, credential: str = "") -> MeshError:
    if code in _EGRESS_CODES:
        return EgressUnavailable(message or code, platform_code=code, credential=credential)
    if code == "relogin_required":  # contract §4.9: host-side OAuth needs the user to sign in again
        return AuthFailed(message or "sign-in expired; sign in again in the host", platform_code=code, credential=credential)
    if code == "vault_locked":
        return SecretMissing(message or "vault is locked", platform_code=code, credential=credential)
    if code == "not_found":
        return SecretMissing(message or "credential not found in vault", platform_code=code, credential=credential)
    if code in ("host_not_allowed", "url_not_allowed"):
        return HostNotAllowed(message or code, platform_code=code, credential=credential)
    if code in _TRANSIENT_CODES:
        return TransportError(message or code, platform_code=code)
    if code in ("too_large", "bad_request"):
        return InvalidRequest(message or code, platform_code=code)
    if code == "not_supported":
        return NotSupported(message or code, platform_code=code)
    if code in ("user_cancelled", "user_denied", "approval_timeout"):
        return ApprovalRequired(message or code, platform_code=code)
    return PlatformError(code or "internal", message or "platform error", status)


def b64url(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def auth_to_inject(auth: AuthSpec | None) -> dict[str, str] | None:
    """Translate the adapter's AuthSpec to the vault's fixed inject rule."""
    if auth is None:
        return None
    if auth.location == "header":
        prefix, sep, rest = auth.template.partition("{secret}")
        if not sep or rest:
            raise InvalidRequest("header auth template must end with {secret}")
        rule = {"type": "header", "name": auth.name}
        if prefix:
            rule["prefix"] = prefix
        return rule
    if auth.location == "query":
        return {"type": "query", "name": auth.name}
    if auth.location == "body":
        return {"type": "json", "field": auth.name}
    raise InvalidRequest(f"auth location {auth.location!r} has no vault inject rule")


# ---------------------------------------------------------------------------
# HTTP client to the platform API (unix socket or loopback TCP)
# ---------------------------------------------------------------------------
class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__(PLATFORM_HOST, timeout=timeout)
        self._path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


class PlatformClient:
    def __init__(self, token: str, url: str = "", socket_path: str = "") -> None:
        if not token:
            raise ValueError("platform token is required")
        self.token = token
        self.url = (url or f"http://{PLATFORM_HOST}").rstrip("/")
        self.socket_path = socket_path

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "PlatformClient | None":
        e = os.environ if env is None else env
        tok = (e.get("PLUGIN_PLATFORM_TOKEN") or "").strip()
        if not tok:
            return None
        return cls(tok, e.get("PLUGIN_PLATFORM_URL", ""), e.get("PLUGIN_PLATFORM_SOCKET", ""))

    def _conn(self, timeout: float) -> http.client.HTTPConnection:
        if self.socket_path:
            return _UnixConnection(self.socket_path, timeout)
        p = urlparse(self.url)
        return http.client.HTTPConnection(p.hostname or "127.0.0.1", p.port or 80, timeout=timeout)

    def open(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        cancel: threading.Event | None = None,
    ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        conn = self._conn(timeout)
        h = {"Authorization": f"Bearer {self.token}", "Host": PLATFORM_HOST if self.socket_path else (urlparse(self.url).netloc)}
        h.update(headers or {})
        if body is not None:
            h.setdefault("Content-Length", str(len(body)))
        stop = threading.Event()
        if cancel is not None:
            def _watch() -> None:
                while not stop.is_set():
                    if cancel.wait(0.2):
                        try:
                            if conn.sock is not None:
                                conn.sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        conn.close()
                        return
            threading.Thread(target=_watch, daemon=True).start()
        try:
            conn.request(method, path, body=body, headers=h)
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            stop.set()
            conn.close()
            if cancel is not None and cancel.is_set():
                raise Cancelled("request cancelled") from None
            raise TransportError(f"platform API unreachable: {exc}") from None
        resp._mesh_stop = stop  # type: ignore[attr-defined]
        return conn, resp

    def call(self, method: str, path: str, obj: Any = None, timeout: float = 30.0) -> Any:
        body = json.dumps(obj).encode("utf-8") if obj is not None else None
        headers = {"Content-Type": "application/json", "Accept": "application/json"} if body is not None else {"Accept": "application/json"}
        conn, resp = self.open(method, path, body, headers, timeout)
        try:
            raw = resp.read()
        finally:
            resp._mesh_stop.set()  # type: ignore[attr-defined]
            conn.close()
        data: Any = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                data = None
        if resp.status >= 400:
            err = (data or {}).get("error") if isinstance(data, dict) else None
            code = (err or {}).get("code") or resp.getheader("X-Plugin-Error") or "internal"
            raise map_platform_error(code, (err or {}).get("message", ""), resp.status)
        return data


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------
class PlatformTransport(Transport):
    name = "platform"

    def __init__(self, client: PlatformClient, local_sender: Sender | None = None, plugin: str = "agent-mesh") -> None:
        self.client = client
        self.local_sender: Sender = local_sender or urllib_send
        self.plugin = plugin
        self._caps: dict[str, Any] | None = None
        self._nodes: dict[str, dict[str, Any]] = {}
        self._nodes_at = 0.0
        self._netns: dict[str, dict[str, Any]] = {}
        self._locked = False
        self._lock = threading.Lock()
        self._events_thread: threading.Thread | None = None
        self.on_event: Callable[[str, dict[str, Any]], None] | None = None

    # ---- discovery ----
    def capabilities(self, refresh: bool = False) -> dict[str, Any]:
        if self._caps is None or refresh:
            self._caps = self.client.call("GET", "/v1/capabilities") or {}
        return self._caps

    def has(self, feature: str) -> bool:
        try:
            return feature in (self.capabilities().get("features") or [])
        except MeshError:
            return False

    # ---- HTTP ----
    def request(
        self,
        req: HttpRequest,
        credential: Credential | None = None,
        cancel: threading.Event | None = None,
    ) -> HttpResponse:
        if req.auth is not None:
            if credential is None:
                raise SecretMissing("request needs a credential for its secret")
            return self._inject_send(req, credential, cancel)
        node = self._node_of(credential)
        out = Outgoing(req.method, req.url, dict(req.headers), req.body, req.timeout, None, req.stream_to, req.max_bytes, follow_redirects=True,
                       stream_dir_fd=req.stream_dir_fd, sink=req.sink)
        out.headers.setdefault("User-Agent", "agent-mesh-kernel")
        if not node:
            return self.local_sender(out, cancel)
        assert credential is not None
        prefix = self._netns_prefix(credential)
        if not prefix:
            return self.local_sender(out, cancel)
        return self._fetch_in_namespace(prefix, out, cancel)

    def _inject_send(self, req: HttpRequest, credential: Credential, cancel: threading.Event | None) -> HttpResponse:
        if self._locked:
            raise SecretMissing("vault is locked", platform_code="vault_locked", credential=credential.id)
        envelope = {
            "credential": credential.id,
            "method": req.method,
            "url": req.url,
            "headers": {k: str(v) for k, v in req.headers.items()},
            "timeout": max(1, int(req.timeout)),
        }
        conn, resp = self.client.open(
            "POST",
            "/v1/http",
            body=req.body or b"",
            headers={"X-Plugin-Request": b64url(envelope), "Content-Type": "application/octet-stream"},
            timeout=req.timeout + 15,
            cancel=cancel,
        )
        try:
            headers = {k.lower(): v for k, v in resp.getheaders()}
            if headers.get("x-plugin-upstream") != "1":
                raw = resp.read()
                code = headers.get("x-plugin-error") or "internal"
                msg = ""
                try:
                    msg = (json.loads(raw.decode("utf-8")).get("error") or {}).get("message", "")
                except (ValueError, AttributeError):
                    pass
                err = map_platform_error(code, msg, resp.status, credential.id)
                if code == "vault_locked":
                    self._locked = True
                raise err
            self._locked = False
            if req.sink is not None and req.stream_to is None and 200 <= resp.status < 300:
                return relay(resp, resp.status, headers, req.sink, req.max_bytes, req.url)  # already redacted by the host
            if req.stream_to is not None and 200 <= resp.status < 300:
                target = Path(req.stream_to)
                st = store_stream(target, iter(lambda: resp.read(1 << 16), b""), dir_fd=req.stream_dir_fd, max_bytes=req.max_bytes,
                                  too_big=lambda: TransportError("download too large", retryable=False))
                return HttpResponse(resp.status, headers, b"", req.url, target, stat=st)
            body = resp.read(req.max_bytes + 1)
            if len(body) > req.max_bytes:
                raise TransportError("response too large", retryable=False)
            return HttpResponse(resp.status, headers, body, req.url)
        except (OSError, http.client.HTTPException) as exc:
            if cancel is not None and cancel.is_set():
                raise Cancelled("request cancelled") from None
            raise TransportError(f"platform stream failed: {exc}") from None
        finally:
            resp._mesh_stop.set()  # type: ignore[attr-defined]
            conn.close()

    def _fetch_in_namespace(self, prefix: list[str], out: Outgoing, cancel: threading.Event | None) -> HttpResponse:
        helper = Path(__file__).with_name("netns_fetch.py")
        job = {
            "method": out.method,
            "url": out.url,
            "headers": out.headers,
            "body_b64": base64.b64encode(out.body).decode("ascii") if out.body else "",
            "timeout": out.timeout,
            # the helper may run as another user inside the namespace: it never writes files; a
            # download comes back on its stdout and is stored here, under the checked folder
            "stream_stdout": out.stream_to is not None,
            "max_bytes": out.max_bytes,
        }
        proc = subprocess.Popen(
            list(prefix) + [sys.executable, str(helper)],
            env=child_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if cancel is not None:
            def _watch() -> None:
                while proc.poll() is None:
                    if cancel.wait(0.2):
                        proc.kill()
                        return
            threading.Thread(target=_watch, daemon=True).start()
        if out.stream_to is not None:
            return self._namespace_download(proc, job, out, cancel)
        stdout, stderr = proc.communicate(json.dumps(job).encode("utf-8"), timeout=out.timeout + 30)
        if cancel is not None and cancel.is_set():
            raise Cancelled("request cancelled")
        try:
            res = json.loads(stdout.decode("utf-8").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise TransportError(f"namespace fetch failed: {stderr.decode('utf-8', 'replace')[-300:]}") from None
        if res.get("error"):
            raise TransportError(f"namespace fetch failed: {res['error']}")
        body = base64.b64decode(res.get("body_b64") or "")
        return HttpResponse(int(res["status"]), res.get("headers") or {}, body, out.url)

    @staticmethod
    def _namespace_download(proc: Any, job: dict[str, Any], out: Outgoing, cancel: threading.Event | None) -> HttpResponse:
        """The helper prints one JSON head line, then (for a 2xx) the raw body."""
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        err = bytearray()
        threading.Thread(target=lambda: err.extend(proc.stderr.read()), daemon=True).start()
        timer = threading.Timer(out.timeout + 30, proc.kill)
        timer.start()
        try:
            proc.stdin.write(json.dumps(job).encode("utf-8"))
            proc.stdin.close()
            line = proc.stdout.readline(1 << 20)
            try:
                head = json.loads(line.decode("utf-8"))
            except ValueError:
                raise TransportError(f"namespace fetch failed: {err.decode('utf-8', 'replace')[-300:]}") from None
            if head.get("error"):
                raise TransportError(f"namespace fetch failed: {head['error']}")
            status, headers = int(head["status"]), head.get("headers") or {}
            if not head.get("stream"):
                return HttpResponse(status, headers, base64.b64decode(head.get("body_b64") or ""), out.url)
            assert out.stream_to is not None

            def body() -> Any:
                while True:
                    chunk = proc.stdout.read(1 << 16)
                    if not chunk:
                        break
                    yield chunk
                # checked before the file is renamed into place: a cut-off body is never kept
                if cancel is not None and cancel.is_set():
                    raise Cancelled("request cancelled")
                if proc.wait() != 0:
                    raise TransportError("namespace fetch was cut off")

            st = store_stream(Path(out.stream_to), body(), dir_fd=out.stream_dir_fd,
                              max_bytes=out.max_bytes, too_big=lambda: TransportError("download too large", retryable=False))
            return HttpResponse(status, headers, b"", out.url, Path(out.stream_to), stat=st)
        finally:
            timer.cancel()
            if proc.poll() is None:
                proc.kill()

    # ---- secrets ----
    def _remote(self, credential: Credential) -> dict[str, Any] | None:
        try:
            return self.client.call("GET", f"/v1/credentials/{credential.id}")
        except SecretMissing:
            return None

    def secret_status(self, credential: Credential) -> dict[str, Any]:
        rec = self._remote(credential)
        if not rec:
            return {"set": False, "store": "platform-vault"}
        return {
            "set": rec.get("kind") in ("secret", "oauth"),
            "relogin": bool(rec.get("relogin")),
            "expires": rec.get("expires"),
            "store": "platform-vault",
            "masked": rec.get("masked", ""),
            "hosts": rec.get("hosts") or [],
            "node_state": rec.get("node_state", ""),
            "released": bool(rec.get("released")),
            "extra_hosts": rec.get("extra_hosts") or [],
            "ever_released": bool(rec.get("ever_released")),
        }

    def secret_put(self, credential: Credential, value: str) -> dict[str, Any]:
        return {
            "ok": False,
            "action": "secret_request",
            "message": "Secrets are entered in the host's own key window, not passed through the plugin.",
        }

    def secret_request(self, credential: Credential, auth: AuthSpec | None, hosts: list[str], hint: str = "",
                       console_url: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"id": credential.id, "label": (credential.label or credential.id)[:80]}
        if console_url:
            body["console_url"] = console_url  # where the user revokes it at the vendor
        if hint:
            body["hint"] = hint[:300]
        existing = self._remote(credential)
        if not existing or existing.get("kind") != "secret":
            inject = auth_to_inject(auth)
            if inject is None or not hosts:
                raise InvalidRequest("a new vault secret needs an inject rule and allowed hosts")
            body["hosts"] = hosts[:16]
            body["inject"] = inject
            node = self._node_of(credential)
            if node:
                body["node"] = node
        res = self.client.call("POST", "/v1/secrets/request", body, timeout=11 * 60)
        return {"ok": True, **(res or {})}

    def oauth_login(self, credential: Credential, recipe: str, hosts: list[str], inject: dict[str, str] | None = None,
                    inline_recipe: dict[str, Any] | None = None, console_url: str = "") -> dict[str, Any]:
        """Contract §4.9: sign-in, token exchange and refresh all on the host. With the
        ``extra_hosts`` feature a recipe the manifest does not carry is sent inline."""
        body: dict[str, Any] = {"recipe": recipe, "id": credential.id, "label": (credential.label or credential.id)[:80]}
        if inline_recipe is not None:
            body[INLINE_RECIPE_FIELD] = inline_recipe
            body["recipe"] = inline_recipe["id"]  # must equal inline_recipe.id
        if console_url:
            body["console_url"] = console_url
        existing = self._remote(credential)
        if not existing:
            body["hosts"] = hosts[:16]
            if inject:
                body["inject"] = inject
            node = self._node_of(credential)
            if node:
                body["node"] = node
        res = self.client.call("POST", "/v1/oauth/login", body, timeout=13 * 60)
        return {"ok": True, **(res or {})}

    def open_browser(self, credential: Credential, url: str) -> dict[str, Any]:
        """Contract §4.11: open the URL in the credential's own environment browser
        profile, in its namespace. May wait for the user to allow an undeclared host."""
        if not self.has("browser"):
            raise NotSupported("this host app has no environment browser")
        res = self.client.call("POST", f"/v1/credentials/{credential.id}/browser", {"url": url}, timeout=150) or {}
        return {"opened": bool(res.get("opened"))}

    def secret_delete(self, credential: Credential) -> None:
        try:
            self.client.call("DELETE", f"/v1/credentials/{credential.id}")
        except SecretMissing:
            pass

    # ---- egress ----
    @staticmethod
    def _node_of(credential: Credential | None) -> str:
        if credential is None:
            return ""
        eg = credential.egress or {}
        if eg.get("mode") == "node":
            return str(eg.get("node") or "")
        return ""

    def sync_credential(self, credential: Credential) -> dict[str, Any]:
        mode = (credential.egress or {}).get("mode", "env")
        if mode == "proxy":
            return {"ok": False, "detail": "proxy egress is not used on the platform transport; pick a node instead"}
        node = self._node_of(credential)
        rec = self._remote(credential)
        if rec is None:
            if not node and credential.needs_secret:
                return {"ok": True, "pending": "secret"}  # secrets/request will create it with the node
            if not credential.needs_secret:
                rec = self.client.call("PUT", f"/v1/credentials/{credential.id}", {"label": (credential.label or credential.id)[:80]})
            else:
                return {"ok": True, "pending": "secret"}
        if (rec or {}).get("node", "") != node:
            rec = self.client.call("PUT", f"/v1/credentials/{credential.id}/node", {"node": node}, timeout=150)
        with self._lock:
            self._netns.pop(credential.id, None)
        return {"ok": True, "node_state": (rec or {}).get("node_state", "")}

    def forget_credential(self, credential: Credential) -> None:
        self.secret_delete(credential)

    def egress_nodes(self, check: bool = False) -> list[dict[str, Any]]:
        if not self.has("nodes"):
            return []
        data = self.client.call("GET", "/v1/nodes" + ("?check=1" if check else ""), timeout=20 if check else 10) or {}
        nodes = data.get("nodes") or []
        with self._lock:
            self._nodes = {n["id"]: dict(n) for n in nodes if isinstance(n, dict) and n.get("id")}
            self._nodes_at = time.time()
        return nodes

    def egress_status(self, credential: Credential | None) -> EgressStatus:
        mode = ((credential.egress if credential else None) or {}).get("mode", "env")
        if mode == "proxy":
            return EgressStatus(False, mode, "", "proxy egress is not available on the platform transport")
        node = self._node_of(credential)
        if not node:
            return EgressStatus(True, "env")
        with self._lock:
            stale = time.time() - self._nodes_at > 30 and self._events_thread is None
        if stale:
            try:
                self.egress_nodes()
            except MeshError as exc:
                return EgressStatus(False, "node", node, f"node list unavailable: {exc}")
        with self._lock:
            info = self._nodes.get(node)
        if info is None:
            return EgressStatus(False, "node", node, "node not found")
        if not info.get("online", False):
            return EgressStatus(False, "node", node, f"node {info.get('name') or node} is offline")
        return EgressStatus(True, "node", node, str(info.get("name") or ""))

    def _netns_prefix(self, credential: Credential) -> list[str]:
        with self._lock:
            cached = self._netns.get(credential.id)
        if cached is None:
            if not self.has("netns"):
                raise EgressUnavailable(
                    "this credential is bound to a node but the platform cannot run programs through nodes here",
                    credential=credential.id,
                )
            cached = self.client.call("POST", f"/v1/credentials/{credential.id}/netns", {}) or {}
            with self._lock:
                self._netns[credential.id] = cached
        return list(cached.get("exec") or []) if cached.get("mode") == "node" else []

    # ---- subscription CLIs ----
    def prepare_cli(
        self,
        credential: Credential,
        argv: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> CliLaunch:
        e = child_env() if env is None else dict(env)
        for k in ("PLUGIN_PLATFORM_TOKEN", "PLUGIN_PLATFORM_URL", "PLUGIN_PLATFORM_SOCKET"):
            e.pop(k, None)  # child CLIs never get the platform token
        prefix = self._netns_prefix(credential) if self._node_of(credential) else []
        cleanup: Callable[[], None] = lambda: None  # noqa: E731
        spec = credential.cli or {}
        if credential.kind == "subscription" and credential.mode == "release" and (spec.get("env") or spec.get("file")):
            if not self.has("release"):
                raise SecretMissing("the platform does not allow releasing tokens to this plugin", credential=credential.id)
            res = self.client.call("POST", f"/v1/secrets/{credential.id}/release", {}, timeout=150) or {}
            value = str(res.get("value") or "")
            if not value:
                raise SecretMissing(f"credential {credential.id!r} released no value", credential=credential.id)
            if spec.get("env"):
                e[str(spec["env"])] = value
            if spec.get("file"):
                tmp = Path(tempfile.mkdtemp(prefix="mesh-cli-"))
                os.chmod(tmp, 0o700)
                target = tmp / str(spec["file"])
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(target), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(value)
                e[str(spec.get("dir_env") or "MESH_CLI_HOME")] = str(tmp)

                def cleanup() -> None:
                    import shutil

                    shutil.rmtree(tmp, ignore_errors=True)

        return CliLaunch(argv=list(prefix) + list(argv), env=e, cwd=cwd, cleanup=cleanup)

    # ---- events ----
    def start_events(self) -> None:
        if self._events_thread is not None or not self.has("events"):
            return
        t = threading.Thread(target=self._events_loop, name="mesh-platform-events", daemon=True)
        self._events_thread = t
        t.start()

    def _events_loop(self) -> None:
        while True:
            try:
                conn, resp = self.client.open("GET", "/v1/events", headers={"Accept": "text/event-stream"}, timeout=60)
                try:
                    self.handle_sse_lines(iter(resp.readline, b""))
                finally:
                    conn.close()
            except Exception:
                pass
            time.sleep(5)

    def handle_sse_lines(self, lines) -> None:
        event, data = "message", []
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r\n") if isinstance(raw, bytes) else raw.rstrip("\r\n")
            if not line:
                if data:
                    try:
                        self.apply_event(event, json.loads("\n".join(data)))
                    except ValueError:
                        pass
                event, data = "message", []
                continue
            if line.startswith(":"):
                continue
            key, _, val = line.partition(":")
            val = val[1:] if val.startswith(" ") else val
            if key == "event":
                event = val
            elif key == "data":
                data.append(val)

    def apply_event(self, event: str, data: dict[str, Any]) -> None:
        with self._lock:
            if event == "node" and data.get("node"):
                rec = self._nodes.setdefault(str(data["node"]), {"id": data["node"]})
                rec["online"] = bool(data.get("online"))
                self._nodes_at = time.time()
            elif event == "credential":
                cid = str(data.get("handle") or "").split("/", 1)[-1]
                self._netns.pop(cid, None)
            elif event == "lock":
                self._locked = bool(data.get("locked"))
        if self.on_event:
            try:
                self.on_event(event, data)
            except Exception:
                pass

    def describe(self) -> dict[str, Any]:
        try:
            caps = self.capabilities()
        except MeshError as exc:
            caps = {"error": str(exc)}
        return {"name": self.name, "capabilities": caps, "egress_modes": ["env", "node"]}

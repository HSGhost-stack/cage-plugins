"""
Standalone transport: everything runs in this process.

  * secrets from the OS keyring / encrypted file (secretstore.py),
  * egress: ``env`` (system proxy settings) or a per-credential ``proxy`` URL;
    named egress ``node``s need the platform transport and report unavailable,
  * subscription CLIs get their token through an env var or a private file and
    the credential's proxy through HTTPS_PROXY/HTTP_PROXY.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from ..credentials import Credential
from ..errors import EgressUnavailable, HostNotAllowed, InvalidRequest, SecretMissing
from ..util import child_env, redact
from .base import CliLaunch, EgressStatus, HttpRequest, HttpResponse, Transport
from .sender import RedactingSink, Outgoing, Sender, urllib_send
from .secretstore import SecretBackend, describe_backend, select_backend


def split_hostport(s: str, default_port: int = 443) -> tuple[str, int]:
    s = str(s or "").strip().lower()
    if s.count(":") == 1:
        h, _, p = s.partition(":")
        return h, int(p) if p.isdigit() else -1
    return s, default_port


def wildcard_match(host: str, pattern: str) -> bool:
    """Host name match with the platform's rules (ports ignored here):
    ``*.example.com`` is exactly one label, ``**.example.com`` any depth, neither matches
    ``example.com`` itself."""
    h, p = split_hostport(host)[0], split_hostport(pattern)[0]
    if p.startswith("**."):
        return h.endswith("." + p[3:]) and len(h) > len(p) - 2
    if p.startswith("*."):
        rest = p[2:]
        return h.endswith("." + rest) and "." not in h[: -len(rest) - 1] and len(h) > len(rest) + 1
    return h == p


def host_matches(host: str, patterns: list[str], port: int = 443) -> bool:
    """Does ``host`` on ``port`` match one of ``patterns`` ([*.|**.]name[:port], port defaults to 443)?"""
    h = split_hostport(host)[0]
    for pat in patterns or []:
        ph, pp = split_hostport(str(pat))
        if pp == port and wildcard_match(h, ph):
            return True
    return False


def apply_auth(req: HttpRequest, secret: str) -> tuple[str, dict[str, str], bytes | None]:
    """Return (url, headers, body) with the secret placed per req.auth."""
    url, headers, body = req.url, dict(req.headers), req.body
    auth = req.auth
    if auth is None:
        return url, headers, body
    value = auth.template.replace("{secret}", secret)
    if auth.location == "header":
        headers[auth.name] = value
    elif auth.location == "query":
        p = urlparse(url)
        q = parse_qsl(p.query, keep_blank_values=True) + [(auth.name, value)]
        url = urlunparse(p._replace(query=urlencode(q)))
    elif auth.location == "body":
        obj = json.loads(body or b"{}")
        if not isinstance(obj, dict):
            raise InvalidRequest("body auth needs a JSON object body")
        obj[auth.name] = value
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    else:
        raise InvalidRequest(f"unknown auth location {auth.location!r}")
    return url, headers, body


class StandaloneTransport(Transport):
    name = "standalone"

    def __init__(
        self,
        state_dir: Path,
        secrets: SecretBackend | None = None,
        sender: Sender | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.secrets = secrets or select_backend(self.state_dir)
        self.sender: Sender = sender or urllib_send
        #: OAuthManager for subscriptions signed in here (refresh before expiry / once after 401)
        self.oauth: Any = None

    # ---- HTTP ----
    def _proxy_for(self, credential: Credential | None) -> str | None:
        if credential is None:
            return None
        eg = credential.egress or {}
        mode = eg.get("mode", "env")
        if mode == "env":
            return None
        if mode == "proxy":
            return str(eg.get("url"))
        raise EgressUnavailable(
            f"egress node {eg.get('node')!r} is not reachable from the standalone transport",
            credential=credential.id,
        )

    def request(
        self,
        req: HttpRequest,
        credential: Credential | None = None,
        cancel: threading.Event | None = None,
    ) -> HttpResponse:
        proxy = self._proxy_for(credential)
        url, headers, body = req.url, dict(req.headers), req.body
        oauth = self.oauth if (req.auth is not None and credential is not None and self.oauth and self.oauth.info(credential.id)) else None
        if oauth and oauth.needs_refresh(credential):
            oauth.refresh(credential, self.secrets)
        resp = self._send_once(req, credential, proxy, cancel)
        if oauth and resp.status == 401:
            oauth.refresh(credential, self.secrets)  # once, as the platform does
            resp = self._send_once(req, credential, proxy, cancel)
        return resp

    def _send_once(self, req: HttpRequest, credential: Credential | None, proxy: str | None, cancel: threading.Event | None) -> HttpResponse:
        url, headers, body = req.url, dict(req.headers), req.body
        secret = None
        if req.auth is not None:
            if credential is None:
                raise SecretMissing("request needs a credential for its secret")
            parsed = urlparse(req.url)
            if parsed.scheme != "https" and not (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1"):
                raise HostNotAllowed("a secret is only sent over https", credential=credential.id)
            try:
                port = parsed.port or (443 if parsed.scheme == "https" else 80)
            except ValueError:
                raise HostNotAllowed("bad port in URL", credential=credential.id) from None
            if not host_matches(parsed.hostname or "", credential.hosts, port):
                raise HostNotAllowed(f"credential {credential.id!r} may not send its secret to {parsed.hostname!r}", credential=credential.id)
            secret = self.secrets.get(credential.secret_ref) if credential.secret_ref else None
            if not secret:
                raise SecretMissing(f"credential {credential.id!r} has no secret set", credential=credential.id)
            url, headers, body = apply_auth(req, secret)
        headers.setdefault("User-Agent", "agent-mesh-kernel")
        out = Outgoing(
            method=req.method,
            url=url,
            headers=headers,
            body=body,
            timeout=req.timeout,
            proxy=proxy,
            stream_to=req.stream_to,
            stream_dir_fd=req.stream_dir_fd,
            max_bytes=req.max_bytes,
            follow_redirects=req.auth is None,
            sink=(RedactingSink(req.sink, secret) if (secret and req.sink is not None) else req.sink),
        )
        resp = self.sender(out, cancel)
        if secret and resp.body and secret.encode() in resp.body:
            # as the platform does: a secret echoed back never reaches logs or job records
            resp.body = redact(resp.body.decode("utf-8", "replace"), [secret]).encode("utf-8")
        return resp

    # ---- secrets ----
    def secret_status(self, credential: Credential) -> dict[str, Any]:
        has = bool(credential.secret_ref and self.secrets.get(credential.secret_ref))
        return {"set": has, **describe_backend(self.secrets)}

    def secret_put(self, credential: Credential, value: str) -> dict[str, Any]:
        v = (value or "").strip()
        if not v:
            raise InvalidRequest("secret value is empty")
        self.secrets.put(credential.secret_ref, v)
        return {"ok": True, **describe_backend(self.secrets)}

    def secret_delete(self, credential: Credential) -> None:
        if credential.secret_ref:
            self.secrets.delete(credential.secret_ref)

    # ---- egress ----
    def egress_status(self, credential: Credential | None) -> EgressStatus:
        eg = (credential.egress if credential else None) or {"mode": "env"}
        mode = eg.get("mode", "env")
        if mode == "node":
            return EgressStatus(False, mode, str(eg.get("node") or ""), "egress nodes need the platform transport")
        return EgressStatus(True, mode)

    # ---- subscription CLIs ----
    def prepare_cli(
        self,
        credential: Credential,
        argv: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> CliLaunch:
        e = child_env() if env is None else dict(env)
        proxy = self._proxy_for(credential)
        if proxy:
            for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
                e[k] = proxy
        cleanup = lambda: None  # noqa: E731
        spec = credential.cli or {}
        if credential.kind == "subscription" and credential.mode == "release" and (spec.get("env") or spec.get("file")):
            secret = self.secrets.get(credential.secret_ref) if credential.secret_ref else None
            if not secret:
                raise SecretMissing(f"credential {credential.id!r} has no login token set", credential=credential.id)
            if spec.get("env"):
                e[str(spec["env"])] = secret
            if spec.get("file"):
                tmp = Path(tempfile.mkdtemp(prefix="mesh-cli-"))
                os.chmod(tmp, 0o700)
                target = tmp / str(spec["file"])
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(target), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(secret)
                e[str(spec.get("dir_env") or "MESH_CLI_HOME")] = str(tmp)
                cleanup = lambda: shutil.rmtree(tmp, ignore_errors=True)  # noqa: E731
        return CliLaunch(argv=list(argv), env=e, cwd=cwd, cleanup=cleanup)

    def describe(self) -> dict[str, Any]:
        return {"name": self.name, "secrets": describe_backend(self.secrets), "egress_modes": ["env", "proxy"]}

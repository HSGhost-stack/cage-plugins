"""
The transport interface: the ONLY way kernel code reaches the network, secrets
and credentialed subprocesses.

Adapters build *key-less* requests and say where the secret goes (``AuthSpec``).
The transport fills it in:

  * standalone – reads the value from the OS keyring / encrypted file and sends
    the request itself (optionally through a per-credential proxy);
  * platform   – hands the key-less request plus the credential's handle and
    egress node to the host broker, which injects the secret and sends it. The
    secret never enters this process.
"""

from __future__ import annotations

import json
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..credentials import Credential


@dataclass(frozen=True)
class AuthSpec:
    """Where a credential's secret goes in an outgoing request."""

    location: str = "header"  # header | query | body | none
    name: str = "Authorization"  # header name, query parameter or top-level JSON body key
    template: str = "Bearer {secret}"

    def to_dict(self) -> dict[str, str]:
        return {"location": self.location, "name": self.name, "template": self.template}

    @staticmethod
    def from_dict(d: dict[str, Any] | None) -> "AuthSpec | None":
        if not d:
            return None
        loc = str(d.get("location") or d.get("in") or "header")
        if loc == "none":
            return None
        return AuthSpec(location=loc, name=str(d.get("name") or "Authorization"), template=str(d.get("template") or "{secret}"))


BEARER = AuthSpec("header", "Authorization", "Bearer {secret}")


@dataclass
class HttpRequest:
    method: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    timeout: float = 120.0
    #: where the credential secret goes; None = send without a secret
    auth: AuthSpec | None = None
    #: stream the response body to this file instead of memory
    stream_to: Path | None = None
    max_bytes: int = 512 * 1024 * 1024
    #: relay a 2xx answer as it arrives: ``sink.head(status, headers)`` once, then
    #: ``sink.write(chunk)`` per piece, ``sink.end()`` at the end. Other answers (and
    #: transports that cannot stream) return whole, with the sink untouched.
    sink: Any = None
    #: an open directory descriptor ``stream_to`` is created under (no symlink can redirect it)
    stream_dir_fd: int | None = None

    @staticmethod
    def json_body(method: str, url: str, obj: Any, headers: dict[str, str] | None = None, **kw: Any) -> "HttpRequest":
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        h.update(headers or {})
        return HttpRequest(method, url, h, json.dumps(obj, ensure_ascii=False).encode("utf-8"), **kw)


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes = b""
    url: str = ""
    path: Path | None = None  # set when streamed to disk
    streamed: bool = False  # the body was also relayed to the request's sink
    stat: Any = None  # fstat of the file written for ``stream_to`` (its identity)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        if not self.body:
            return None
        return json.loads(self.body.decode("utf-8", errors="replace"))

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)


@dataclass
class EgressStatus:
    available: bool
    mode: str
    node: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"available": self.available, "mode": self.mode, "node": self.node, "detail": self.detail}


@dataclass
class CliLaunch:
    """A subprocess prepared to run with a credential's login and egress."""

    argv: list[str]
    env: dict[str, str]
    cwd: str | None = None
    cleanup: Callable[[], None] = lambda: None


class Transport(ABC):
    name: str = "abstract"

    # ---- HTTP ----
    @abstractmethod
    def request(
        self,
        req: HttpRequest,
        credential: Credential | None = None,
        cancel: threading.Event | None = None,
    ) -> HttpResponse:
        """
        Send ``req`` as ``credential`` (secret per ``req.auth``, egress per
        ``credential.egress``). Returns any HTTP status; raises
        ``EgressUnavailable`` / ``SecretMissing`` / ``TransportError`` /
        ``Cancelled`` for failures below HTTP.
        """

    # ---- secrets (handles only cross this boundary) ----
    @abstractmethod
    def secret_status(self, credential: Credential) -> dict[str, Any]:
        """{"set": bool, "store": "...", ...} — never the value."""

    @abstractmethod
    def secret_put(self, credential: Credential, value: str) -> dict[str, Any]:
        """Store a secret for the credential. Platform transports may refuse and
        return {"ok": False, "action": "..."} telling the user where to enter it."""

    @abstractmethod
    def secret_delete(self, credential: Credential) -> None: ...

    def secret_request(self, credential: Credential, auth: AuthSpec | None, hosts: list[str], hint: str = "",
                       console_url: str = "") -> dict[str, Any]:
        """Ask the user to enter the secret in a window the platform owns (the
        value never passes through this process). Standalone transports return
        {"ok": False, "action": "secret_put"} because they take the value directly."""
        return {"ok": False, "action": "secret_put"}

    def sync_credential(self, credential: Credential) -> dict[str, Any]:
        """Register/refresh the credential's network side (egress binding).
        Called when a credential is saved. May block on a user approval."""
        return {"ok": True}

    def forget_credential(self, credential: Credential) -> None:
        self.secret_delete(credential)

    # ---- egress ----
    @abstractmethod
    def egress_status(self, credential: Credential | None) -> EgressStatus: ...

    def egress_nodes(self) -> list[dict[str, Any]]:
        return []

    # ---- subscription CLIs ----
    @abstractmethod
    def prepare_cli(
        self,
        credential: Credential,
        argv: list[str],
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> CliLaunch: ...

    def open_browser(self, credential: Credential, url: str) -> dict[str, Any]:
        """Open a sign-in page in the platform's environment browser, inside the
        credential's network namespace with its own profile. Standalone: not offered."""
        from ..errors import NotSupported

        raise NotSupported("no environment browser on this transport")

    def describe(self) -> dict[str, Any]:
        return {"name": self.name}

"""
Credential model.

A credential is one way of reaching a vendor:

  * ``api_key``           – vendor default base URL plus a key,
  * ``api_key_base_url``  – a key plus a custom base URL (any OpenAI / Anthropic
                            compatible relay),
  * ``subscription``      – a CLI login token (Codex, Claude CLI ...); the CLI runs
                            with the token released to it,
  * ``local``             – a local model / server, normally no secret.

The kernel never stores secret *values* in this record, only a ``secret_ref``
(the handle the transport understands) and whether it is set. Values live in the
transport's secret store (OS keyring / encrypted file, or the host vault).

``egress`` chooses how traffic leaves:
  ``{"mode": "env"}``                 follow the environment's egress (default)
  ``{"mode": "node", "node": "<n>"}`` a named egress node (platform transport)
  ``{"mode": "proxy", "url": "..."}`` a proxy URL (standalone transport)
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import InvalidRequest, NotFound
from .util import JsonStore

KINDS = ("api_key", "api_key_base_url", "subscription", "local")
#: how a subscription credential reaches the vendor:
#:   inject          token kept by the transport (host vault / keyring); CLIs go through the local gateway
#:   official_client the vendor's own CLI logs in by itself in a per-credential HOME; Mesh never reads the token
#:   release         the token is handed to the CLI (only for CLIs that cannot change their base URL)
MODES = ("inject", "official_client", "release")
EGRESS_MODES = ("env", "node", "proxy")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")


@dataclass
class Credential:
    id: str
    adapter: str  # adapter id: openai, anthropic, fal, replicate, manifest:<id>, codex_cli, ...
    kind: str = "api_key"
    label: str = ""
    base_url: str = ""
    secret_ref: str = ""  # transport handle; empty for local / no-secret credentials
    secret_set: bool = False
    egress: dict[str, Any] = field(default_factory=lambda: {"mode": "env"})
    enabled: bool = True
    #: optional allow list of models this credential may serve
    models: list[str] = field(default_factory=list)
    #: spend caps, see quota.py: {"daily_usd":..,"monthly_usd":..,"daily_calls":..}
    caps: dict[str, Any] = field(default_factory=dict)
    #: subscription CLIs: how the released token is handed to the CLI
    #: {"env": "CODEX_TOKEN"} or {"file": "auth.json"} relative to a private dir
    cli: dict[str, Any] = field(default_factory=dict)
    #: adapter specific non-secret settings (organisation id, api version ...)
    extra: dict[str, Any] = field(default_factory=dict)
    #: subscriptions only, see MODES
    mode: str = ""
    #: hosts this credential's secret may be sent to (set from the adapter; enforced by every transport)
    hosts: list[str] = field(default_factory=list)

    def validate(self) -> "Credential":
        if not ID_RE.fullmatch(self.id or ""):
            raise InvalidRequest("credential id must be 1-64 chars of a-z 0-9 _ . -")
        if self.kind not in KINDS:
            raise InvalidRequest(f"credential kind must be one of {KINDS}")
        if not self.adapter:
            raise InvalidRequest("credential needs an adapter")
        if self.mode and self.mode not in MODES:
            raise InvalidRequest(f"mode must be one of {MODES}")
        if self.mode and self.kind != "subscription":
            raise InvalidRequest("mode is only for subscription credentials")
        if self.kind == "api_key_base_url" and not self.base_url:
            raise InvalidRequest("api_key_base_url credentials need base_url")
        mode = (self.egress or {}).get("mode", "env")
        if mode not in EGRESS_MODES:
            raise InvalidRequest(f"egress.mode must be one of {EGRESS_MODES}")
        if mode == "node" and not str(self.egress.get("node") or "").strip():
            raise InvalidRequest("egress mode 'node' needs a node name")
        if mode == "proxy":
            url = str(self.egress.get("url") or "")
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c.isspace() for c in url):
                raise InvalidRequest("egress proxy url must look like http://host:port (http/https proxies)")
        if self.base_url and not re.match(r"^https?://", self.base_url):
            raise InvalidRequest("base_url must start with http:// or https://")
        if (self.extra or {}).get("static_key") and not self.static_key:
            raise InvalidRequest("static_key is only allowed with a localhost base_url")
        return self

    @property
    def needs_secret(self) -> bool:
        if self.kind == "subscription" and self.mode == "official_client":
            return False  # the vendor's own client keeps its login in the credential's HOME
        if self.kind == "subscription" and self.mode == "inject" and (self.extra or {}).get("upstream"):
            return False  # uses another credential's key through the gateway
        return self.kind != "local" and not self.static_key

    @property
    def token_visible(self) -> str:
        """'' | 'released' | 'official_client': whether a token lives where the main model's shell can read it."""
        if self.kind != "subscription":
            return ""
        return {"release": "released", "official_client": "official_client"}.get(self.mode, "")

    @property
    def static_key(self) -> str:
        """A well-known, non-secret key for a loopback gateway (e.g. a local
        magpie gateway's default key). Only honoured for loopback base URLs."""
        v = str((self.extra or {}).get("static_key") or "")
        if not v:
            return ""
        host = (urlparse(self.base_url).hostname or "").lower()
        return v if host in ("127.0.0.1", "localhost", "::1") else ""

    def public(self) -> dict[str, Any]:
        """Representation safe to show to the model or UI (no secrets exist here anyway)."""
        d = asdict(self)
        eg = dict(d.get("egress") or {})
        if eg.get("mode") == "proxy":
            # proxy URLs may embed proxy credentials
            eg["url"] = re.sub(r"//[^@/]+@", "//***@", str(eg.get("url") or ""))
        d["egress"] = eg
        return d

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Credential":
        known = {k: d[k] for k in Credential.__dataclass_fields__ if k in d}
        return Credential(**known)


class CredentialStore:
    def __init__(self, path: Path) -> None:
        self._store = JsonStore(path, {"credentials": {}})

    def list(self) -> list[Credential]:
        data = self._store.load()
        return [Credential.from_dict(v) for v in (data.get("credentials") or {}).values()]

    def get(self, cred_id: str) -> Credential:
        data = self._store.load()
        raw = (data.get("credentials") or {}).get(cred_id)
        if not raw:
            raise NotFound(f"credential {cred_id!r} not found")
        return Credential.from_dict(raw)

    def find(self, cred_id: str) -> Credential | None:
        try:
            return self.get(cred_id)
        except NotFound:
            return None

    def put(self, cred: Credential) -> Credential:
        cred.validate()
        if not cred.secret_ref and cred.needs_secret:
            cred.secret_ref = f"mesh/{cred.id}"

        def _upd(data: dict[str, Any]) -> None:
            data.setdefault("credentials", {})[cred.id] = asdict(cred)

        self._store.update(_upd)
        return cred

    def mark_secret(self, cred_id: str, is_set: bool) -> None:
        def _upd(data: dict[str, Any]) -> None:
            rec = (data.get("credentials") or {}).get(cred_id)
            if rec:
                rec["secret_set"] = bool(is_set)

        self._store.update(_upd)

    def delete(self, cred_id: str) -> bool:
        def _upd(data: dict[str, Any]) -> bool:
            return (data.setdefault("credentials", {}).pop(cred_id, None)) is not None

        return bool(self._store.update(_upd))

"""
Adapter base classes.

An adapter turns a contract call into vendor traffic. Four tiers:

  protocol   – speaks a widely copied wire protocol (OpenAI-, Anthropic-style);
               works with any compatible base URL
  aggregator – a marketplace of many models behind one queue API (fal, Replicate);
               per-model parameters come from the live schema
  manifest   – declarative HTTP flows loaded from the catalog (no code)
  code       – hand-written for vendors that fit nothing else (CLI agents ...)

Every adapter declares what it supports so the kernel can route and fill gaps
(e.g. convert a 3D format the vendor cannot produce).
"""

from __future__ import annotations

import threading
from abc import ABC
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from ..contracts import Contract
from ..credentials import Credential
from ..errors import InvalidRequest, NotSupported, classify_http_status
from ..transport.base import AuthSpec, HttpRequest, HttpResponse, Transport
from ..util import data_uri, guess_mime

TIERS = ("protocol", "aggregator", "manifest", "code")

#: chosen by Mesh (routing group, transport, session store), never by a call's params or inputs
GLOBAL_RESERVED = frozenset({
    "model", "models", "stream", "base_url", "url", "endpoint", "api_key", "apikey", "key", "authorization",
    "headers", "session", "session_id", "thread_id", "conversation_id", "webhook", "webhook_url", "callback_url",
})


def reserved_violations(keys, adapter: "Adapter | None" = None) -> list[str]:
    """Pass-through keys a call may not set (case-insensitive)."""
    from ..util import norm_key

    reserved = GLOBAL_RESERVED | (adapter.reserved_params if adapter is not None else frozenset())
    if adapter is not None and adapter.no_passthrough:
        return sorted(keys)
    bad = []
    for k in keys:
        n = norm_key(k)
        if n in reserved or n.replace("-", "_") in reserved or n != str(k).lower() or any(c.isspace() or ord(c) < 32 for c in str(k)):
            bad.append(str(k))  # reserved, or spelled so that a vendor's parser may read it as one
    return sorted(bad)


@dataclass
class OutputFile:
    kind: str  # model | image | audio | video | texture | preview | text | file
    url: str = ""  # remote file to download
    data: bytes | None = None  # or inline bytes
    mime: str = ""
    name: str = ""
    role: str = "primary"  # primary | extra
    format: str = ""  # e.g. glb

    def to_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if k != "data" and v not in ("", None)}


@dataclass
class AdapterResult:
    text: str = ""
    reasoning: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    files: list[OutputFile] = field(default_factory=list)
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None
    vendor_ref: str = ""
    session: str = ""
    notes: list[str] = field(default_factory=list)
    #: what the vendor actually produced, e.g. {"format": "glb"} (kernel converts if needed)
    produced: dict[str, Any] = field(default_factory=dict)


@dataclass
class Poll:
    state: str  # queued | running | succeeded | failed | cancelled
    progress: float | None = None
    message: str = ""
    raw: Any = None
    error: Exception | None = None


@dataclass
class CallContext:
    capability: str
    contract: Contract
    inputs: dict[str, Any]
    options: dict[str, Any]
    params: dict[str, Any]
    model: str
    credential: Credential
    transport: Transport
    schemas: Any  # SchemaCache
    project_dir: Path | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    notes: list[str] = field(default_factory=list)
    route_hints: dict[str, Any] = field(default_factory=dict)  # catalog field_map etc.
    job_id: str = ""
    aux_models: list[str] = field(default_factory=list)
    #: the routing group's settings as stored with the job (allow_write, vendor_tools, ...)
    group: dict[str, Any] = field(default_factory=dict)
    log: Callable[[str], None] = lambda _msg: None

    # ---- inputs that name files ----
    def resolve_file(self, value: str) -> tuple[str, Path | None]:
        """Return (url_or_empty, local_path_or_None) for a file input."""
        v = (value or "").strip()
        if not v:
            raise InvalidRequest("empty file reference")
        if v.startswith(("https://", "http://", "data:")):
            return v, None
        if self.project_dir is None:
            raise InvalidRequest(f"local file {v!r} needs an active project folder (or pass a URL)")
        p = Path(v).expanduser()
        root = self.project_dir.resolve()
        p = (p if p.is_absolute() else root / p).resolve()
        if not p.is_relative_to(root):
            raise InvalidRequest(f"file {v!r} is outside the project folder")
        if not p.is_file():
            raise InvalidRequest(f"file {v!r} does not exist")
        return "", p

    def file_as_url(self, value: str, max_inline: int = 20 * 1024 * 1024) -> str:
        url, path = self.resolve_file(value)
        if url:
            return url
        assert path is not None
        if path.stat().st_size > max_inline:
            raise InvalidRequest(f"file {path.name} is too large to send inline ({path.stat().st_size} bytes)")
        return data_uri(path)

    def file_bytes(self, value: str) -> tuple[str, bytes, str]:
        url, path = self.resolve_file(value)
        if path is None:
            if url.startswith("data:"):
                import base64

                head, _, b64 = url.partition(",")
                mime = head[5:].split(";")[0] or "application/octet-stream"
                return "upload", base64.b64decode(b64), mime
            resp = self.send(HttpRequest("GET", url, timeout=120))
            if not resp.ok:
                raise InvalidRequest(f"could not fetch {url}: HTTP {resp.status}")
            name = Path(urlparse(url).path).name or "upload"
            return name, resp.body, resp.header("content-type") or guess_mime(name)
        return path.name, path.read_bytes(), guess_mime(path.name)

    # ---- HTTP helpers ----
    def send(self, req: HttpRequest) -> HttpResponse:
        """Send as this call's credential: its secret goes where ``req.auth`` says
        (nowhere when None) and its egress is used either way."""
        return self.transport.request(req, self.credential, self.cancel)

    def vendor_url(self, url: str, hosts: list[str]) -> str:
        """A URL taken from a vendor response, checked before the key is attached to it."""
        from ..transport.standalone import host_matches

        p = urlparse(str(url or ""))
        if p.scheme != "https" or not host_matches(p.hostname or "", hosts):
            from ..errors import HostNotAllowed

            raise HostNotAllowed(f"vendor answered with a URL on {p.hostname!r}, which is not one of its hosts")
        return str(url)

    def check(self, resp: HttpResponse) -> HttpResponse:
        if resp.ok:
            return resp
        reset = None
        ra = resp.header("retry-after")
        if ra.isdigit():
            import time as _t

            reset = _t.time() + int(ra)
        raise classify_http_status(resp.status, resp.text(), reset_at=reset)


class Adapter(ABC):
    id: str = "abstract"
    tier: str = "code"
    title: str = ""
    #: capabilities this adapter can serve at all
    capabilities: tuple[str, ...] = ()
    #: capabilities served synchronously even when the contract is async
    sync_capabilities: tuple[str, ...] = ()
    #: vendor fields this adapter owns (cost, routing, output channel): refused from pass-through
    reserved_params: frozenset[str] = frozenset()
    #: True: the adapter takes no pass-through params at all (CLI agents)
    no_passthrough: bool = False

    # ---- declarations ----
    def auth(self, credential: Credential) -> AuthSpec | None:
        return None

    def hosts(self, credential: Credential) -> list[str]:
        """Hosts the credential's secret may be sent to (vault host list)."""
        return []

    def supports(self, capability: str, model: str, options: dict[str, Any], credential: Credential, schemas: Any) -> dict[str, Any]:
        """{"ok": bool, "reason": str, "formats": [...], "convert_from": "glb"}"""
        if capability not in self.capabilities:
            return {"ok": False, "reason": f"{self.id} does not offer {capability}"}
        return {"ok": True}

    def describe(self) -> dict[str, Any]:
        return {"id": self.id, "tier": self.tier, "title": self.title or self.id, "capabilities": list(self.capabilities)}

    def describe_model(self, model: str, credential: Credential | None, schemas: Any) -> dict[str, Any]:
        return {"model": model}

    # ---- execution ----
    def invoke(self, ctx: CallContext) -> AdapterResult:
        raise NotSupported(f"{self.id} cannot run {ctx.capability} synchronously")

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        """Start an async job; returns an opaque, JSON-serialisable handle.
        Default: run ``invoke`` now and park the result in the handle."""
        res = self.invoke(ctx)
        return {"_inline": _result_to_json(res)}

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        if "_inline" in handle:
            return Poll("succeeded", 1.0)
        raise NotSupported(f"{self.id} has no poll")

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        if "_inline" in handle:
            return _result_from_json(handle["_inline"])
        raise NotSupported(f"{self.id} has no fetch")

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        return None

    def balance(self, credential: Credential, transport: Transport) -> dict[str, Any] | None:
        """Vendor-reported balance/quota if the vendor has an API for it."""
        return None


def _result_to_json(res: AdapterResult) -> dict[str, Any]:
    import base64

    files = []
    for f in res.files:
        d = f.to_dict()
        if f.data is not None:
            d["data_b64"] = base64.b64encode(f.data).decode("ascii")
        files.append(d)
    return {
        "text": res.text,
        "reasoning": res.reasoning,
        "data": res.data,
        "files": files,
        "usage": res.usage,
        "cost_usd": res.cost_usd,
        "vendor_ref": res.vendor_ref,
        "session": res.session,
        "notes": res.notes,
        "produced": res.produced,
    }


def _result_from_json(d: dict[str, Any]) -> AdapterResult:
    import base64

    files = []
    for f in d.get("files") or []:
        f = dict(f)
        raw = f.pop("data_b64", None)
        files.append(OutputFile(data=base64.b64decode(raw) if raw else None, **f))
    return AdapterResult(
        text=d.get("text", ""),
        reasoning=d.get("reasoning", ""),
        data=d.get("data") or {},
        files=files,
        usage=d.get("usage") or {},
        cost_usd=d.get("cost_usd"),
        vendor_ref=d.get("vendor_ref", ""),
        session=d.get("session", ""),
        notes=d.get("notes") or [],
        produced=d.get("produced") or {},
    )


result_to_json = _result_to_json
result_from_json = _result_from_json

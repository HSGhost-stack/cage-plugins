"""
Live vendor schemas, fetched on demand and cached on disk.

Vendors change parameters faster than Mesh can ship, so adapters read the
vendor's own machine-readable description at call time:

  * fal        per-endpoint OpenAPI: https://fal.ai/api/openapi/queue/openapi.json?endpoint_id=<id>
               (public; ``info.x-fal-metadata.category`` names the task)
  * Replicate  model API ``latest_version.openapi_schema`` (needs a key)
  * models.dev https://models.dev/api.json for language model metadata

Cache policy: fresh for ``ttl`` seconds; then revalidated (ETag when the vendor
sends one). If the vendor is unreachable a stale copy is served and marked
``stale``; only a cold miss with no network is an error.
"""

from __future__ import annotations

import hashlib
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from ..credentials import Credential
from ..errors import MeshError, NotFound, VendorError
from ..transport.base import BEARER, HttpRequest, Transport
from ..util import read_json, write_json

DEFAULT_TTL = 24 * 3600

FAL_CATEGORY_TO_CAPABILITY = {
    "text-to-image": "image.generate",
    "image-to-image": "image.edit",
    "image-editing": "image.edit",
    "text-to-video": "video.generate",
    "image-to-video": "video.generate",
    "video-to-video": "video.generate",
    "text-to-speech": "audio.speech",
    "speech-to-text": "audio.transcribe",
    "text-to-audio": "audio.music",
    "audio-to-audio": "audio.music",
    "text-to-music": "audio.music",
    "text-to-3d": "3d.generate",
    "image-to-3d": "3d.generate",
    "3d-to-3d": "3d.generate",
    "vision": "vision",
    "image-to-text": "vision",
    "llm": "chat",
    "text-to-text": "chat",
}


@dataclass
class ModelSchema:
    """Normalised view of one vendor model's interface."""

    vendor: str
    model: str
    capabilities: list[str]
    category: str = ""
    input: dict[str, Any] = field(default_factory=dict)  # JSON schema (refs resolved)
    output: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    fetched_at: float = 0.0
    stale: bool = False

    @property
    def properties(self) -> dict[str, Any]:
        return dict(self.input.get("properties") or {})

    @property
    def required(self) -> list[str]:
        return list(self.input.get("required") or [])

    def has(self, name: str) -> bool:
        return name in self.properties

    def find(self, *aliases: str) -> str | None:
        props = self.properties
        for a in aliases:
            if a in props:
                return a
        return None

    def enum_of(self, name: str) -> list[Any]:
        p = self.properties.get(name) or {}
        if "enum" in p:
            return list(p["enum"])
        for alt in p.get("anyOf") or []:
            if isinstance(alt, dict) and "enum" in alt:
                return list(alt["enum"])
        return []

    def to_dict(self, brief: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "vendor": self.vendor,
            "model": self.model,
            "capabilities": self.capabilities,
            "category": self.category,
            "stale": self.stale,
            "fetched_at": self.fetched_at,
        }
        if brief:
            d["params"] = {
                k: {kk: v.get(kk) for kk in ("type", "enum", "default", "description") if kk in v}
                for k, v in self.properties.items()
            }
            d["required"] = self.required
        else:
            d.update({"input": self.input, "output": self.output, "meta": self.meta})
        return d


def resolve_refs(node: Any, root: dict[str, Any], depth: int = 0) -> Any:
    """Inline local ``#/components/...`` references (bounded depth)."""
    if depth > 12:
        return node
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            target: Any = root
            for part in ref[2:].split("/"):
                target = (target or {}).get(part) if isinstance(target, dict) else None
            merged = dict(resolve_refs(target or {}, root, depth + 1))
            for k, v in node.items():
                if k != "$ref":
                    merged[k] = resolve_refs(v, root, depth + 1)
            return merged
        out = {k: resolve_refs(v, root, depth + 1) for k, v in node.items()}
        parts = out.get("allOf")
        if isinstance(parts, list) and all(isinstance(p, dict) for p in parts):
            # Cog/Replicate wraps enums as allOf: [$ref]; flatten so enum/type are visible
            out.pop("allOf")
            for p in parts:
                for k, v in p.items():
                    out.setdefault(k, v)
        return out
    if isinstance(node, list):
        return [resolve_refs(v, root, depth + 1) for v in node]
    return node


class SchemaCache:
    def __init__(self, state_dir: Path, transport: Transport, ttl: float = DEFAULT_TTL) -> None:
        self.dir = Path(state_dir) / "schema-cache"
        self.transport = transport
        self.ttl = ttl
        self._mem: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def _path(self, source: str, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.dir / source / f"{h}.json"

    def fetch_json(
        self,
        source: str,
        key: str,
        url: str,
        credential: Credential | None = None,
        auth=None,
        ttl: float | None = None,
        force: bool = False,
    ) -> tuple[Any, float, bool]:
        """Return (data, fetched_at, stale)."""
        ttl = self.ttl if ttl is None else ttl
        path = self._path(source, key)
        cached = read_json(path, None)
        now = time.time()
        if cached and not force and now - float(cached.get("fetched_at", 0)) < ttl:
            return cached["data"], float(cached["fetched_at"]), False
        headers = {"Accept": "application/json"}
        if cached and cached.get("etag"):
            headers["If-None-Match"] = cached["etag"]
        try:
            resp = self.transport.request(HttpRequest("GET", url, headers, None, 30.0, auth=auth), credential)
            if resp.status == 304 and cached:
                cached["fetched_at"] = now
                write_json(path, cached)
                return cached["data"], now, False
            if not resp.ok:
                raise VendorError(f"schema fetch {url} failed: HTTP {resp.status}", status=resp.status)
            data = resp.json()
            if data is None:
                raise VendorError(f"schema fetch {url} returned no document")
            write_json(path, {"key": key, "url": url, "fetched_at": now, "etag": resp.header("etag"), "data": data})
            return data, now, False
        except MeshError:
            if cached:
                return cached["data"], float(cached.get("fetched_at", 0)), True
            raise

    def seed(self, source: str, key: str, url: str, data: Any, fetched_at: float | None = None) -> None:
        """Pre-populate the cache (tests, offline installs, recorded fixtures)."""
        write_json(self._path(source, key), {"key": key, "url": url, "fetched_at": fetched_at or time.time(), "etag": "", "data": data})

    # ---- vendor sources ----
    def fal(self, endpoint_id: str, force: bool = False) -> ModelSchema:
        url = f"https://fal.ai/api/openapi/queue/openapi.json?endpoint_id={quote(endpoint_id, safe='/')}"
        doc, at, stale = self.fetch_json("fal", endpoint_id, url, force=force)
        if not isinstance(doc, dict) or "components" not in doc:
            raise NotFound(f"fal has no OpenAPI document for {endpoint_id!r}")
        return parse_fal_openapi(endpoint_id, doc, at, stale)

    def replicate(self, model: str, credential: Credential | None, base_url: str = "https://api.replicate.com", force: bool = False) -> ModelSchema:
        owner_name = model.split(":", 1)[0]
        url = f"{base_url.rstrip('/')}/v1/models/{owner_name}"
        doc, at, stale = self.fetch_json("replicate", owner_name, url, credential=credential, auth=BEARER, force=force)
        return parse_replicate_model(model, doc, at, stale)

    def models_dev(self, force: bool = False) -> dict[str, Any]:
        doc, _, _ = self.fetch_json("models.dev", "api", "https://models.dev/api.json", force=force)
        return doc if isinstance(doc, dict) else {}

    def llm_info(self, provider: str, model: str) -> dict[str, Any] | None:
        try:
            doc = self.models_dev()
        except MeshError:
            return None
        prov = doc.get(provider) or {}
        return (prov.get("models") or {}).get(model)


def parse_fal_openapi(endpoint_id: str, doc: dict[str, Any], fetched_at: float = 0.0, stale: bool = False) -> ModelSchema:
    meta = ((doc.get("info") or {}).get("x-fal-metadata")) or doc.get("x-fal-metadata") or {}
    category = str(meta.get("category") or "")
    schemas = (doc.get("components") or {}).get("schemas") or {}
    in_schema: dict[str, Any] = {}
    out_schema: dict[str, Any] = {}
    # the submit operation's request body names the input schema
    for path, ops in (doc.get("paths") or {}).items():
        post = (ops or {}).get("post") if isinstance(ops, dict) else None
        if post and not path.rstrip("/").endswith(("/status", "/cancel")):
            ref = jget_ref(post, ("requestBody", "content", "application/json", "schema"))
            if ref:
                in_schema = resolve_refs(ref, doc)
        get = (ops or {}).get("get") if isinstance(ops, dict) else None
        if get and path.rstrip("/").endswith("{request_id}"):
            ref = jget_ref(get, ("responses", "200", "content", "application/json", "schema"))
            if ref:
                out_schema = resolve_refs(ref, doc)
    if not in_schema:
        name = next((k for k in schemas if k.endswith("Input")), None)
        in_schema = resolve_refs(schemas.get(name, {}), doc) if name else {}
    if not out_schema:
        name = next((k for k in schemas if k.endswith("Output")), None)
        out_schema = resolve_refs(schemas.get(name, {}), doc) if name else {}
    cap = FAL_CATEGORY_TO_CAPABILITY.get(category)
    caps = [cap] if cap else []
    return ModelSchema("fal", endpoint_id, caps, category, in_schema, out_schema, dict(meta), fetched_at, stale)


def jget_ref(node: Any, path: tuple[str, ...]) -> Any:
    cur = node
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def parse_replicate_model(model: str, doc: Any, fetched_at: float = 0.0, stale: bool = False) -> ModelSchema:
    if not isinstance(doc, dict):
        raise NotFound(f"replicate model {model!r} not found")
    version = doc.get("latest_version") or {}
    api = version.get("openapi_schema") or {}
    schemas = (api.get("components") or {}).get("schemas") or {}
    in_schema = resolve_refs(schemas.get("Input") or {}, api)
    out_schema = resolve_refs(schemas.get("Output") or {}, api)
    meta = {
        "version": version.get("id"),
        "description": doc.get("description"),
        "run_count": doc.get("run_count"),
        "url": doc.get("url"),
    }
    return ModelSchema("replicate", model, [], "", in_schema, out_schema, meta, fetched_at, stale)


SchemaFetcher = Callable[[str], ModelSchema]

__all__ = [
    "DEFAULT_TTL",
    "FAL_CATEGORY_TO_CAPABILITY",
    "ModelSchema",
    "SchemaCache",
    "parse_fal_openapi",
    "parse_replicate_model",
    "resolve_refs",
]

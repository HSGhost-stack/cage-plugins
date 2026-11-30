"""
Aggregator adapters: fal and Replicate. One queue API each, thousands of models;
per-model parameters come from the live schema (schema/), unknown params pass
straight through.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from ..credentials import Credential
from ..errors import InvalidRequest, MeshError, VendorError
from ..schema import FAL_CATEGORY_TO_CAPABILITY, ModelSchema
from ..transport.base import BEARER, AuthSpec, HttpRequest
from .base import Adapter, AdapterResult, CallContext, OutputFile, Poll
from .mapping import build_vendor_input

MODEL_EXTS = {".glb": "glb", ".gltf": "gltf", ".fbx": "fbx", ".obj": "obj", ".usdz": "usdz", ".stl": "stl", ".ply": "ply"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
AUDIO_EXTS = {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus"}
VIDEO_EXTS = {".mp4", ".webm", ".mov"}

PRIMARY_KIND = {
    "3d.generate": "model",
    "image.generate": "image",
    "image.edit": "image",
    "video.generate": "video",
    "audio.speech": "audio",
    "audio.music": "audio",
}


def kind_of(name: str, mime: str = "", key: str = "") -> str:
    ext = Path(urlparse(name).path).suffix.lower()
    m = (mime or "").lower()
    if ext in MODEL_EXTS or m.startswith("model/"):
        return "model"
    if "texture" in key.lower():
        return "texture"
    if ext in IMAGE_EXTS or m.startswith("image/"):
        return "image"
    if ext in AUDIO_EXTS or m.startswith("audio/"):
        return "audio"
    if ext in VIDEO_EXTS or m.startswith("video/"):
        return "video"
    return "file"


def collect_files(obj: Any, capability: str, key: str = "") -> list[OutputFile]:
    """Find file references in a vendor result: fal File objects ({url, content_type,
    file_name}) and bare https URLs (Replicate). The first file of the capability's
    primary kind becomes ``primary``; the rest are ``extra``."""
    found: list[tuple[str, OutputFile]] = []

    def walk(o: Any, k: str) -> None:
        if isinstance(o, dict):
            url = o.get("url")
            if isinstance(url, str) and url.startswith(("http://", "https://", "data:")):
                name = str(o.get("file_name") or Path(urlparse(url).path).name or "output")
                mime = str(o.get("content_type") or "")
                kind = kind_of(name, mime, k)
                fmt = MODEL_EXTS.get(Path(name).suffix.lower(), Path(name).suffix.lower().lstrip("."))
                found.append((k, OutputFile(kind=kind, url=url, mime=mime, name=name, role="extra", format=fmt)))
                return
            for kk, vv in o.items():
                walk(vv, kk)
        elif isinstance(o, list):
            for i, vv in enumerate(o):
                walk(vv, k)
        elif isinstance(o, str) and o.startswith(("https://", "http://")):
            name = Path(urlparse(o).path).name or "output"
            kind = kind_of(name, "", k)
            fmt = MODEL_EXTS.get(Path(name).suffix.lower(), Path(name).suffix.lower().lstrip("."))
            found.append((k, OutputFile(kind=kind, url=o, name=name, role="extra", format=fmt)))

    walk(obj, key)
    files = [f for _, f in found]
    want = PRIMARY_KIND.get(capability)
    primary_set = False
    for k, f in found:
        if want and f.kind == want and not primary_set:
            if want == "model" and ("preview" in k or "render" in k):
                continue
            f.role = "primary"
            primary_set = True
        elif want in ("image", "video", "audio") and f.kind == want:
            f.role = "primary"  # several images are all primary outputs
        if "render" in k or "preview" in k or "thumbnail" in k:
            if f.kind == "image":
                f.kind = "preview"
    if not primary_set and files and not want:
        files[0].role = "primary"
    return files


def text_of(obj: Any) -> str:
    if isinstance(obj, dict):
        for k in ("text", "output", "transcript", "transcription", "content"):
            v = obj.get(k)
            if isinstance(v, str):
                return v
    if isinstance(obj, str) and not obj.startswith(("https://", "http://")):
        return obj
    if isinstance(obj, list) and obj and all(isinstance(x, str) for x in obj):
        if not any(x.startswith(("https://", "http://")) for x in obj):
            return "".join(obj)
    return ""


ALL_FILE_CAPS = ("image.generate", "image.edit", "vision", "audio.speech", "audio.transcribe", "audio.music", "video.generate", "3d.generate", "chat")


# ---------------------------------------------------------------------------
# fal
# ---------------------------------------------------------------------------
class FalAdapter(Adapter):
    id = "fal"
    tier = "aggregator"
    title = "fal.ai"
    capabilities = ALL_FILE_CAPS
    QUEUE = "https://queue.fal.run"
    reserved_params = frozenset({"num_images", "num_outputs", "sync_mode"})

    def auth(self, credential: Credential) -> AuthSpec | None:
        return AuthSpec("header", "Authorization", "Key {secret}")

    def hosts(self, credential: Credential) -> list[str]:
        base = urlparse(self._base(credential)).hostname or ""
        return sorted({"queue.fal.run", "fal.run", "*.fal.run"} | ({base} if base else set()))

    def _base(self, credential: Credential) -> str:
        return (credential.base_url or self.QUEUE).rstrip("/")

    def _schema(self, ctx_or_schemas: Any, model: str) -> ModelSchema | None:
        schemas = getattr(ctx_or_schemas, "schemas", ctx_or_schemas)
        try:
            return schemas.fal(model)
        except MeshError:
            return None

    def supports(self, capability, model, options, credential, schemas) -> dict[str, Any]:
        if capability not in self.capabilities:
            return {"ok": False, "reason": f"fal does not offer {capability}"}
        sch = self._schema(schemas, model)
        if sch is None:
            return {"ok": True, "schema": "unknown"}
        if sch.capabilities and capability not in sch.capabilities:
            # image-to-3d endpoints that also take prompts still serve 3d.generate
            return {"ok": False, "reason": f"{model} is a {sch.category} model"}
        fmt_field = sch.find("geometry_file_format", "output_format", "format", "file_format")
        return {"ok": True, "formats": sch.enum_of(fmt_field) if fmt_field else [], "category": sch.category}

    def describe_model(self, model, credential, schemas) -> dict[str, Any]:
        sch = self._schema(schemas, model)
        return sch.to_dict(brief=True) if sch else {"model": model, "schema": "unavailable"}

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        sch = self._schema(ctx, ctx.model)
        body, info = build_vendor_input(ctx, sch)
        url = f"{self._base(ctx.credential)}/{quote(ctx.model, safe='/')}"
        resp = ctx.check(ctx.send(HttpRequest.json_body("POST", url, body, auth=self.auth(ctx.credential), timeout=60)))
        data = resp.json() or {}
        rid = data.get("request_id")
        if not rid:
            raise VendorError("fal queue returned no request_id", retryable=True)
        base = f"{self._base(ctx.credential)}/{quote(ctx.model, safe='/')}/requests/{rid}"
        hosts = self.hosts(ctx.credential)
        return {
            "request_id": rid,
            "status_url": ctx.vendor_url(data.get("status_url") or f"{base}/status", hosts),
            "response_url": ctx.vendor_url(data.get("response_url") or base, hosts),
            "cancel_url": ctx.vendor_url(data.get("cancel_url") or f"{base}/cancel", hosts),
            "format_requested": info.get("format_requested") or "",
            "format_sent": info.get("format_sent") or "",
        }

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        resp = ctx.send(HttpRequest("GET", handle["status_url"], {"Accept": "application/json"}, auth=self.auth(ctx.credential), timeout=30))
        if resp.status in (200, 202):
            d = resp.json() or {}
            st = str(d.get("status") or "")
            if st == "COMPLETED":
                if d.get("error"):
                    return Poll("failed", message=str(d.get("error")), raw=d, error=VendorError(f"fal job failed: {d.get('error')}"))
                return Poll("succeeded", 1.0, raw=d)
            if st == "IN_PROGRESS":
                return Poll("running", message="in progress", raw=d)
            pos = d.get("queue_position")
            return Poll("queued", message=f"queue position {pos}" if pos is not None else "queued", raw=d)
        ctx.check(resp)
        return Poll("running")

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        resp = ctx.check(ctx.send(HttpRequest("GET", handle["response_url"], {"Accept": "application/json"}, auth=self.auth(ctx.credential), timeout=60)))
        out = resp.json() or {}
        if isinstance(out, dict) and out.get("detail") and not any(isinstance(v, dict) and "url" in v for v in out.values()):
            raise InvalidRequest(f"fal rejected the input: {str(out.get('detail'))[:400]}")
        files = collect_files(out, ctx.capability)
        res = AdapterResult(text=text_of(out), data=_strip_files(out), files=files, vendor_ref=f"fal:{handle['request_id']}")
        prim = next((f for f in files if f.role == "primary"), None)
        res.produced = {"format": (prim.format if prim else "") or handle.get("format_sent", "")}
        return res

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        try:
            ctx.send(HttpRequest("PUT", handle["cancel_url"], auth=self.auth(ctx.credential), timeout=20))
        except MeshError:
            pass


def _strip_files(o: Any) -> Any:
    """Vendor result without the file objects (they are saved separately)."""
    if isinstance(o, dict):
        if isinstance(o.get("url"), str):
            return None
        out = {k: _strip_files(v) for k, v in o.items()}
        return {k: v for k, v in out.items() if v not in (None, [], {})}
    if isinstance(o, list):
        out = [_strip_files(v) for v in o]
        return [v for v in out if v not in (None, [], {})]
    if isinstance(o, str) and o.startswith(("https://", "http://")):
        return None
    return o


def fal_category_capability(category: str) -> str | None:
    return FAL_CATEGORY_TO_CAPABILITY.get(category)


# ---------------------------------------------------------------------------
# Replicate
# ---------------------------------------------------------------------------
class ReplicateAdapter(Adapter):
    id = "replicate"
    tier = "aggregator"
    title = "Replicate"
    capabilities = ALL_FILE_CAPS
    API = "https://api.replicate.com"
    reserved_params = frozenset({"version", "num_outputs", "webhook_events_filter"})

    def auth(self, credential: Credential) -> AuthSpec | None:
        return BEARER

    def hosts(self, credential: Credential) -> list[str]:
        return [urlparse(self._base(credential)).hostname or "api.replicate.com"]

    def _base(self, credential: Credential) -> str:
        return (credential.base_url or self.API).rstrip("/")

    def _schema(self, ctx: CallContext) -> ModelSchema | None:
        try:
            return ctx.schemas.replicate(ctx.model, ctx.credential, self._base(ctx.credential))
        except MeshError:
            return None

    def describe_model(self, model, credential, schemas) -> dict[str, Any]:
        try:
            return schemas.replicate(model, credential, self._base(credential) if credential else self.API).to_dict(brief=True)
        except MeshError as exc:
            return {"model": model, "schema": "unavailable", "error": str(exc)}

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        sch = self._schema(ctx)
        body, info = build_vendor_input(ctx, sch)
        base = self._base(ctx.credential)
        if ":" in ctx.model:
            version = ctx.model.split(":", 1)[1]
            req = HttpRequest.json_body("POST", f"{base}/v1/predictions", {"version": version, "input": body}, auth=BEARER, timeout=60)
        else:
            req = HttpRequest.json_body("POST", f"{base}/v1/models/{ctx.model}/predictions", {"input": body}, auth=BEARER, timeout=60)
        d = ctx.check(ctx.send(req)).json() or {}
        if not d.get("id"):
            raise VendorError("replicate returned no prediction id")
        urls = d.get("urls") or {}
        hosts = self.hosts(ctx.credential)
        return {
            "id": d["id"],
            "get": ctx.vendor_url(urls.get("get") or f"{base}/v1/predictions/{d['id']}", hosts),
            "cancel": ctx.vendor_url(urls.get("cancel") or f"{base}/v1/predictions/{d['id']}/cancel", hosts),
            "format_requested": info.get("format_requested") or "",
            "format_sent": info.get("format_sent") or "",
        }

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        d = ctx.check(ctx.send(HttpRequest("GET", handle["get"], {"Accept": "application/json"}, auth=BEARER, timeout=30))).json() or {}
        st = str(d.get("status") or "")
        if st == "succeeded":
            return Poll("succeeded", 1.0, raw=d)
        if st in ("failed", "canceled"):
            err = str(d.get("error") or st)
            return Poll("failed" if st == "failed" else "cancelled", message=err, raw=d, error=VendorError(f"replicate prediction {st}: {err}"))
        return Poll("running" if st == "processing" else "queued", message=st, raw=d)

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        d = poll.raw if isinstance(poll.raw, dict) else (ctx.check(ctx.send(HttpRequest("GET", handle["get"], auth=BEARER))).json() or {})
        output = d.get("output")
        files = collect_files(output, ctx.capability, "output")
        res = AdapterResult(text=text_of(output), data={"metrics": d.get("metrics") or {}}, files=files, vendor_ref=f"replicate:{handle['id']}")
        prim = next((f for f in files if f.role == "primary"), None)
        res.produced = {"format": (prim.format if prim else "") or handle.get("format_sent", "")}
        predict_time = (d.get("metrics") or {}).get("predict_time")
        if predict_time is not None:
            res.usage["predict_seconds"] = predict_time
        return res

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        try:
            ctx.send(HttpRequest("POST", handle["cancel"], auth=BEARER, timeout=20))
        except MeshError:
            pass

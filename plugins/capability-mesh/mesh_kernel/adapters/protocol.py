"""
Protocol-compatible adapters: anything that speaks the OpenAI or Anthropic wire
format, at the vendor's own base URL or any compatible relay / local server.
"""

from __future__ import annotations

import base64
import io
import json
import re
import secrets as pysecrets
import wave
from typing import Any
from urllib.parse import quote, urlparse

from ..credentials import Credential
from ..errors import InvalidRequest, VendorError
from ..transport.base import BEARER, AuthSpec, HttpRequest
from ..transport.sender import is_loopback
from .base import Adapter, AdapterResult, CallContext, OutputFile, Poll

_VERSIONED = re.compile(r"/v\d+(beta\d*|alpha\d*)?(/|$)")


def check_base_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    p = urlparse(u)
    if not p.hostname or p.username or p.password:
        raise InvalidRequest("base_url must be a URL with a host and no embedded credentials")
    if p.scheme == "https" or (p.scheme == "http" and is_loopback(p.hostname)):
        return u
    raise InvalidRequest("base_url must use https:// (http:// only for localhost)")


def host_with_port(url: str) -> str:
    """``host`` for the default port, ``host:port`` otherwise (the platform matches ports)."""
    p = urlparse(url)
    default = 443 if p.scheme == "https" else 80
    return p.hostname or "" if p.port in (None, default) else f"{p.hostname}:{p.port}"


def multipart(fields: list[tuple[str, Any]]) -> tuple[bytes, str]:
    """Encode multipart/form-data. Values: str, or (filename, bytes, mime)."""
    boundary = "mesh" + pysecrets.token_hex(12)
    out = bytearray()
    for name, value in fields:
        out += f"--{boundary}\r\n".encode()
        if isinstance(value, tuple):
            fname, data, mime = value
            out += f'Content-Disposition: form-data; name="{name}"; filename="{fname}"\r\n'.encode()
            out += f"Content-Type: {mime}\r\n\r\n".encode()
            out += data
        else:
            out += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            out += str(value).encode("utf-8")
        out += b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def chat_messages(ctx: CallContext) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    if ctx.inputs.get("system"):
        msgs.append({"role": "system", "content": ctx.inputs["system"]})
    for m in ctx.inputs.get("messages") or []:
        if not isinstance(m, dict) or "role" not in m:
            raise InvalidRequest("messages must be objects with role and content")
        msgs.append(m)
    if ctx.inputs.get("prompt") and not ctx.inputs.get("messages"):
        msgs.append({"role": "user", "content": ctx.inputs["prompt"]})
    return msgs


def parse_balance(fmt: str, doc: Any) -> dict[str, Any] | None:
    """{"amount", "currency"} (+ "usd" when in dollars) from a vendor's balance answer."""
    def num(v: Any) -> float | None:
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and abs(f) < 1e12 else None

    if not isinstance(doc, dict):
        return None
    if fmt == "deepseek":
        infos = [i for i in doc.get("balance_infos") or [] if isinstance(i, dict)]
        info = next((i for i in infos if i.get("currency") == "CNY"), infos[0] if infos else None)
        if not info or num(info.get("total_balance")) is None:
            return None
        out = {"amount": num(info["total_balance"]), "currency": str(info.get("currency") or "CNY")}
    elif fmt == "openrouter":
        data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
        rem = num(data.get("limit_remaining"))
        if rem is None:  # a key without a limit: show what it used instead
            used = num(data.get("usage"))
            return {"used": used, "currency": "USD", "unlimited": True} if used is not None else None
        out = {"amount": rem, "currency": "USD"}
    elif fmt == "siliconflow":
        data = doc.get("data") if isinstance(doc.get("data"), dict) else {}
        amt = num(data.get("totalBalance") if data.get("totalBalance") is not None else data.get("balance"))
        if amt is None:
            return None
        out = {"amount": amt, "currency": "CNY"}
    else:
        return None
    if out["currency"] == "USD":
        out["usd"] = out["amount"]
    return out


# ---------------------------------------------------------------------------
# OpenAI-compatible
# ---------------------------------------------------------------------------
class OpenAIAdapter(Adapter):
    id = "openai"
    tier = "protocol"
    title = "OpenAI-compatible"
    capabilities = ("chat", "vision", "image.generate", "image.edit", "audio.speech", "audio.transcribe")
    DEFAULT_BASE = "https://api.openai.com/v1"
    reserved_params = frozenset({"n", "stream_options", "messages", "input", "file", "image", "mask", "user"})

    def auth(self, credential: Credential) -> AuthSpec | None:
        if credential.kind == "local" or not credential.needs_secret:
            return None
        custom = (credential.extra or {}).get("auth")
        return AuthSpec.from_dict(custom) if custom else BEARER

    def headers(self, credential: Credential) -> dict[str, str]:
        """Plain headers: the non-secret static key of a loopback gateway, if any."""
        return {"Authorization": f"Bearer {credential.static_key}"} if credential.static_key else {}

    def list_models(self, credential: Credential, transport) -> list[str]:
        """GET /models — used by the panel to offer a gateway's models."""
        r = transport.request(HttpRequest("GET", self.base(credential) + "/models", {"Accept": "application/json", **self.headers(credential)}, None, 20.0, auth=self.auth(credential)), credential)
        if r.status in (401, 403):
            raise VendorError(f"the vendor refused the key (HTTP {r.status})")
        if not r.ok:
            return []
        return sorted(str(m.get("id")) for m in (r.json() or {}).get("data") or [] if isinstance(m, dict) and m.get("id"))

    def base(self, credential: Credential) -> str:
        b = check_base_url(credential.base_url or self.DEFAULT_BASE)
        if b.endswith("/chat/completions"):
            b = b[: -len("/chat/completions")]
        if not _VERSIONED.search(urlparse(b).path + "/"):
            b += "/v1"
        return b

    def balance(self, credential: Credential, transport) -> dict[str, Any] | None:
        """A key-scoped balance where the vendor has an endpoint for it (catalog preset
        ``balance``: DeepSeek, OpenRouter, SiliconFlow), on the credential's own host."""
        spec = (credential.extra or {}).get("balance") or {}
        url, fmt = str(spec.get("url") or ""), str(spec.get("format") or "")
        if not url or urlparse(url).scheme != "https" or host_with_port(url) not in self.hosts(credential):
            return None
        r = transport.request(HttpRequest("GET", url, {"Accept": "application/json"}, None, 20.0, auth=self.auth(credential)), credential)
        if not r.ok:
            raise VendorError(f"balance query failed: HTTP {r.status}")
        return parse_balance(fmt, r.json() or {})

    def hosts(self, credential: Credential) -> list[str]:
        try:
            return [host_with_port(self.base(credential))]
        except InvalidRequest:
            return []

    def _post_json(self, ctx: CallContext, path: str, body: dict[str, Any], timeout: float = 300) -> Any:
        url = self.base(ctx.credential) + path
        return ctx.check(ctx.send(HttpRequest.json_body("POST", url, body, headers=self.headers(ctx.credential), auth=self.auth(ctx.credential), timeout=timeout))).json()

    def invoke(self, ctx: CallContext) -> AdapterResult:
        cap = ctx.capability
        if cap == "chat":
            return self._chat(ctx, chat_messages(ctx))
        if cap == "vision":
            return self._vision(ctx)
        if cap == "image.generate":
            return self._image_generate(ctx)
        if cap == "image.edit":
            return self._image_edit(ctx)
        if cap == "audio.speech":
            return self._speech(ctx)
        if cap == "audio.transcribe":
            return self._transcribe(ctx)
        return super().invoke(ctx)

    # ---- chat / vision ----
    def _chat(self, ctx: CallContext, messages: list[dict[str, Any]]) -> AdapterResult:
        body: dict[str, Any] = {"model": ctx.model, "messages": messages, "stream": False}
        o = ctx.options
        if o.get("max_tokens") is not None:
            body["max_tokens"] = o["max_tokens"]
        if o.get("temperature") is not None:
            body["temperature"] = o["temperature"]
        if o.get("response_format"):
            body["response_format"] = o["response_format"]
        if o.get("reasoning_effort"):
            body["reasoning_effort"] = o["reasoning_effort"]
        body = {**(ctx.params or {}), **body}  # the adapter's own fields win
        try:
            data = self._post_json(ctx, "/chat/completions", body)
        except InvalidRequest:
            if "reasoning_effort" not in body:
                raise
            body.pop("reasoning_effort", None)
            ctx.notes.append("vendor rejected reasoning_effort; retried without it")
            data = self._post_json(ctx, "/chat/completions", body)
        choices = (data or {}).get("choices") or []
        msg = (choices[0] or {}).get("message") if choices else {}
        text = str((msg or {}).get("content") or "").strip()
        reasoning = str((msg or {}).get("reasoning_content") or (msg or {}).get("reasoning") or "").strip()
        if not text and not reasoning:
            raise VendorError(f"empty reply from {ctx.model}")
        return AdapterResult(text=text or reasoning, reasoning=reasoning if text else "", usage=(data or {}).get("usage") or {})

    def _vision(self, ctx: CallContext) -> AdapterResult:
        parts: list[dict[str, Any]] = [{"type": "text", "text": ctx.inputs["prompt"]}]
        for img in ctx.inputs.get("images") or []:
            iu: dict[str, Any] = {"url": ctx.file_as_url(img)}
            if ctx.options.get("detail"):
                iu["detail"] = ctx.options["detail"]
            parts.append({"type": "image_url", "image_url": iu})
        msgs: list[dict[str, Any]] = []
        if ctx.inputs.get("system"):
            msgs.append({"role": "system", "content": ctx.inputs["system"]})
        msgs.append({"role": "user", "content": parts})
        return self._chat(ctx, msgs)

    # ---- images ----
    def _images_from(self, data: Any, fmt: str) -> list[OutputFile]:
        files = []
        for i, item in enumerate((data or {}).get("data") or []):
            if item.get("b64_json"):
                files.append(OutputFile("image", data=base64.b64decode(item["b64_json"]), mime=f"image/{fmt}", name=f"image_{i}.{fmt}", format=fmt))
            elif item.get("url"):
                files.append(OutputFile("image", url=item["url"], name=f"image_{i}.{fmt}", format=fmt))
        if not files:
            raise VendorError("vendor returned no images")
        return files

    def _image_generate(self, ctx: CallContext) -> AdapterResult:
        if (ctx.credential.extra or {}).get("image_via_chat"):
            return self._image_via_chat(ctx)
        o = ctx.options
        body: dict[str, Any] = {"model": ctx.model, "prompt": ctx.inputs["prompt"], "n": o.get("count") or 1}
        if o.get("size"):
            body["size"] = o["size"]
        if o.get("format"):
            body["output_format"] = o["format"]
        body = {**(ctx.params or {}), **body}
        data = self._post_json(ctx, "/images/generations", body)
        fmt = o.get("format") or "png"
        return AdapterResult(files=self._images_from(data, fmt), usage=(data or {}).get("usage") or {}, produced={"format": fmt})

    def _image_via_chat(self, ctx: CallContext) -> AdapterResult:
        """Vendors like OpenRouter generate images through /chat/completions with modalities."""
        o = ctx.options
        parts: list[dict[str, Any]] = [{"type": "text", "text": ctx.inputs["prompt"]}]
        for img in ctx.inputs.get("reference_images") or []:
            parts.append({"type": "image_url", "image_url": {"url": ctx.file_as_url(img)}})
        body: dict[str, Any] = {
            "model": ctx.model,
            "messages": [{"role": "user", "content": parts if len(parts) > 1 else ctx.inputs["prompt"]}],
            "modalities": ["image", "text"],
            "stream": False,
        }
        if o.get("aspect_ratio"):
            body["image_config"] = {"aspect_ratio": o["aspect_ratio"]}
        body = {**(ctx.params or {}), **body}
        data = self._post_json(ctx, "/chat/completions", body)
        choices = (data or {}).get("choices") or []
        msg = (choices[0] or {}).get("message") if choices else {}
        files: list[OutputFile] = []
        fmt = o.get("format") or "png"
        for i, item in enumerate((msg or {}).get("images") or []):
            url = str(((item.get("image_url") or {}) if isinstance(item, dict) else {}).get("url") or (item if isinstance(item, str) else ""))
            if url.startswith("data:"):
                head, _, b64 = url.partition(",")
                mime = head[5:].split(";")[0] or f"image/{fmt}"
                ext = mime.split("/")[-1].replace("jpeg", "jpg")
                files.append(OutputFile("image", data=base64.b64decode(b64), mime=mime, name=f"image_{i}.{ext}", format=ext))
            elif url:
                files.append(OutputFile("image", url=url, name=f"image_{i}.{fmt}", format=fmt))
        if not files:
            raise VendorError("vendor returned no images")
        return AdapterResult(text=str((msg or {}).get("content") or "").strip(), files=files, usage=(data or {}).get("usage") or {}, produced={"format": files[0].format or fmt})

    def _image_edit(self, ctx: CallContext) -> AdapterResult:
        o = ctx.options
        fields: list[tuple[str, Any]] = [("model", ctx.model), ("prompt", ctx.inputs["prompt"]), ("n", o.get("count") or 1)]
        imgs = ctx.inputs["images"]
        for img in imgs:
            fields.append(("image[]" if len(imgs) > 1 else "image", ctx.file_bytes(img)))
        if ctx.inputs.get("mask"):
            fields.append(("mask", ctx.file_bytes(ctx.inputs["mask"])))
        if o.get("size"):
            fields.append(("size", o["size"]))
        own = {name for name, _ in fields} | {"image[]", "image", "mask"}
        for k, v in (ctx.params or {}).items():
            if k not in own:
                fields.append((k, v if isinstance(v, str) else json.dumps(v)))
        body, ctype = multipart(fields)
        req = HttpRequest("POST", self.base(ctx.credential) + "/images/edits", {"Content-Type": ctype, **self.headers(ctx.credential)}, body, 300.0, auth=self.auth(ctx.credential))
        data = ctx.check(ctx.send(req)).json()
        fmt = o.get("format") or "png"
        return AdapterResult(files=self._images_from(data, fmt), produced={"format": fmt})

    # ---- audio ----
    def _speech(self, ctx: CallContext) -> AdapterResult:
        fmt = ctx.options.get("format") or "mp3"
        body: dict[str, Any] = {"model": ctx.model, "input": ctx.inputs["text"], "voice": ctx.inputs.get("voice") or "alloy", "response_format": fmt}
        if ctx.inputs.get("instructions"):
            body["instructions"] = ctx.inputs["instructions"]
        if ctx.options.get("speed") is not None:
            body["speed"] = ctx.options["speed"]
        body = {**(ctx.params or {}), **body}
        url = self.base(ctx.credential) + "/audio/speech"
        resp = ctx.check(ctx.send(HttpRequest.json_body("POST", url, body, headers={"Accept": "*/*", **self.headers(ctx.credential)}, auth=self.auth(ctx.credential), timeout=300)))
        return AdapterResult(files=[OutputFile("audio", data=resp.body, mime=resp.header("content-type"), name=f"speech.{fmt}", format=fmt)], produced={"format": fmt})

    def _transcribe(self, ctx: CallContext) -> AdapterResult:
        fields: list[tuple[str, Any]] = [("model", ctx.model), ("file", ctx.file_bytes(ctx.inputs["audio"])), ("response_format", "json")]
        if ctx.inputs.get("prompt"):
            fields.append(("prompt", ctx.inputs["prompt"]))
        if ctx.options.get("language"):
            fields.append(("language", ctx.options["language"]))
        own = {name for name, _ in fields}
        for k, v in (ctx.params or {}).items():
            if k not in own:
                fields.append((k, v if isinstance(v, str) else json.dumps(v)))
        body, ctype = multipart(fields)
        req = HttpRequest("POST", self.base(ctx.credential) + "/audio/transcriptions", {"Content-Type": ctype, **self.headers(ctx.credential)}, body, 600.0, auth=self.auth(ctx.credential))
        data = ctx.check(ctx.send(req)).json() or {}
        text = str(data.get("text") or "")
        return AdapterResult(text=text, files=[OutputFile("text", data=text.encode("utf-8"), mime="text/plain", name="transcript.txt", format="txt")])


# ---------------------------------------------------------------------------
# Anthropic-compatible
# ---------------------------------------------------------------------------
class AnthropicAdapter(Adapter):
    id = "anthropic"
    tier = "protocol"
    title = "Anthropic-compatible"
    capabilities = ("chat", "vision")
    DEFAULT_BASE = "https://api.anthropic.com"
    reserved_params = frozenset({"messages", "system", "stream", "metadata"})

    def auth(self, credential: Credential) -> AuthSpec | None:
        if credential.kind == "local" or not credential.needs_secret:
            return None
        custom = (credential.extra or {}).get("auth")
        return AuthSpec.from_dict(custom) if custom else AuthSpec("header", "x-api-key", "{secret}")

    def base(self, credential: Credential) -> str:
        b = check_base_url(credential.base_url or self.DEFAULT_BASE)
        return b[:-3] if b.endswith("/v1") else b

    def list_models(self, credential: Credential, transport) -> list[str]:
        """GET /v1/models (Anthropic's list, paged; the first page is enough for the wizard)."""
        h = {"Accept": "application/json", "anthropic-version": str((credential.extra or {}).get("anthropic_version") or "2023-06-01")}
        r = transport.request(HttpRequest("GET", self.base(credential) + "/v1/models?limit=100", h, None, 20.0, auth=self.auth(credential)), credential)
        if r.status in (401, 403):
            raise VendorError(f"the vendor refused the key (HTTP {r.status})")
        if not r.ok:
            return []
        return sorted(str(m.get("id")) for m in (r.json() or {}).get("data") or [] if isinstance(m, dict) and m.get("id"))

    def hosts(self, credential: Credential) -> list[str]:
        return [host_with_port(self.base(credential))]

    def invoke(self, ctx: CallContext) -> AdapterResult:
        if ctx.capability not in self.capabilities:
            return super().invoke(ctx)
        system = ctx.inputs.get("system") or ""
        msgs: list[dict[str, Any]] = []
        if ctx.capability == "vision":
            blocks: list[dict[str, Any]] = []
            for img in ctx.inputs.get("images") or []:
                url = ctx.file_as_url(img)
                if url.startswith("data:"):
                    head, _, b64 = url.partition(",")
                    blocks.append({"type": "image", "source": {"type": "base64", "media_type": head[5:].split(";")[0], "data": b64}})
                else:
                    blocks.append({"type": "image", "source": {"type": "url", "url": url}})
            blocks.append({"type": "text", "text": ctx.inputs["prompt"]})
            msgs.append({"role": "user", "content": blocks})
        else:
            for m in ctx.inputs.get("messages") or []:
                if m.get("role") == "system":
                    system = (system + "\n" + str(m.get("content") or "")).strip()
                else:
                    msgs.append(m)
            if ctx.inputs.get("prompt") and not ctx.inputs.get("messages"):
                msgs.append({"role": "user", "content": ctx.inputs["prompt"]})
        body: dict[str, Any] = {"model": ctx.model, "messages": msgs, "max_tokens": ctx.options.get("max_tokens") or 4096}
        if system:
            body["system"] = system
        if ctx.options.get("temperature") is not None:
            body["temperature"] = ctx.options["temperature"]
        body = {**(ctx.params or {}), **body}
        headers = {"anthropic-version": str((ctx.credential.extra or {}).get("anthropic_version") or "2023-06-01")}
        if ctx.credential.static_key:
            headers["x-api-key"] = ctx.credential.static_key
        req = HttpRequest.json_body("POST", self.base(ctx.credential) + "/v1/messages", body, headers=headers, auth=self.auth(ctx.credential), timeout=600)
        data = ctx.check(ctx.send(req)).json() or {}
        text = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
        thinking = "".join(b.get("thinking", "") for b in data.get("content") or [] if b.get("type") == "thinking")
        if not text:
            raise VendorError(f"empty reply from {ctx.model}")
        return AdapterResult(text=text, reasoning=thinking, usage=data.get("usage") or {})


# ---------------------------------------------------------------------------
# Google Gemini native REST API
# ---------------------------------------------------------------------------
def _pcm_to_wav(raw: bytes, rate: int = 24000, channels: int = 1, sampwidth: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(rate)
        wf.writeframes(raw)
    return buf.getvalue()


def _mime_ext(mime: str, default: str) -> str:
    m = (mime or "").split(";")[0].strip().lower()
    return {
        "image/png": "png",
        "image/jpeg": "jpeg",
        "image/jpg": "jpeg",
        "image/webp": "webp",
        "audio/wav": "wav",
        "audio/x-wav": "wav",
        "audio/mpeg": "mp3",
        "audio/mp3": "mp3",
        "audio/ogg": "ogg",
        "audio/flac": "flac",
        "audio/aac": "aac",
        "video/mp4": "mp4",
        "video/webm": "webm",
    }.get(m, default)


class GeminiAdapter(Adapter):
    id = "gemini"
    tier = "protocol"
    title = "Google Gemini"
    capabilities = ("chat", "vision", "image.generate", "image.edit", "audio.speech", "audio.transcribe", "video.generate")
    DEFAULT_BASE = "https://generativelanguage.googleapis.com"
    reserved_params = frozenset({"contents", "systemInstruction", "system_instruction", "instances", "key"})

    def auth(self, credential: Credential) -> AuthSpec | None:
        if credential.kind == "local" or not credential.needs_secret:
            return None
        custom = (credential.extra or {}).get("auth")
        return AuthSpec.from_dict(custom) if custom else AuthSpec("header", "x-goog-api-key", "{secret}")

    def headers(self, credential: Credential) -> dict[str, str]:
        return {"x-goog-api-key": credential.static_key} if credential.static_key else {}

    def base(self, credential: Credential) -> str:
        b = check_base_url(credential.base_url or self.DEFAULT_BASE)
        for suffix in ("/v1beta/openai", "/v1/openai", "/v1beta", "/v1"):
            if b.endswith(suffix):
                b = b[: -len(suffix)]
                break
        return b

    def hosts(self, credential: Credential) -> list[str]:
        try:
            return [host_with_port(self.base(credential))]
        except InvalidRequest:
            return []

    def list_models(self, credential: Credential, transport) -> list[str]:
        r = transport.request(
            HttpRequest("GET", self.base(credential) + "/v1beta/models?pageSize=200", {"Accept": "application/json", **self.headers(credential)},
                        None, 20.0, auth=self.auth(credential)),
            credential,
        )
        if r.status in (401, 403):
            raise VendorError(f"the vendor refused the key (HTTP {r.status})")
        if not r.ok:
            return []
        names = []
        for m in (r.json() or {}).get("models") or []:
            if isinstance(m, dict) and m.get("name"):
                names.append(str(m["name"]).removeprefix("models/"))
        return sorted(set(names))

    @staticmethod
    def _model_id(model: str) -> str:
        return quote(str(model or "").removeprefix("models/"), safe=".-_:")

    def _post_json(self, ctx: CallContext, path: str, body: dict[str, Any], timeout: float = 300) -> Any:
        url = self.base(ctx.credential) + path
        return ctx.check(ctx.send(HttpRequest.json_body("POST", url, body, headers=self.headers(ctx.credential),
                                                        auth=self.auth(ctx.credential), timeout=timeout))).json()

    @staticmethod
    def _inline_part(ctx: CallContext, file_ref: str) -> dict[str, Any]:
        _name, data, mime = ctx.file_bytes(file_ref)
        return {"inlineData": {"mimeType": mime or "application/octet-stream", "data": base64.b64encode(data).decode("ascii")}}

    @staticmethod
    def _usage(data: Any) -> dict[str, Any]:
        u = (data or {}).get("usageMetadata") or {}
        if not isinstance(u, dict) or not u:
            return {}
        out: dict[str, Any] = dict(u)
        if "promptTokenCount" in u:
            out.setdefault("prompt_tokens", u["promptTokenCount"])
        if "candidatesTokenCount" in u:
            out.setdefault("completion_tokens", u["candidatesTokenCount"])
        if "totalTokenCount" in u:
            out.setdefault("total_tokens", u["totalTokenCount"])
        return out

    @staticmethod
    def _extract_text(data: Any) -> tuple[str, str]:
        cands = (data or {}).get("candidates") or []
        parts = (((cands[0] or {}).get("content") or {}).get("parts") or []) if cands else []
        texts, thoughts = [], []
        for p in parts:
            if not isinstance(p, dict) or not p.get("text"):
                continue
            if p.get("thought"):
                thoughts.append(str(p["text"]))
            else:
                texts.append(str(p["text"]))
        return "".join(texts).strip(), "".join(thoughts).strip()

    @staticmethod
    def _extract_images(data: Any, default_fmt: str) -> list[OutputFile]:
        files: list[OutputFile] = []
        for cand in (data or {}).get("candidates") or []:
            for part in ((cand or {}).get("content") or {}).get("parts") or []:
                inline = (part or {}).get("inlineData") or (part or {}).get("inline_data")
                if not isinstance(inline, dict) or not inline.get("data"):
                    continue
                mime = str(inline.get("mimeType") or inline.get("mime_type") or f"image/{default_fmt}")
                if not mime.startswith("image/"):
                    continue
                ext = _mime_ext(mime, default_fmt)
                files.append(OutputFile("image", data=base64.b64decode(inline["data"]), mime=mime, name=f"image_{len(files)}.{ext}", format=ext))
        return files

    def invoke(self, ctx: CallContext) -> AdapterResult:
        cap = ctx.capability
        if cap == "chat":
            return self._chat(ctx)
        if cap == "vision":
            return self._vision(ctx)
        if cap == "image.generate":
            return self._image_generate(ctx)
        if cap == "image.edit":
            return self._image_edit(ctx)
        if cap == "audio.speech":
            return self._speech(ctx)
        if cap == "audio.transcribe":
            return self._transcribe(ctx)
        return super().invoke(ctx)

    # ---- chat / vision ----
    def _generate_content(self, ctx: CallContext, contents: list[dict[str, Any]], system: str = "",
                          gen_cfg: dict[str, Any] | None = None, timeout: float = 300) -> Any:
        body: dict[str, Any] = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if gen_cfg:
            body["generationConfig"] = gen_cfg
        body = {**(ctx.params or {}), **body}
        return self._post_json(ctx, f"/v1beta/models/{self._model_id(ctx.model)}:generateContent", body, timeout=timeout)

    def _chat(self, ctx: CallContext) -> AdapterResult:
        system = str(ctx.inputs.get("system") or "")
        contents: list[dict[str, Any]] = []
        for m in ctx.inputs.get("messages") or []:
            if not isinstance(m, dict) or "role" not in m:
                raise InvalidRequest("messages must be objects with role and content")
            role = str(m["role"])
            content = str(m.get("content") or "")
            if role == "system":
                system = (system + "\n" + content).strip()
            else:
                contents.append({"role": "model" if role == "assistant" else "user", "parts": [{"text": content}]})
        if ctx.inputs.get("prompt") and not ctx.inputs.get("messages"):
            contents.append({"role": "user", "parts": [{"text": str(ctx.inputs["prompt"])}]})
        gen_cfg: dict[str, Any] = {}
        o = ctx.options
        if o.get("max_tokens") is not None:
            gen_cfg["maxOutputTokens"] = o["max_tokens"]
        if o.get("temperature") is not None:
            gen_cfg["temperature"] = o["temperature"]
        if isinstance(o.get("response_format"), dict) and o["response_format"].get("type") == "json_object":
            gen_cfg["responseMimeType"] = "application/json"
        if o.get("reasoning_effort"):
            budgets = {"minimal": 0, "low": 1024, "medium": 8192, "high": 24576, "xhigh": 32768}
            if o["reasoning_effort"] in budgets:
                gen_cfg["thinkingConfig"] = {"thinkingBudget": budgets[o["reasoning_effort"]]}
        data = self._generate_content(ctx, contents, system=system, gen_cfg=gen_cfg)
        text, reasoning = self._extract_text(data)
        if not text and not reasoning:
            raise VendorError(f"empty reply from {ctx.model}")
        return AdapterResult(text=text or reasoning, reasoning=reasoning if text else "", usage=self._usage(data))

    def _vision(self, ctx: CallContext) -> AdapterResult:
        parts: list[dict[str, Any]] = [self._inline_part(ctx, img) for img in ctx.inputs.get("images") or []]
        parts.append({"text": str(ctx.inputs["prompt"])})
        gen_cfg: dict[str, Any] = {}
        if ctx.options.get("max_tokens") is not None:
            gen_cfg["maxOutputTokens"] = ctx.options["max_tokens"]
        data = self._generate_content(ctx, [{"role": "user", "parts": parts}], system=str(ctx.inputs.get("system") or ""), gen_cfg=gen_cfg)
        text, reasoning = self._extract_text(data)
        if not text and not reasoning:
            raise VendorError(f"empty reply from {ctx.model}")
        return AdapterResult(text=text or reasoning, reasoning=reasoning if text else "", usage=self._usage(data))

    # ---- images ----
    def _image_generate(self, ctx: CallContext) -> AdapterResult:
        o = ctx.options
        fmt = o.get("format") or "png"
        low = str(ctx.model or "").removeprefix("models/").lower()
        if low.startswith("imagen"):
            params: dict[str, Any] = {"sampleCount": o.get("count") or 1}
            if o.get("aspect_ratio"):
                params["aspectRatio"] = o["aspect_ratio"]
            if o.get("format"):
                params["outputOptions"] = {"mimeType": f"image/{fmt}"}
            if ctx.inputs.get("negative_prompt"):
                params["negativePrompt"] = ctx.inputs["negative_prompt"]
            if o.get("seed") is not None:
                params["seed"] = o["seed"]
            body: dict[str, Any] = {"instances": [{"prompt": ctx.inputs["prompt"]}], "parameters": params}
            body = {**(ctx.params or {}), **body}
            data = self._post_json(ctx, f"/v1beta/models/{self._model_id(ctx.model)}:predict", body)
            files: list[OutputFile] = []
            for i, pred in enumerate((data or {}).get("predictions") or []):
                b64 = (pred or {}).get("bytesBase64Encoded")
                if not b64:
                    continue
                mime = str((pred or {}).get("mimeType") or f"image/{fmt}")
                ext = _mime_ext(mime, fmt)
                files.append(OutputFile("image", data=base64.b64decode(b64), mime=mime, name=f"image_{i}.{ext}", format=ext))
            if not files:
                raise VendorError("vendor returned no images")
            return AdapterResult(files=files, produced={"format": files[0].format or fmt})

        parts: list[dict[str, Any]] = [self._inline_part(ctx, img) for img in ctx.inputs.get("reference_images") or []]
        prompt = str(ctx.inputs["prompt"])
        if ctx.inputs.get("negative_prompt"):
            prompt += f"\nAvoid: {ctx.inputs['negative_prompt']}"
        parts.append({"text": prompt})
        gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        if o.get("aspect_ratio"):
            gen_cfg["imageConfig"] = {"aspectRatio": o["aspect_ratio"]}
        if o.get("seed") is not None:
            gen_cfg["seed"] = o["seed"]
        data = self._generate_content(ctx, [{"role": "user", "parts": parts}], gen_cfg=gen_cfg)
        files = self._extract_images(data, fmt)
        if not files:
            raise VendorError("vendor returned no images")
        text, _ = self._extract_text(data)
        return AdapterResult(text=text, files=files, usage=self._usage(data), produced={"format": files[0].format or fmt})

    def _image_edit(self, ctx: CallContext) -> AdapterResult:
        o = ctx.options
        fmt = o.get("format") or "png"
        parts: list[dict[str, Any]] = [self._inline_part(ctx, img) for img in ctx.inputs.get("images") or []]
        if ctx.inputs.get("mask"):
            parts.append(self._inline_part(ctx, ctx.inputs["mask"]))
        parts.append({"text": str(ctx.inputs["prompt"])})
        gen_cfg: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        if o.get("seed") is not None:
            gen_cfg["seed"] = o["seed"]
        data = self._generate_content(ctx, [{"role": "user", "parts": parts}], gen_cfg=gen_cfg)
        files = self._extract_images(data, fmt)
        if not files:
            raise VendorError("vendor returned no images")
        text, _ = self._extract_text(data)
        return AdapterResult(text=text, files=files, usage=self._usage(data), produced={"format": files[0].format or fmt})

    # ---- audio ----
    def _speech(self, ctx: CallContext) -> AdapterResult:
        voice = str(ctx.inputs.get("voice") or "Kore")
        text = str(ctx.inputs["text"])
        if ctx.inputs.get("instructions"):
            text = f"{ctx.inputs['instructions']}\n{text}"
        gen_cfg: dict[str, Any] = {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}},
        }
        data = self._generate_content(ctx, [{"role": "user", "parts": [{"text": text}]}], gen_cfg=gen_cfg)
        for cand in (data or {}).get("candidates") or []:
            for part in ((cand or {}).get("content") or {}).get("parts") or []:
                inline = (part or {}).get("inlineData") or (part or {}).get("inline_data")
                if not isinstance(inline, dict) or not inline.get("data"):
                    continue
                raw = base64.b64decode(inline["data"])
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "audio/L16;codec=pcm;rate=24000")
                low = mime.lower()
                if "l16" in low or "pcm" in low:
                    m = re.search(r"rate=(\d+)", low)
                    rate = int(m.group(1)) if m else 24000
                    raw = _pcm_to_wav(raw, rate=rate)
                    mime, ext = "audio/wav", "wav"
                else:
                    ext = _mime_ext(mime, ctx.options.get("format") or "wav")
                return AdapterResult(
                    files=[OutputFile("audio", data=raw, mime=mime, name=f"speech.{ext}", format=ext)],
                    usage=self._usage(data),
                    produced={"format": ext},
                )
        raise VendorError("vendor returned no audio")

    def _transcribe(self, ctx: CallContext) -> AdapterResult:
        prompt = "Transcribe the audio accurately. Return only the transcript."
        if ctx.options.get("language"):
            prompt += f" Language: {ctx.options['language']}."
        if ctx.options.get("timestamps"):
            prompt += " Include timestamps."
        if ctx.inputs.get("prompt"):
            prompt += f" Context/hints: {ctx.inputs['prompt']}"
        parts = [self._inline_part(ctx, ctx.inputs["audio"]), {"text": prompt}]
        data = self._generate_content(ctx, [{"role": "user", "parts": parts}], timeout=600)
        text, _ = self._extract_text(data)
        return AdapterResult(
            text=text,
            files=[OutputFile("text", data=text.encode("utf-8"), mime="text/plain", name="transcript.txt", format="txt")],
            usage=self._usage(data),
        )

    # ---- video (async long-running operation) ----
    def submit(self, ctx: CallContext) -> dict[str, Any]:
        if ctx.capability != "video.generate":
            return super().submit(ctx)
        o = ctx.options
        inst: dict[str, Any] = {}
        if ctx.inputs.get("prompt"):
            inst["prompt"] = ctx.inputs["prompt"]
        if ctx.inputs.get("image"):
            _name, raw, mime = ctx.file_bytes(ctx.inputs["image"])
            inst["image"] = {"bytesBase64Encoded": base64.b64encode(raw).decode("ascii"), "mimeType": mime or "image/png"}
        params: dict[str, Any] = {}
        if o.get("aspect_ratio"):
            params["aspectRatio"] = o["aspect_ratio"]
        if o.get("duration_seconds") is not None:
            params["durationSeconds"] = int(o["duration_seconds"])
        if o.get("resolution"):
            params["resolution"] = o["resolution"]
        if ctx.inputs.get("negative_prompt"):
            params["negativePrompt"] = ctx.inputs["negative_prompt"]
        if o.get("seed") is not None:
            params["seed"] = o["seed"]
        body: dict[str, Any] = {"instances": [inst]}
        if params:
            body["parameters"] = params
        body = {**(ctx.params or {}), **body}
        data = self._post_json(ctx, f"/v1beta/models/{self._model_id(ctx.model)}:predictLongRunning", body)
        op = str((data or {}).get("name") or "")
        if not op:
            raise VendorError("vendor returned no operation name")
        return {"op": op}

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        if "_inline" in handle:
            return super().poll(ctx, handle)
        op = str(handle.get("op") or "").lstrip("/")
        url = f"{self.base(ctx.credential)}/v1beta/{op}"
        data = ctx.check(ctx.send(HttpRequest("GET", url, {"Accept": "application/json", **self.headers(ctx.credential)},
                                              None, 60.0, auth=self.auth(ctx.credential)))).json() or {}
        if data.get("error"):
            err = data["error"]
            msg = str(err.get("message") if isinstance(err, dict) else err)
            return Poll("failed", message=msg, error=VendorError(msg))
        if data.get("done"):
            return Poll("succeeded", 1.0, raw=data)
        return Poll("running", message="generating video")

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        if "_inline" in handle:
            return super().fetch(ctx, handle, poll)
        resp = (poll.raw or {}).get("response") or {}
        samples = ((resp.get("generateVideoResponse") or {}).get("generatedSamples") or resp.get("videos") or resp.get("predictions") or [])
        files: list[OutputFile] = []
        hosts = self.hosts(ctx.credential)
        for i, sample in enumerate(samples):
            v = (sample or {}).get("video") if isinstance(sample, dict) and isinstance(sample.get("video"), dict) else sample
            if not isinstance(v, dict):
                continue
            if v.get("bytesBase64Encoded"):
                mime = str(v.get("mimeType") or "video/mp4")
                ext = _mime_ext(mime, "mp4")
                files.append(OutputFile("video", data=base64.b64decode(v["bytesBase64Encoded"]), mime=mime, name=f"video_{i}.{ext}", format=ext))
            elif v.get("uri"):
                uri = str(v["uri"])
                if host_with_port(uri) in hosts:
                    checked = ctx.vendor_url(uri, hosts)
                    r = ctx.check(ctx.send(HttpRequest("GET", checked, self.headers(ctx.credential), None, 600.0, auth=self.auth(ctx.credential))))
                    mime = r.header("content-type") or "video/mp4"
                    ext = _mime_ext(mime, "mp4")
                    files.append(OutputFile("video", data=r.body, mime=mime, name=f"video_{i}.{ext}", format=ext))
                else:
                    files.append(OutputFile("video", url=uri, mime="video/mp4", name=f"video_{i}.mp4", format="mp4"))
        if not files:
            raise VendorError("vendor returned no video")
        return AdapterResult(files=files, vendor_ref=str(handle.get("op") or ""), produced={"format": files[0].format or "mp4"})

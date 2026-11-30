"""
Declarative HTTP adapters. A manifest describes a vendor in data:

{
  "id": "acme3d", "version": "1.0.0", "title": "Acme 3D",
  "base_url": "https://api.acme3d.example",
  "hosts": ["api.acme3d.example"],                      # every URL must stay on these
  "auth": {"location": "header", "name": "Authorization", "template": "Bearer {secret}"},
  "capabilities": {
    "3d.generate": {
      "models": ["acme-v2"], "formats": ["glb", "fbx"],
      "submit": {"method": "POST", "path": "/v1/tasks",
                 "body": {"prompt": "{{inputs.prompt}}", "model": "{{model}}", "format": "{{options.format}}"},
                 "passthrough": true, "id": "$.data.task_id"},
      "poll":   {"method": "GET", "path": "/v1/tasks/{{handle.id}}", "state": "$.data.status",
                 "states": {"succeeded": ["success"], "failed": ["failed"], "running": ["running"]},
                 "progress": "$.data.progress", "message": "$.data.message"},
      "result": {"source": "poll",
                 "files": [{"url": "$.data.output.model", "kind": "model", "format": "glb", "role": "primary"}],
                 "text": "$.data.output.text", "collect": false}
    },
    "chat": {"request": {"method": "POST", "path": "/chat", "body": {...}}, "result": {"text": "$.reply"}}
  }
}

Templates: ``{{inputs.x}}``, ``{{options.x}}``, ``{{params.x}}``, ``{{model}}``,
``{{handle.id}}``, ``{{files.<input>}}`` (file inputs as URLs / data URIs). A key whose
value renders to nothing is dropped. With ``"passthrough": true`` caller params are
merged into the top level of the JSON body.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlparse

from ..credentials import Credential
from ..errors import ApprovalRequired, InvalidRequest, NotSupported, VendorError
from ..transport.base import AuthSpec, HttpRequest
from ..util import jget, render_template
from .aggregators import collect_files
from .base import Adapter, AdapterResult, CallContext, OutputFile, Poll

STATE_DEFAULTS = {
    "queued": ["queued", "pending", "waiting", "submitted", "in_queue", "starting"],
    "running": ["running", "processing", "in_progress", "generating"],
    "succeeded": ["succeeded", "success", "completed", "done", "finished"],
    "failed": ["failed", "error", "failure", "expired", "banned"],
    "cancelled": ["cancelled", "canceled"],
}


def validate_manifest(m: dict[str, Any]) -> list[str]:
    """Return a list of problems (empty = valid)."""
    errs: list[str] = []
    if not isinstance(m, dict):
        return ["manifest must be an object"]
    mid = str(m.get("id") or "")
    if not mid or not all(c.isalnum() or c in "-_." for c in mid):
        errs.append("id must be non-empty [A-Za-z0-9._-]")
    hosts = m.get("hosts")
    if not isinstance(hosts, list) or not hosts or not all(isinstance(h, str) and h for h in hosts):
        errs.append("hosts must list the vendor hosts")
    base = str(m.get("base_url") or "")
    if base:
        p = urlparse(base)
        if p.scheme != "https" or not p.hostname:
            errs.append("base_url must be https")
        elif isinstance(hosts, list) and not host_allowed(p.hostname, hosts):
            errs.append("base_url host is not in hosts")
    caps = m.get("capabilities")
    if not isinstance(caps, dict) or not caps:
        errs.append("capabilities must map capability names to flows")
    else:
        from ..contracts import CONTRACTS

        for name, flow in caps.items():
            if name not in CONTRACTS:
                errs.append(f"unknown capability {name!r}")
            if not isinstance(flow, dict) or not (("request" in flow) ^ ("submit" in flow)):
                errs.append(f"{name}: needs exactly one of request (sync) or submit (async)")
            elif "submit" in flow and "poll" not in flow:
                errs.append(f"{name}: async flows need poll")
    if m.get("auth") is not None and not isinstance(m.get("auth"), dict):
        errs.append("auth must be an object")
    return errs


def host_allowed(host: str, patterns: list[str]) -> bool:
    h = (host or "").lower()
    for p in patterns:
        p = p.lower()
        if p.startswith("*."):
            if h.endswith(p[1:]) and h != p[2:]:
                return True
        elif h == p:
            return True
    return False


class ManifestAdapter(Adapter):
    tier = "manifest"

    def __init__(self, manifest: dict[str, Any], approved: "callable[[str], bool] | None" = None, source: str = "") -> None:
        errs = validate_manifest(manifest)
        if errs:
            raise InvalidRequest("invalid manifest: " + "; ".join(errs))
        self.m = manifest
        self.id = f"manifest:{manifest['id']}"
        self.title = str(manifest.get("title") or manifest["id"])
        self.capabilities = tuple(manifest["capabilities"].keys())
        self.source = source
        self._approved = approved or (lambda _h: True)
        self.reserved_params = frozenset(str(k).lower() for k in manifest.get("reserved") or [])

    # ---- declarations ----
    def auth(self, credential: Credential) -> AuthSpec | None:
        if credential.kind == "local":
            return None
        return AuthSpec.from_dict(self.m.get("auth") or {"location": "header", "name": "Authorization", "template": "Bearer {secret}"})

    def hosts(self, credential: Credential) -> list[str]:
        return list(self.m.get("hosts") or [])

    def unapproved_hosts(self) -> list[str]:
        return [h for h in self.m.get("hosts") or [] if not self._approved(h)]

    def supports(self, capability, model, options, credential, schemas) -> dict[str, Any]:
        flow = (self.m.get("capabilities") or {}).get(capability)
        if flow is None:
            return {"ok": False, "reason": f"{self.id} does not offer {capability}"}
        pending = self.unapproved_hosts()
        if pending:
            return {"ok": False, "reason": f"hosts awaiting approval: {pending}", "approval": pending}
        models = flow.get("models") or []
        if models and model and model not in models:
            return {"ok": False, "reason": f"{model} is not one of {models}"}
        return {"ok": True, "formats": list(flow.get("formats") or [])}

    def describe(self) -> dict[str, Any]:
        d = super().describe()
        d.update({"version": self.m.get("version"), "hosts": self.m.get("hosts"), "source": self.source})
        return d

    def describe_model(self, model, credential, schemas) -> dict[str, Any]:
        return {
            "model": model,
            "capabilities": {k: {kk: v.get(kk) for kk in ("models", "formats", "params") if kk in v} for k, v in self.m["capabilities"].items()},
        }

    # ---- engine ----
    def _flow(self, ctx: CallContext) -> dict[str, Any]:
        flow = (self.m.get("capabilities") or {}).get(ctx.capability)
        if flow is None:
            raise NotSupported(f"{self.id} does not offer {ctx.capability}")
        pending = self.unapproved_hosts()
        if pending:
            raise ApprovalRequired(f"manifest {self.m['id']} uses hosts not approved yet: {pending}", hosts=pending)
        return flow

    def _tctx(self, ctx: CallContext, handle: dict[str, Any] | None = None) -> dict[str, Any]:
        files: dict[str, Any] = {}
        for k, v in ctx.inputs.items():
            f = ctx.contract.inputs.get(k)
            if f is not None and f.type in ("file", "files") and v:
                files[k] = [ctx.file_as_url(x) for x in v] if isinstance(v, list) else ctx.file_as_url(v)
        return {
            "inputs": ctx.inputs,
            "options": ctx.options,
            "params": ctx.params,
            "model": ctx.model,
            "handle": handle or {},
            "files": files,
            "credential": {"id": ctx.credential.id, **(ctx.credential.extra or {})},
        }

    def _request(self, ctx: CallContext, step: dict[str, Any], t: dict[str, Any], passthrough: bool = False) -> Any:
        method = str(step.get("method") or "POST").upper()
        if step.get("url"):
            url = render_template(step["url"], t)
        else:
            base = (ctx.credential.base_url or self.m.get("base_url") or "").rstrip("/") + "/"
            url = urljoin(base, str(render_template(step.get("path") or "", t)).lstrip("/"))
        host = urlparse(url).hostname or ""
        if urlparse(url).scheme != "https" or not host_allowed(host, self.m.get("hosts") or []):
            raise ApprovalRequired(f"manifest {self.m['id']} tried to reach {host!r}, which is not in its hosts")
        headers = {str(k): str(render_template(v, t)) for k, v in (step.get("headers") or {}).items()}
        auth = None if step.get("auth") is False else self.auth(ctx.credential)
        if "body" in step and method not in ("GET", "HEAD"):
            body = render_template(step["body"], t)
            if passthrough and isinstance(body, dict):
                body = {**(ctx.params or {}), **body}  # the manifest's own fields win
            req = HttpRequest.json_body(method, url, body, headers=headers, auth=auth, timeout=float(step.get("timeout") or 120))
        else:
            req = HttpRequest(method, url, {"Accept": "application/json", **headers}, None, float(step.get("timeout") or 60), auth=auth)
        resp = ctx.check(ctx.send(req))
        ctype = resp.header("content-type")
        if "json" in ctype or resp.body[:1] in (b"{", b"["):
            return resp.json()
        return {"_bytes": resp.body, "_mime": ctype}

    def _result(self, ctx: CallContext, spec: dict[str, Any], doc: Any, ref: str) -> AdapterResult:
        files: list[OutputFile] = []
        for fs in spec.get("files") or []:
            val = jget(doc, fs.get("url", "")) if fs.get("url") else None
            vals = val if isinstance(val, list) else [val]
            for v in vals:
                if isinstance(v, dict):
                    v = v.get("url")
                if isinstance(v, str) and v:
                    files.append(OutputFile(kind=fs.get("kind", "file"), url=v, format=fs.get("format", ""), role=fs.get("role", "extra"), name=fs.get("name", "")))
        if isinstance(doc, dict) and "_bytes" in doc:
            fs = (spec.get("files") or [{}])[0]
            files.append(OutputFile(kind=fs.get("kind", "file"), data=doc["_bytes"], mime=doc.get("_mime", ""), format=fs.get("format", ""), role="primary"))
        if spec.get("collect") and not files:
            files = collect_files(doc, ctx.capability)
        seen_primary = False
        for f in files:  # the first primary that is present wins; later ones are fallbacks
            if f.role == "primary":
                if seen_primary:
                    f.role = "extra"
                seen_primary = True
        text = jget(doc, spec["text"], "") if spec.get("text") else ""
        prim = next((f for f in files if f.role == "primary"), None)
        cost = jget(doc, spec["cost"]) if spec.get("cost") else None
        return AdapterResult(
            text=str(text or ""),
            files=files,
            data={"vendor": doc} if spec.get("keep_raw") else {},
            vendor_ref=ref,
            produced={"format": prim.format if prim else ""},
            cost_usd=float(cost) if isinstance(cost, (int, float)) else None,
        )

    def invoke(self, ctx: CallContext) -> AdapterResult:
        flow = self._flow(ctx)
        if "request" not in flow:
            raise NotSupported(f"{self.id} runs {ctx.capability} asynchronously")
        t = self._tctx(ctx)
        doc = self._request(ctx, flow["request"], t, bool(flow["request"].get("passthrough")))
        return self._result(ctx, flow.get("result") or {"collect": True}, doc, f"{self.m['id']}")

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        flow = self._flow(ctx)
        if "submit" not in flow:
            return super().submit(ctx)
        step = flow["submit"]
        doc = self._request(ctx, step, self._tctx(ctx), bool(step.get("passthrough")))
        job_id = jget(doc, step.get("id", "$.id"))
        if job_id in (None, ""):
            raise VendorError(f"{self.id}: submit response has no job id at {step.get('id', '$.id')}")
        return {"id": job_id, "submit": doc if step.get("keep_submit") else None}

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        if "_inline" in handle:
            return super().poll(ctx, handle)
        flow = self._flow(ctx)
        step = flow["poll"]
        doc = self._request(ctx, step, self._tctx(ctx, handle))
        raw_state = str(jget(doc, step.get("state", "$.status"), "") or "").lower()
        states = {k: [s.lower() for s in v] for k, v in STATE_DEFAULTS.items()}
        for k, v in (step.get("states") or {}).items():
            states[k] = [str(s).lower() for s in v] + states.get(k, [])
        state = next((k for k in ("succeeded", "failed", "cancelled", "running", "queued") if raw_state in states[k]), "running")
        prog = jget(doc, step["progress"]) if step.get("progress") else None
        msg = jget(doc, step["message"], "") if step.get("message") else raw_state
        progress = float(prog) / (100.0 if isinstance(prog, (int, float)) and prog > 1 else 1.0) if isinstance(prog, (int, float)) else None
        err = VendorError(f"{self.id} job {state}: {msg}") if state == "failed" else None
        return Poll(state, progress, str(msg or ""), raw=doc, error=err)

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        if "_inline" in handle:
            return super().fetch(ctx, handle, poll)
        flow = self._flow(ctx)
        spec = flow.get("result") or {"collect": True}
        if spec.get("request"):
            doc = self._request(ctx, spec["request"], self._tctx(ctx, handle))
        else:
            doc = poll.raw
        return self._result(ctx, spec, doc, f"{self.m['id']}:{handle.get('id')}")

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        flow = (self.m.get("capabilities") or {}).get(ctx.capability) or {}
        if flow.get("cancel"):
            try:
                self._request(ctx, flow["cancel"], self._tctx(ctx, handle))
            except Exception:
                pass

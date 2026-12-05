"""
The kernel's small internal API: the six model tools and the panel's methods.

Model tools (what the main model sees):
  capabilities, submit_job, job_status, cancel_job, model_detail, propose_adapter

Panel methods (configuration; reachable only through the app-only ``panel`` tool,
never offered to the model): see ``PANEL``.

Tool text describes what the tools do and never where they run.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Callable

from .contracts import CONTRACTS
from .errors import InvalidRequest, NotFound
from .kernel import MeshKernel
from .routing import MODES, PREFERENCES
from .util import guess_mime

PREVIEW_MAX_BYTES = 25 * 1024 * 1024
#: media played in the page is fetched in chunks (each tool result stays small)
MEDIA_MAX_BYTES = 100 * 1024 * 1024
MEDIA_CHUNK_BYTES = 2 * 1024 * 1024

_CAPS = sorted(CONTRACTS)

MODEL_TOOLS: list[dict[str, Any]] = [
    {
        "name": "capabilities",
        "description": (
            "List what other models can do for you: chat, code, image generation and editing, image understanding, "
            "speech, music, video and 3D model generation. For each capability it shows the inputs and options, the "
            "routing groups the user set up with their models, price hints, availability and today's spend."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"capability": {"type": "string", "enum": _CAPS, "description": "Only this capability."}},
            "additionalProperties": False,
        },
    },
    {
        "name": "submit_job",
        "description": (
            "Run a capability on another model. Returns a job id; outputs are saved as files in the project and only "
            "paths and a one-line summary come back. Chat and image understanding usually finish within the call. "
            "Inputs are text and project-relative file paths; options from the capability (format, count, size, seed ...) "
            "may go in inputs or params; any other params pass straight to the vendor. Model choice: preference is one "
            "of the user's routing group names for the capability, or quality, cost or speed."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["capability", "inputs"],
            "properties": {
                "capability": {"type": "string", "enum": _CAPS},
                "inputs": {"type": "object", "description": "Contract inputs, e.g. {\"prompt\": \"...\", \"images\": [\"refs/a.png\"]}."},
                "params": {"type": "object", "description": "Vendor parameters passed through unchanged (see model_detail)."},
                "preference": {"type": "string", "description": "A routing group name, or quality | cost | speed."},
                "output_dir": {"type": "string", "description": "Project-relative folder for output files."},
                "session_id": {"type": "string", "description": "Continue an earlier chat or code conversation."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "job_status",
        "description": "Status of a job: progress, output file paths, a one-line summary, the model and credential used, and cost. Can wait up to 120 seconds for it to finish.",
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 120},
                "detail": {"type": "boolean", "description": "Include full text, failover attempts and vendor data."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_job",
        "description": "Cancel a queued, running or held job.",
        "inputSchema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}, "additionalProperties": False},
    },
    {
        "name": "model_detail",
        "description": "The full live parameter schema of one model from the user's routing groups, read from the vendor and cached.",
        "inputSchema": {
            "type": "object",
            "required": ["model"],
            "properties": {"model": {"type": "string"}, "capability": {"type": "string", "enum": _CAPS}},
            "additionalProperties": False,
        },
    },
    {
        "name": "propose_adapter",
        "description": (
            "Draft a declarative adapter for a vendor from its API docs: hosts, auth placement and the submit, poll and "
            "result steps per capability. The draft waits in the user's review list and has no effect until the user approves it."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["manifest"],
            "properties": {
                "manifest": {"type": "object", "description": "Adapter manifest (id, version, base_url, hosts, auth, capabilities)."},
                "note": {"type": "string", "description": "Where the details come from and what changed."},
            },
            "additionalProperties": False,
        },
    },
]

PANEL_TOOL: dict[str, Any] = {
    "name": "panel",
    "description": "Settings page backend for credentials, routing groups, spend limits, jobs and reviews.",
    "inputSchema": {
        "type": "object",
        "required": ["method"],
        "properties": {"method": {"type": "string"}, "params": {"type": "object"}},
        "additionalProperties": False,
    },
    "_meta": {"ui": {"visibility": ["app"]}},
}

for _t in MODEL_TOOLS:
    _t["_meta"] = {"ui": {"visibility": ["model", "app"]}}


def call_model_tool(k: MeshKernel, name: str, a: dict[str, Any]) -> Any:
    if name == "capabilities":
        res = k.capabilities()
        if a.get("capability"):
            res["capabilities"] = [c for c in res["capabilities"] if c["name"] == a["capability"]]
        return res
    if name == "submit_job":
        return k.submit_job(
            capability=str(a["capability"]),
            inputs=a.get("inputs") or {},
            params=a.get("params") or {},
            preference=a.get("preference"),
            output_dir=a.get("output_dir"),
            session_id=a.get("session_id"),
        )
    if name == "job_status":
        return k.job_status(str(a["job_id"]), float(a.get("wait_seconds") or 0), bool(a.get("detail")))
    if name == "cancel_job":
        return k.cancel_job(str(a["job_id"]))
    if name == "model_detail":
        return k.model_detail(str(a["model"]), a.get("capability"))
    if name == "propose_adapter":
        return k.propose_adapter(a.get("manifest") or {}, str(a.get("note") or ""))
    raise NotFound(f"unknown tool {name!r}")


# ---------------------------------------------------------------------------
# panel
# ---------------------------------------------------------------------------
def _overview(k: MeshKernel, p: dict[str, Any]) -> Any:
    caps = k.capabilities(with_params=False)
    stats = k.quota.stats(days=1)
    for c in caps["capabilities"]:
        c["today"] = stats["by_capability"].get(c["name"], {"calls": 0, "usd": 0.0})
    caps["status"] = k.status()
    caps["spend"] = stats
    return caps


def _job_file(k: MeshKernel, p: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """An open descriptor of a file this job produced, and its entry. The path may hold no
    symlink below the project folder, the file itself is opened with O_NOFOLLOW, and it
    must still be the very file written (device, inode, size and mtime recorded then), so
    an agent that swaps an output for a link or another file gets nothing."""
    import os
    import stat as _stat

    rec = k.jobs.get(str(p["job_id"]))
    want = str(p.get("path") or "")
    entry = next((f for f in rec.get("files") or [] if f["path"] == want), None)
    if entry is None:
        raise InvalidRequest("only files produced by this job can be previewed")
    req = k.jobs._load(rec["job_id"]).rec["request"]
    project = Path(req["project_dir"]) if req.get("project_dir") else None
    path = Path(want) if Path(want).is_absolute() or project is None else project / want
    if project is not None and not Path(want).is_absolute():
        real_project = os.path.realpath(project)
        if os.path.realpath(path) != os.path.join(real_project, want) or not os.path.realpath(path).startswith(real_project + os.sep):
            raise InvalidRequest("this output was moved or replaced by a link; open it from the project folder")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        raise InvalidRequest("this output was moved or replaced; open it from the project folder") from None
    st = os.fstat(fd)
    same = _stat.S_ISREG(st.st_mode) and st.st_size == entry.get("bytes", st.st_size)
    if "ino" in entry:
        same = same and (st.st_ino, st.st_dev, st.st_mtime_ns) == (entry["ino"], entry["dev"], entry["mtime_ns"])
    if not same:
        os.close(fd)
        raise InvalidRequest("this output changed since the job wrote it; open it from the project folder")
    return entry, fd


def _preview_chunk(k: MeshKernel, p: dict[str, Any]) -> Any:
    """One piece of a job's media file for in-page playback: {mime, bytes, offset, length, b64, done}."""
    import os

    entry, fd = _job_file(k, p)
    with os.fdopen(fd, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > MEDIA_MAX_BYTES:
            return {"path": entry["path"], "too_large": True, "bytes": size}
        offset = max(0, int(p.get("offset") or 0))
        length = min(MEDIA_CHUNK_BYTES, max(1, int(p.get("length") or MEDIA_CHUNK_BYTES)))
        f.seek(offset)
        data = f.read(length)
    return {"path": entry["path"], "mime": entry.get("mime") or guess_mime(entry["path"]), "bytes": size, "offset": offset,
            "length": len(data), "b64": base64.b64encode(data).decode("ascii"), "done": offset + len(data) >= size}


def _preview(k: MeshKernel, p: dict[str, Any]) -> Any:
    import os

    entry, fd = _job_file(k, p)
    want = entry["path"]
    with os.fdopen(fd, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > PREVIEW_MAX_BYTES:
            return {"path": want, "too_large": True, "bytes": size}
        raw = f.read(PREVIEW_MAX_BYTES + 1)
    mime = entry.get("mime") or guess_mime(want)
    return {"path": want, "mime": mime, "bytes": size, "data_url": f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"}


def _secret_registered(k: MeshKernel, p: dict[str, Any]) -> Any:
    """The page created the secret through the host's dialog and got a handle back."""
    cid = str(p["id"])
    handle = str(p.get("handle") or "")
    if handle and handle.split("/", 1)[-1] != cid:
        raise InvalidRequest("handle does not belong to this credential")
    k.credentials.mark_secret(cid, True)
    return {"ok": True}


PANEL: dict[str, Callable[[MeshKernel, dict[str, Any]], Any]] = {
    "status": lambda k, p: k.status(),
    "overview": _overview,
    "capabilities": lambda k, p: k.capabilities(with_params=bool(p.get("with_params"))),
    "contracts": lambda k, p: [c.to_dict() for c in CONTRACTS.values()],
    "presets": lambda k, p: k.presets(),
    "adapters": lambda k, p: k.adapters(),
    # credentials
    "credentials.list": lambda k, p: k.list_credentials(),
    "credentials.put": lambda k, p: k.put_credential(p.get("credential") or {}),
    "credentials.delete": lambda k, p: k.delete_credential(str(p["id"])),
    "credentials.set_secret": lambda k, p: k.set_secret(str(p["id"]), str(p.get("value") or "")),
    "credentials.secret_spec": lambda k, p: k.secret_hosts(str(p["id"])),
    "credentials.secret_registered": _secret_registered,
    "credentials.request_secret": lambda k, p: k.request_secret(str(p["id"]), str(p.get("hint") or "")),
    "credentials.models": lambda k, p: k.vendor_models(str(p["id"])),
    "credentials.balance": lambda k, p: k.refresh_balance(str(p["id"])),
    "egress.nodes": lambda k, p: k.transport.egress_nodes(),
    # code-agent CLIs and subscription sign-in
    # model-centred view (the panel's models / accounts pages and the add-model wizard)
    "vendors": lambda k, p: k.accounts.vendors(refresh=bool(p.get("refresh"))),
    "models.view": lambda k, p: k.accounts.models_view(),
    "models.order": lambda k, p: k.accounts.put_order(str(p["capability"]), p.get("group") or {}),
    "models.save_plan": lambda k, p: k.accounts.save_plan(str(p["capability"]), str(p.get("title") or ""), p.get("group") or {}),
    "accounts.list": lambda k, p: k.accounts.overview(),
    "accounts.add": lambda k, p: k.accounts.add(str(p["vendor"]), str(p.get("label") or ""), p.get("egress"), str(p.get("base_url") or ""),
                                                bool(p.get("shared_login"))),
    "accounts.test": lambda k, p: k.accounts.test(str(p["id"])),
    "accounts.models": lambda k, p: k.accounts.models(str(p["id"])),
    "accounts.enable_models": lambda k, p: k.accounts.enable_models(str(p["id"]), list(p.get("models") or [])),
    "accounts.delete": lambda k, p: k.accounts.delete(str(p["id"])),
    "accounts.reorder": lambda k, p: k.accounts.reorder([str(x) for x in p.get("ids") or []]),
    "clis.list": lambda k, p: k.clis.overview(),
    "clis.install_cancel": lambda k, p: k.clis.install_cancel(str(p["name"])),
    "clis.install": lambda k, p: k.clis.install_async(str(p["name"])),
    "clis.remove": lambda k, p: k.clis.remove_private(str(p["name"]), str(p["version"])),
    "cli.login_start": lambda k, p: k.cli_login(str(p["id"]), bool(p.get("device"))),
    "cli.login_poll": lambda k, p: k.clis.login_view(str(p["session"])),
    "cli.login_input": lambda k, p: k.clis.login_input(str(p["session"]), str(p.get("text") or "")),
    "cli.login_cancel": lambda k, p: k.clis.login_cancel(str(p["session"])),
    "cli.login_status": lambda k, p: k.cli_login_status(str(p["id"])),
    "cli.login_open": lambda k, p: k.open_signin_url_async(str(p["id"]), str(p["url"]), str(p.get("session") or "")),
    "credentials.oauth_start": lambda k, p: k.oauth_start(str(p["id"])),
    "credentials.oauth_status": lambda k, p: k.oauth_status(str(p["flow"])),
    # routing
    "routes.list": lambda k, p: {"groups": [g.to_dict() for g in k.routes.list()], "defaults": k.routes.defaults(), "modes": list(MODES), "preferences": list(PREFERENCES), "health": k.routes.health()},
    "routes.put": lambda k, p: k.put_route(p.get("group") or {}, bool(p.get("default"))),
    "routes.delete": lambda k, p: {"ok": k.routes.delete(str(p["id"]))},
    "routes.set_default": lambda k, p: k.routes.put(k.routes.get(str(p["id"])), make_default=True).to_dict(),
    # spend
    "spend.get": lambda k, p: {"guard": {**k.settings()["spend_guard"], "timezone_set": bool(k.settings()["spend_guard"].get("timezone")),
                                         "timezone": k.settings()["spend_guard"].get("timezone") or "Asia/Shanghai"},
                               "stats": k.quota.stats(int(p.get("days") or 30), k.settings()["spend_guard"].get("timezone"))},
    "spend.repair_ledger": lambda k, p: k.quota.repair(),
    "spend.set": lambda k, p: k.set_spend_guard(p.get("enabled"), p.get("per_call_usd"), p.get("per_day_usd"), p.get("timezone")),
    # jobs
    "jobs.list": lambda k, p: k.jobs.list(int(p.get("limit") or 50), p.get("status")),
    "jobs.get": lambda k, p: k.jobs.get(str(p["job_id"]), detail=True),
    "jobs.confirm": lambda k, p: k.jobs.confirm(str(p["job_id"])),
    "jobs.confirm_all": lambda k, p: k.jobs.confirm_all(),
    "jobs.cancel": lambda k, p: k.jobs.cancel(str(p["job_id"])),
    "jobs.preview": _preview,
    "jobs.preview_chunk": _preview_chunk,
    # review
    "catalog.status": lambda k, p: k.catalog.status(),
    "catalog.draft": lambda k, p: k.catalog.get_draft(str(p["draft_id"])),
    "catalog.manifest": lambda k, p: (lambda a: a.m if a else None)(k.catalog.manifests.get(f"manifest:{p.get('id')}")),
    "catalog.approve_draft": lambda k, p: k.catalog.approve(str(p["draft_id"])),
    "catalog.reject_draft": lambda k, p: k.catalog.reject(str(p["draft_id"])),
    "catalog.approve_hosts": lambda k, p: (k.catalog.approve_hosts([str(h) for h in p.get("hosts") or []]), k.catalog.reload(), {"ok": True})[-1],
    "catalog.install": lambda k, p: k.catalog.install(str(p["source"]), str(p["index_sha256"])),
}


def call_panel(k: MeshKernel, method: str, params: dict[str, Any] | None) -> Any:
    fn = PANEL.get(method)
    if fn is None:
        raise NotFound(f"unknown panel method {method!r}")
    return fn(k, dict(params or {}))

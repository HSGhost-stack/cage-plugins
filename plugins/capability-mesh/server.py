#!/usr/bin/env python3
"""
Capability Mesh MCP server: newline-delimited JSON-RPC 2.0 over stdin/stdout,
Python standard library only. Tool calls run on a thread pool so a long
job_status wait never blocks the panel or a cancel.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mesh_kernel.api import MODEL_TOOLS, PANEL_TOOL, call_model_tool, call_panel  # noqa: E402
from mesh_kernel.errors import MeshError  # noqa: E402
from mesh_kernel.kernel import PLUGIN_NAME, VERSION, MeshKernel  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
_OUT = threading.Lock()


def state_dir() -> Path:
    custom = os.environ.get("CAPABILITY_MESH_STATE_DIR", "").strip()
    return Path(custom).expanduser() if custom else Path.home() / f".{PLUGIN_NAME}"


def send(obj: dict[str, Any]) -> None:
    with _OUT:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()


class Server:
    def __init__(self, kernel_factory) -> None:
        self._factory = kernel_factory
        self._kernel: MeshKernel | None = None
        self._klock = threading.Lock()

    @property
    def kernel(self) -> MeshKernel:
        with self._klock:
            if self._kernel is None:
                self._kernel = self._factory()
            return self._kernel

    def tool(self, req_id: Any, name: str, args: dict[str, Any]) -> None:
        try:
            if name == PANEL_TOOL["name"]:
                result = call_panel(self.kernel, str(args.get("method") or ""), args.get("params") or {})
            else:
                result = call_model_tool(self.kernel, name, args)
            send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=1)}], "isError": False}})
        except MeshError as exc:
            send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": json.dumps({"error": exc.to_dict()}, ensure_ascii=False)}], "isError": True}})
        except Exception as exc:
            send({"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": f"Error: {exc.__class__.__name__}: {exc}"}], "isError": True}})

    def handle(self, msg: dict[str, Any], pool: concurrent.futures.ThreadPoolExecutor) -> None:
        rid, method, params = msg.get("id"), msg.get("method", ""), msg.get("params") or {}
        if rid is None:
            return
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION), "capabilities": {"tools": {}}, "serverInfo": {"name": PLUGIN_NAME, "version": VERSION}}})
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": MODEL_TOOLS + [PANEL_TOOL]}})
        elif method == "tools/call":
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            pool.submit(self.tool, rid, str(params.get("name") or ""), args)
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})


def main() -> None:
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--project-dir", default="")
    known, _ = ap.parse_known_args()
    project = known.project_dir.strip()
    if project in ("${PROJECT_DIR}", ""):
        project = os.environ.get("PROJECT_DIR", "") or ""

    def factory() -> MeshKernel:
        k = MeshKernel(state_dir(), project_dir=project or None)
        start = getattr(k.transport, "start_events", None)
        if start:
            try:
                start()
            except MeshError:
                pass
        return k

    server = Server(factory)
    with concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="mesh-rpc") as pool:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict):
                server.handle(msg, pool)


if __name__ == "__main__":
    main()

"""MCP server surface, 3D conversion, CLI code adapter."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import PLUGIN, standalone_kernel, tiny_glb

from mesh_kernel.convert import ConverterRegistry, glb_to_gltf, gltf_to_glb, read_glb

RESERVED = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")


def stdio(requests, env_extra=None):
    env = {**os.environ, "CAPABILITY_MESH_STATE_DIR": tempfile.mkdtemp(), "AGENT_MESH_SECRET_BACKEND": "memory", **(env_extra or {})}
    env.pop("PLUGIN_PLATFORM_TOKEN", None)
    run = subprocess.run([sys.executable, "-B", str(PLUGIN / "server.py")], input="".join(json.dumps(r) + "\n" for r in requests).encode(),
                         capture_output=True, check=True, timeout=60, env=env)
    return {m["id"]: m for m in map(json.loads, run.stdout.splitlines())}


class ServerTests(unittest.TestCase):
    def test_tool_surface(self) -> None:
        out = stdio([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "capabilities", "arguments": {"capability": "3d.generate"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "panel", "arguments": {"method": "status"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "submit_job", "arguments": {"capability": "3d.generate", "inputs": {"prompt": "x"}}}},
        ])
        self.assertEqual(out[1]["result"]["serverInfo"]["name"], "capability-mesh")
        tools = out[2]["result"]["tools"]
        model_tools = [t["name"] for t in tools if "model" in t["_meta"]["ui"]["visibility"]]
        self.assertEqual(model_tools, ["capabilities", "submit_job", "job_status", "cancel_job", "model_detail", "propose_adapter"])
        panel = next(t for t in tools if t["name"] == "panel")
        self.assertEqual(panel["_meta"]["ui"]["visibility"], ["app"], "configuration is never offered to the model")
        for t in tools:
            text = json.dumps({k: t[k] for k in ("name", "description", "inputSchema")}, ensure_ascii=False).lower()
            words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", text))
            for w in RESERVED:
                self.assertFalse((w in text) if (" " in w or not w.isascii()) else (w in words), f"{t['name']} mentions {w}")
        caps = json.loads(out[3]["result"]["content"][0]["text"])
        self.assertEqual(caps["capabilities"][0]["name"], "3d.generate")
        self.assertEqual(json.loads(out[4]["result"]["content"][0]["text"])["transport"]["name"], "standalone")
        err = out[5]["result"]
        self.assertTrue(err["isError"])
        self.assertIn("no routing group", err["content"][0]["text"])


class ConvertTests(unittest.TestCase):
    def test_glb_gltf_roundtrip(self) -> None:
        d = Path(tempfile.mkdtemp())
        src = d / "a.glb"
        src.write_bytes(tiny_glb())
        gltf, binp = glb_to_gltf(src, d / "out", "a")
        self.assertEqual(json.loads(gltf.read_text())["buffers"][0]["uri"], "a.bin")
        back = gltf_to_glb(gltf, d / "back.glb")
        doc1, bin1 = read_glb(src.read_bytes())
        doc2, bin2 = read_glb(back.read_bytes())
        self.assertEqual(bin1, bin2[: len(bin1)])
        self.assertEqual(doc1["images"], doc2["images"])
        reg = ConverterRegistry(d)
        self.assertEqual(reg.targets(), {"glb": ["gltf"], "gltf": ["glb"]})
        with self.assertRaises(Exception):
            reg.convert(src, "fbx", d, "a")

    def test_command_converter_from_config(self) -> None:
        d = Path(tempfile.mkdtemp())
        (d / "converters.json").write_text(json.dumps({"converters": [{"name": "copy", "from": ["glb"], "to": ["fbx"], "argv": ["cp", "{src}", "{dst}"]}]}))
        src = d / "a.glb"
        src.write_bytes(tiny_glb())
        out = ConverterRegistry(d).convert(src, "fbx", d / "o", "a")
        self.assertEqual(out[0].name, "a.fbx")


class CliAdapterTests(unittest.TestCase):
    def test_codex_cli_job_and_session(self) -> None:
        bindir = Path(tempfile.mkdtemp())
        fake = bindir / "codex"
        fake.write_text("#!/bin/sh\n"
                        "echo \"$@\" > \"$(dirname \"$0\")/args.txt\"\n"
                        "echo '{\"type\":\"thread.started\",\"thread_id\":\"th-42\"}'\n"
                        "echo '{\"type\":\"item.completed\",\"item\":{\"type\":\"agent_message\",\"text\":\"Added the import script.\"}}'\n"
                        "echo '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":10}}'\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        project = Path(tempfile.mkdtemp())
        k, _ = standalone_kernel([], project=project)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "codex-1", "adapter": "codex_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        k.put_route({"id": "coder", "capability": "code", "allow_write": True, "members": [{"credential": "codex-1", "model": "gpt-5-codex"}]})
        j = k.submit_job("code", {"task": "write an importer", "sandbox": "workspace-write"})
        done = k.job_status(j["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual(done["text"], "Added the import script.")
        args = (bindir / "args.txt").read_text()
        self.assertIn("exec --json --skip-git-repo-check -s workspace-write -m gpt-5-codex -- write an importer", args)
        j2 = k.submit_job("code", {"task": "now add tests"}, session_id=done["session_id"])
        k.job_status(j2["job_id"], wait_seconds=30)
        self.assertIn("exec resume --json --skip-git-repo-check -s read-only -m gpt-5-codex -- th-42 now add tests", (bindir / "args.txt").read_text(), "continues the agent's own thread")


if __name__ == "__main__":
    unittest.main()

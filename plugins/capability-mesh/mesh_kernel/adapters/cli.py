"""
Code-tier adapters: local CLI coding agents that run on a subscription login.

Each run is a subprocess prepared by ``Transport.prepare_cli`` so the
credential's login token (released or from the local keyring) and its egress
node apply. The account's own config folder can be chosen per credential with
``extra.home`` (CODEX_HOME / CLAUDE_CONFIG_DIR).

Sessions: the result carries the agent's own session/thread id; passing it back
as ``session`` continues that conversation.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from ..errors import InvalidRequest, NotSupported, VendorError
from .base import Adapter, AdapterResult, CallContext, Poll

_PROCS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()


class CliAgentAdapter(Adapter):
    tier = "code"
    capabilities = ("code", "chat")
    binary = ""
    home_env = ""

    def resolve_bin(self, ctx: CallContext) -> str:
        b = str((ctx.credential.extra or {}).get("bin") or "") or shutil.which(self.binary) or ""
        if not b:
            raise NotSupported(f"{self.binary} is not installed on this machine")
        return b

    def build_argv(self, ctx: CallContext, binary: str, prompt: str) -> list[str]:  # pragma: no cover - abstract
        raise NotImplementedError

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:  # pragma: no cover - abstract
        raise NotImplementedError

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        prompt = ctx.inputs.get("task") or ctx.inputs.get("prompt") or ""
        if not prompt and ctx.inputs.get("messages"):
            prompt = "\n\n".join(f"{m.get('role')}: {m.get('content')}" for m in ctx.inputs["messages"])
        if not prompt:
            raise InvalidRequest("nothing to send to the agent")
        workspace = str(ctx.inputs.get("workspace") or (ctx.project_dir or ""))
        if workspace and not Path(workspace).is_dir():
            raise InvalidRequest(f"workspace {workspace!r} is not a folder")
        argv = self.build_argv(ctx, self.resolve_bin(ctx), prompt)
        env = dict(os.environ)
        home = str((ctx.credential.extra or {}).get("home") or "")
        if home and self.home_env:
            env[self.home_env] = os.path.expanduser(home)
        launch = ctx.transport.prepare_cli(ctx.credential, argv, env, workspace or None)
        out = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".out", delete=False)
        err = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".err", delete=False)
        proc = subprocess.Popen(launch.argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=launch.cwd, env=launch.env)
        key = f"{self.id}:{proc.pid}:{os.urandom(4).hex()}"
        with _LOCK:
            _PROCS[key] = {"proc": proc, "out": out.name, "err": err.name, "cleanup": launch.cleanup}
        return {"proc": key}

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        if "_inline" in handle:
            return super().poll(ctx, handle)
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry is None:
            return Poll("failed", message="agent process is gone (plugin restarted)", error=VendorError("agent process lost"))
        rc = entry["proc"].poll()
        if rc is None:
            return Poll("running", message="agent working")
        if rc != 0:
            msg = Path(entry["err"]).read_text(encoding="utf-8", errors="replace")[-600:] or f"exit code {rc}"
            self._drop(handle)
            return Poll("failed", message=msg, error=VendorError(f"{self.binary} failed: {msg}", retryable=False))
        return Poll("succeeded", 1.0)

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        if "_inline" in handle:
            return super().fetch(ctx, handle, poll)
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry is None:
            raise VendorError("agent output is gone")
        stdout = Path(entry["out"]).read_text(encoding="utf-8", errors="replace")
        self._drop(handle)
        text, session, usage = self.parse(stdout)
        return AdapterResult(text=text, session=session, usage=usage)

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry:
            p = entry["proc"]
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
            self._drop(handle)

    def _drop(self, handle: dict[str, Any]) -> None:
        with _LOCK:
            entry = _PROCS.pop(handle.get("proc", ""), None)
        if entry:
            for f in (entry["out"], entry["err"]):
                try:
                    os.unlink(f)
                except OSError:
                    pass
            try:
                entry["cleanup"]()
            except Exception:
                pass


class CodexCliAdapter(CliAgentAdapter):
    id = "codex_cli"
    title = "Codex CLI"
    binary = "codex"
    home_env = "CODEX_HOME"

    def build_argv(self, ctx: CallContext, binary: str, prompt: str) -> list[str]:
        sandbox = ctx.options.get("sandbox") or "read-only"
        argv = [binary, "exec"]
        session = ctx.inputs.get("session") or ""
        if session:
            argv += ["resume", session]
        argv += ["--json", "--skip-git-repo-check", "-s", sandbox]
        if ctx.model:
            argv += ["-m", ctx.model]
        if ctx.options.get("reasoning_effort"):
            argv += ["-c", f"model_reasoning_effort={ctx.options['reasoning_effort']}"]
        for k, v in (ctx.params or {}).items():
            argv += ["-c", f"{k}={json.dumps(v) if not isinstance(v, str) else v}"]
        return argv + [prompt]

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:
        text, thread, usage = "", "", {}
        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            t = ev.get("type", "")
            if t == "thread.started":
                thread = str(ev.get("thread_id") or thread)
            elif t == "item.completed" and (ev.get("item") or {}).get("type") in ("agent_message", "assistant_message"):
                text = str(ev["item"].get("text") or text)
            elif t == "turn.completed":
                usage = ev.get("usage") or usage
        return text or stdout.strip()[-4000:], thread, usage


class ClaudeCliAdapter(CliAgentAdapter):
    id = "claude_cli"
    title = "Claude CLI"
    binary = "claude"
    home_env = "CLAUDE_CONFIG_DIR"

    def build_argv(self, ctx: CallContext, binary: str, prompt: str) -> list[str]:
        argv = [binary, "-p", prompt, "--output-format", "json"]
        if ctx.capability == "code":
            mode = "acceptEdits" if ctx.options.get("sandbox") == "workspace-write" else "plan"
            argv += ["--permission-mode", mode]
        if ctx.model:
            argv += ["--model", ctx.model]
        if ctx.inputs.get("session"):
            argv += ["--resume", str(ctx.inputs["session"])]
        for k, v in (ctx.params or {}).items():
            flag = "--" + str(k).replace("_", "-")
            argv += [flag] if v is True else ([] if v is False else [flag, str(v)])
        return argv

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:
        try:
            obj = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return stdout.strip()[-4000:], "", {}
        usage = dict(obj.get("usage") or {})
        if obj.get("total_cost_usd") is not None:
            usage["cost_usd"] = obj["total_cost_usd"]
        return str(obj.get("result") or ""), str(obj.get("session_id") or ""), usage

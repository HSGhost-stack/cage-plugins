"""
Code-tier adapters: local CLI coding agents (Codex, Claude Code, Gemini CLI).

How a run is launched depends on the credential:

  official_client  (subscription) the vendor's CLI runs as-is with the
                   credential's own HOME, where it logged in by itself; under
                   the credential's network namespace when the platform offers
                   one. Mesh never reads or copies the token.
  inject           the CLI is pointed at Mesh's local gateway with a random
                   per-job key. The real key — an API-key credential named in
                   ``extra.upstream``, or this subscription's own OAuth token —
                   is added by the transport. The CLI process holds no secret.
                   It is not put into a namespace (it must reach the loopback
                   gateway); the gateway's own requests use the node.
  release          (CLIs that cannot change their base URL) the token is handed
                   to the CLI through ``Credential.cli``; visible in the
                   environment, marked so in the panel.
  api key / key + base URL credentials always use inject.

Each run's result carries the agent's own session id; passing the Mesh session
back continues it.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from ..errors import InvalidRequest, NotSupported, VendorError
from ..transport.base import BEARER, AuthSpec
from .base import Adapter, AdapterResult, CallContext, Poll

_PROCS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()

# where inject mode sends a protocol's traffic when the upstream credential has no base URL
PROTOCOL_DEFAULTS = {
    "openai": ("https://api.openai.com/v1", BEARER),
    "anthropic": ("https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}")),
    "gemini": ("https://generativelanguage.googleapis.com", AuthSpec("header", "x-goog-api-key", "{secret}")),
}


class CliAgentAdapter(Adapter):
    tier = "code"
    capabilities = ("code", "chat")
    cli_name = ""
    #: wired by the kernel
    clis: Any = None
    gateway: Any = None
    kernel: Any = None

    # ---- declarations ----
    def describe(self) -> dict[str, Any]:
        d = super().describe()
        d["cli"] = self.cli_name
        return d

    def auth(self, credential):  # the CLI itself never gets a secret from here
        return None

    def mode_of(self, ctx: CallContext) -> str:
        c = ctx.credential
        if c.kind != "subscription":
            return "inject"
        return c.mode or (self.clis.spec(self.cli_name).get("default_mode") if self.clis else "official_client") or "official_client"

    def supports(self, capability, model, options, credential, schemas) -> dict[str, Any]:
        sup = super().supports(capability, model, options, credential, schemas)
        if not sup.get("ok") or self.clis is None:
            return sup
        spec = self.clis.spec(self.cli_name)
        mode = credential.mode or spec.get("default_mode") if credential.kind == "subscription" else "inject"
        if mode not in (spec.get("modes") or []) + ["release"]:
            return {"ok": False, "reason": f"{spec.get('title')} does not support {mode} mode"}
        if mode == "inject" and not spec.get("gateway"):
            return {"ok": False, "reason": f"{spec.get('title')} cannot be pointed at the local gateway"}
        return sup

    # ---- build the command ----
    def build_argv(self, ctx: CallContext, prompt: str) -> list[str]:  # pragma: no cover - abstract
        raise NotImplementedError

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:  # pragma: no cover - abstract
        raise NotImplementedError

    def _upstream(self, ctx: CallContext, protocol: str):
        """(credential, base URL, AuthSpec, extra headers) the gateway forwards to."""
        c = ctx.credential
        up_id = str((c.extra or {}).get("upstream") or "")
        if up_id:
            up = self.kernel.credentials.get(up_id)
            a = self.kernel.adapter(up.adapter)
            base = a.base(up) if hasattr(a, "base") else (up.base_url or PROTOCOL_DEFAULTS[protocol][0])
            return up, base, a.auth(up), {}
        if c.kind == "subscription":
            recipe = self.kernel.oauth_recipe_for(self.cli_name)
            if not recipe:
                raise NotSupported(f"{self.title} has no sign-in recipe for inject mode; use official-client mode")
            headers = {}
            acct = (c.extra or {}).get("account_id")
            if acct and recipe.get("account_header"):
                headers[recipe["account_header"]] = str(acct)
            return c, recipe["api_base"], BEARER, headers
        default_base, default_auth = PROTOCOL_DEFAULTS[protocol]
        base = c.base_url or default_base
        if protocol == "openai" and c.base_url and not c.base_url.rstrip("/").endswith(("/v1",)):
            base = c.base_url.rstrip("/") + "/v1"
        return c, base, default_auth, {}

    def submit(self, ctx: CallContext) -> dict[str, Any]:
        if self.clis is None:
            raise NotSupported("CLI support is not wired")
        spec = self.clis.spec(self.cli_name)
        prompt = ctx.inputs.get("task") or ctx.inputs.get("prompt") or ""
        if not prompt and ctx.inputs.get("messages"):
            prompt = "\n\n".join(f"{m.get('role')}: {m.get('content')}" for m in ctx.inputs["messages"])
        if not prompt:
            raise InvalidRequest("nothing to send to the agent")
        workspace = str(ctx.inputs.get("workspace") or (ctx.project_dir or ""))
        if workspace and not Path(workspace).is_dir():
            raise InvalidRequest(f"workspace {workspace!r} is not a folder")
        mode = self.mode_of(ctx)
        env = dict(os.environ)
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "PLUGIN_PLATFORM_TOKEN", "PLUGIN_PLATFORM_URL", "PLUGIN_PLATFORM_SOCKET"):
            env.pop(k, None)
        env.update(self.clis.prepare_home(self.cli_name, ctx.credential, ctx.transport.name == "platform"))
        argv = self.clis.argv_for(self.cli_name, ctx.credential) + self.build_argv(ctx, prompt)
        gw_key = ""
        if mode == "inject":
            g = spec.get("gateway")
            if not g:
                raise NotSupported(f"{spec.get('title')} cannot be pointed at the local gateway")
            up, base, auth, headers = self._upstream(ctx, g["protocol"])
            url, gw_key = self.gateway.open(up, base, auth, extra_headers=headers)
            subst = lambda v: v.replace("{base}", url).replace("{key}", gw_key)  # noqa: E731
            argv = argv[:1] + [subst(a) for a in g.get("args") or []] + argv[1:]
            env.update({k: subst(v) for k, v in (g.get("env") or {}).items()})
            cleanup = lambda: None  # noqa: E731
            launch_argv, launch_env, cwd = argv, env, workspace or None
        else:
            launch = ctx.transport.prepare_cli(ctx.credential, argv, env, workspace or None)
            launch_argv, launch_env, cwd, cleanup = launch.argv, launch.env, launch.cwd, launch.cleanup
        out = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".out", delete=False)
        err = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".err", delete=False)
        proc = subprocess.Popen(launch_argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=cwd, env=launch_env)
        key = f"{self.id}:{proc.pid}:{os.urandom(4).hex()}"
        with _LOCK:
            _PROCS[key] = {"proc": proc, "out": out.name, "err": err.name, "cleanup": cleanup, "gw_key": gw_key}
        return {"proc": key, "mode": mode}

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
            return Poll("failed", message=msg, error=VendorError(f"{self.title} failed: {msg}", retryable=False))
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
        res = AdapterResult(text=text, session=session, usage=usage)
        res.notes.append(f"ran in {handle.get('mode')} mode")
        return res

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
            if entry.get("gw_key") and self.gateway is not None:
                self.gateway.close_session(entry["gw_key"])
            try:
                entry["cleanup"]()
            except Exception:
                pass


class CodexCliAdapter(CliAgentAdapter):
    id = "codex_cli"
    title = "Codex CLI"
    cli_name = "codex"

    def build_argv(self, ctx: CallContext, prompt: str) -> list[str]:
        sandbox = ctx.options.get("sandbox") or "read-only"
        argv = ["exec"]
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
    title = "Claude Code"
    cli_name = "claude"

    def build_argv(self, ctx: CallContext, prompt: str) -> list[str]:
        argv = ["-p", prompt, "--output-format", "json"]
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


class GeminiCliAdapter(CliAgentAdapter):
    id = "gemini_cli"
    title = "Gemini CLI"
    cli_name = "gemini"

    def build_argv(self, ctx: CallContext, prompt: str) -> list[str]:
        argv = ["-p", prompt, "--output-format", "json"]
        if ctx.capability == "code" and ctx.options.get("sandbox") == "workspace-write":
            argv += ["--approval-mode", "auto_edit"]
        if ctx.model:
            argv += ["-m", ctx.model]
        for k, v in (ctx.params or {}).items():
            flag = "--" + str(k).replace("_", "-")
            argv += [flag] if v is True else ([] if v is False else [flag, str(v)])
        return argv

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:
        try:
            obj = json.loads(stdout.strip()[stdout.strip().find("{"):])
        except ValueError:
            return stdout.strip()[-4000:], "", {}
        return str(obj.get("response") or obj.get("result") or ""), str(obj.get("session_id") or ""), dict(obj.get("stats") or {})

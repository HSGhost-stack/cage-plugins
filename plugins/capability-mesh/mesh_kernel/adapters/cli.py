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

import hashlib
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..errors import AgentFailed, InvalidRequest, NotSupported
from ..transport.base import BEARER, AuthSpec
from ..util import child_env
from .base import Adapter, AdapterResult, CallContext, Poll

_PROCS: dict[str, dict[str, Any]] = {}
_LOCK = threading.Lock()
SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def checked_session(value: Any) -> str:
    s = str(value or "")
    if s and not SESSION_RE.fullmatch(s):
        raise InvalidRequest("session must be an opaque id of letters, digits, _ and -")
    return s


def checked_model(value: str) -> str:
    if value and not MODEL_RE.fullmatch(value):
        raise InvalidRequest(f"model name {value!r} is not allowed for a CLI agent")
    return value

# where inject mode sends a protocol's traffic when the upstream credential has no base URL
PROTOCOL_DEFAULTS = {
    "openai": ("https://api.openai.com/v1", BEARER),
    "anthropic": ("https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}")),
    "gemini": ("https://generativelanguage.googleapis.com", AuthSpec("header", "x-goog-api-key", "{secret}")),
}


class CliAgentAdapter(Adapter):
    tier = "code"
    capabilities = ("code", "chat", "vision")
    no_passthrough = True  # vendor params would become raw CLI flags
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
    def build_argv(self, ctx: CallContext, prompt: str, images: list[Path] | None = None) -> list[str]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def _prepare_images(ctx: CallContext) -> tuple[list[Path], Path | None]:
        """Resolve vision image inputs to local paths; download/decode remote or data URIs into a temp dir."""
        raw_imgs = ctx.inputs.get("images") or []
        if ctx.capability != "vision" or not raw_imgs:
            return [], None
        paths: list[Path] = []
        tmp_dir: Path | None = None
        try:
            for i, img in enumerate(raw_imgs):
                _url, local = ctx.resolve_file(img)
                if local is not None:
                    paths.append(local)
                    continue
                if tmp_dir is None:
                    tmp_dir = Path(tempfile.mkdtemp(prefix="mesh-vision-"))
                fname, data, mime = ctx.file_bytes(img)
                ext = Path(fname).suffix or (mimetypes.guess_extension(mime.split(";")[0].strip()) or ".png")
                if ext == ".jpe":
                    ext = ".jpg"
                dest = tmp_dir / f"image_{i}{ext}"
                dest.write_bytes(data)
                paths.append(dest)
            return paths, tmp_dir
        except BaseException:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def _workspace(ctx: CallContext) -> str:
        """The agent's working folder: the project, or a folder inside it."""
        if ctx.project_dir is None:
            if ctx.inputs.get("workspace"):
                raise InvalidRequest("workspace needs an active project folder")
            return ""
        root = Path(ctx.project_dir).resolve()
        want = ctx.inputs.get("workspace")
        p = (Path(want).expanduser() if want else root)
        p = (p if p.is_absolute() else root / p).resolve()
        if not p.is_relative_to(root):
            raise InvalidRequest("workspace must be inside the project folder")
        if not p.is_dir():
            raise InvalidRequest(f"workspace {want!r} is not a folder")
        return str(p)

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
        if ctx.inputs.get("system") and prompt:
            prompt = f"{ctx.inputs['system']}\n\n{prompt}"
        if not prompt:
            raise InvalidRequest("nothing to send to the agent")
        workspace = self._workspace(ctx)
        images, tmp_dir = self._prepare_images(ctx)
        mode = self.mode_of(ctx)
        env = child_env()
        try:
            env.update(self.clis.prepare_home(self.cli_name, ctx.credential, ctx.transport.name == "platform"))
            argv = self.clis.argv_for(self.cli_name, ctx.credential) + self.build_argv(ctx, prompt, images=images)
        except BaseException:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
        gw_key = ""
        forwarder = None
        if mode == "inject":
            g = spec.get("gateway")
            if not g:
                raise NotSupported(f"{spec.get('title')} cannot be pointed at the local gateway")
            up, base, auth, headers = self._upstream(ctx, g["protocol"])
            allowed = {ctx.model} if ctx.model else set(up.models or [])
            allowed |= set(ctx.aux_models or [])
            aliases = spec.get("model_aliases") or {}
            for m in list(allowed):  # the CLI may expand an alias the user typed into the full model id
                allowed |= set(aliases.get(m) or [])
            billed = up.kind not in ("subscription", "local")
            session_kw = dict(
                extra_headers=headers, allowed_models=allowed, protocol=g["protocol"],
                deny_hint=f"add it to the auxiliary models of member {ctx.credential.id}/{ctx.model or '(no model)'} on the routing-group page",
                pricer=(lambda m, i, o, cache_read=0, cache_write=0, _a=up.adapter: self.kernel.token_cost(_a, m, i, o, cache_read, cache_write))
                if billed else None,
                guard=(lambda cost, _j=ctx.job_id: self.kernel.job_cost_guard(_j, cost)) if billed else None,
                # the routing group's switches for vendor-side tools; betas and tool prices are catalog data
                vendor_tools=bool((ctx.group or {}).get("vendor_tools", True)),
                remote_mcp=bool((ctx.group or {}).get("remote_mcp", False)),
                extra_betas=[str(b) for b in g.get("anthropic_betas") or []],
                tool_prices={str(k): v for k, v in (g.get("tool_prices") or {}).items()},
            )
            node_bound = ctx.transport.name == "platform" and (ctx.credential.egress or {}).get("mode") == "node"
            if node_bound:
                # the whole CLI runs inside the credential's namespace: its gateway is a Unix
                # socket reached through a forwarder on the namespace's own loopback
                gw_dir = Path(self.clis.state) / "gw" / os.urandom(8).hex()
                prefix_path, gw_key, sock = self.gateway.open_unix(up, base, auth, gw_dir, **session_kw)
                try:
                    forwarder, port = self._start_forwarder(ctx, sock, hashlib.sha256(gw_key.encode()).hexdigest())
                except Exception:
                    self.gateway.close_session(gw_key)
                    raise
                url = f"http://127.0.0.1:{port}{prefix_path}"
            else:
                url, gw_key = self.gateway.open(up, base, auth, **session_kw)
            model = ctx.model or ""
            subst = lambda v: v.replace("{base}", url).replace("{key}", gw_key).replace("{model}", model)  # noqa: E731
            try:  # nothing opened above may outlive a failure here
                argv = argv[:1] + [subst(a) for a in g.get("args") or []] + argv[1:]
                env.update({k: subst(v) for k, v in (g.get("env") or {}).items()})
                if model:
                    # the CLI's background/small model is the member's model too (catalog data per CLI)
                    env.update({k: subst(v) for k, v in (g.get("model_env") or {}).items()})
                    self.clis.apply_settings(self.cli_name, ctx.credential, {k: v for k, v in (g.get("model_settings") or {}).items()}, model)
                if node_bound:
                    launch = ctx.transport.prepare_cli(ctx.credential, argv, env, workspace or None)
                    launch_argv, launch_env, cwd, cleanup = launch.argv, launch.env, launch.cwd, launch.cleanup
                else:
                    cleanup = lambda: None  # noqa: E731
                    launch_argv, launch_env, cwd = argv, env, workspace or None
            except BaseException:
                self.gateway.close_session(gw_key)
                if forwarder is not None:
                    _stop_group(forwarder)
                if tmp_dir is not None:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                raise
        else:
            launch = ctx.transport.prepare_cli(ctx.credential, argv, env, workspace or None)
            launch_argv, launch_env, cwd, cleanup = launch.argv, launch.env, launch.cwd, launch.cleanup
        out = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".out", delete=False)
        err = tempfile.NamedTemporaryFile(prefix="mesh-agent-", suffix=".err", delete=False)
        try:
            proc = subprocess.Popen(launch_argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=cwd, env=launch_env,
                                    start_new_session=True)
        except OSError as exc:
            if gw_key:
                self.gateway.close_session(gw_key)
            if forwarder is not None:
                _stop_group(forwarder)
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            cleanup()
            raise NotSupported(f"could not start {self.title}: {exc}") from None
        key = f"{self.id}:{proc.pid}:{os.urandom(4).hex()}"
        pidfile = self._pid_dir() / f"{proc.pid}.json"
        pidfile.write_text(json.dumps({"pid": proc.pid, "pgid": proc.pid, "argv0": launch_argv[0], "owner": os.getpid(), "started": time.time()}))
        with _LOCK:
            _PROCS[key] = {"proc": proc, "out": out.name, "err": err.name, "cleanup": cleanup, "gw_key": gw_key, "pidfile": str(pidfile),
                           "forwarder": forwarder, "tmp_dir": str(tmp_dir) if tmp_dir is not None else ""}
        return {"proc": key, "mode": mode}

    def _start_forwarder(self, ctx: CallContext, sock: str, key_hash: str) -> tuple[subprocess.Popen[bytes], int]:
        """bin/mesh-tcp-unix under the credential's netns prefix; returns it and its port.
        Its stdin carries the SHA-256 of the job's gateway key (first line), then stays open."""
        helper = Path(__file__).resolve().parents[2] / "bin" / "mesh-tcp-unix"
        launch = ctx.transport.prepare_cli(ctx.credential, [sys.executable, str(helper), sock], child_env(), None)
        proc = subprocess.Popen(launch.argv, env=launch.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            proc.stdin.write(key_hash.encode("ascii") + b"\n")  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        except OSError:
            pass
        line = [b""]
        t = threading.Thread(target=lambda: line.__setitem__(0, proc.stdout.readline()), daemon=True)  # type: ignore[union-attr]
        t.start()
        t.join(15)
        txt = line[0].strip().decode("ascii", "replace")
        if not txt.isdigit():
            _stop_group(proc)
            raise NotSupported("the gateway forwarder did not start inside the credential's namespace")
        pidfile = self._pid_dir() / f"{proc.pid}.json"
        pidfile.write_text(json.dumps({"pid": proc.pid, "pgid": proc.pid, "argv0": launch.argv[0], "owner": os.getpid(), "started": time.time()}))
        proc._mesh_pidfile = str(pidfile)  # type: ignore[attr-defined]
        return proc, int(txt)

    def _pid_dir(self) -> Path:
        d = Path(self.clis.state) / "agents"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def poll(self, ctx: CallContext, handle: dict[str, Any]) -> Poll:
        if "_inline" in handle:
            return super().poll(ctx, handle)
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry is None:
            return Poll("failed", message="agent process is gone (plugin restarted)",
                        error=AgentFailed("the agent's process was lost (plugin restarted); not re-run, check the workspace before retrying"))
        rc = entry["proc"].poll()
        stopped = self.gateway.stopped(entry["gw_key"]) if entry.get("gw_key") and self.gateway is not None else ""
        if stopped:
            self.cancel(ctx, handle)
            return Poll("failed", message=stopped, error=AgentFailed(f"stopped by the spend guard: {stopped}"))
        if rc is None:
            return Poll("running", message="agent working")
        if rc != 0:
            msg = Path(entry["err"]).read_text(encoding="utf-8", errors="replace")[-600:] or f"exit code {rc}"
            self._drop(handle)
            return Poll("failed", message=msg, error=AgentFailed(f"{self.title} failed: {msg}"))
        return Poll("succeeded", 1.0)

    def fetch(self, ctx: CallContext, handle: dict[str, Any], poll: Poll) -> AdapterResult:
        if "_inline" in handle:
            return super().fetch(ctx, handle, poll)
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry is None:
            raise AgentFailed("agent output is gone")
        stdout = Path(entry["out"]).read_text(encoding="utf-8", errors="replace")
        gw = self.gateway.close_session(entry["gw_key"]) if entry.get("gw_key") and self.gateway is not None else None
        self._drop(handle)
        text, session, usage = self.parse(stdout)
        if gw:
            usage = {**(usage or {}), "gateway": gw}
        res = AdapterResult(text=text, session=session, usage=usage)
        res.notes.append(f"ran in {handle.get('mode')} mode")
        return res

    def cancel(self, ctx: CallContext, handle: dict[str, Any]) -> None:
        with _LOCK:
            entry = _PROCS.get(handle.get("proc", ""))
        if entry:
            p = entry["proc"]
            if p.poll() is None:
                try:
                    os.killpg(p.pid, signal.SIGTERM)  # the whole process group the agent started
                    p.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except OSError:
                        pass
            self._drop(handle)

    def _drop(self, handle: dict[str, Any]) -> None:
        with _LOCK:
            entry = _PROCS.pop(handle.get("proc", ""), None)
        if entry:
            for f in (entry["out"], entry["err"], entry.get("pidfile", "")):
                try:
                    os.unlink(f)
                except OSError:
                    pass
            if entry.get("tmp_dir"):
                shutil.rmtree(entry["tmp_dir"], ignore_errors=True)
            if entry.get("forwarder") is not None:
                _stop_group(entry["forwarder"])
            if entry.get("gw_key") and self.gateway is not None:
                usage = self.gateway.close_session(entry["gw_key"])
                if usage and self.kernel is not None and (usage.get("cost_usd") or usage.get("requests")):
                    # a job that ended without a result (stopped, failed) still pays for its traffic
                    up = self.kernel.credentials.find(usage["credential"])
                    self.kernel.quota.record(usage["credential"], "code", usage.get("cost_usd"), usage, adapter=up.adapter if up else self.id)
            try:
                entry["cleanup"]()
            except Exception:
                pass


def _stop_group(proc: subprocess.Popen[Any]) -> None:
    """Stop a helper and its process group; forget its pid file."""
    try:
        if proc.stdin:
            proc.stdin.close()
    except OSError:
        pass
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
    pf = getattr(proc, "_mesh_pidfile", "")
    if pf:
        try:
            os.unlink(pf)
        except OSError:
            pass


def reap_orphans(state_dir: Path) -> list[int]:
    """Stop agent process groups left behind by a plugin process that died."""
    killed = []
    d = Path(state_dir) / "agents"
    if not d.is_dir():
        return killed
    for f in d.glob("*.json"):
        try:
            rec = json.loads(f.read_text())
            pid = int(rec["pid"])
            owner = int(rec.get("owner") or 0)
            if owner and owner != os.getpid() and Path(f"/proc/{owner}").exists():
                continue  # another live plugin process owns this agent
            alive = Path(f"/proc/{pid}").exists() if Path("/proc").is_dir() else True
            if alive:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[0].decode() if Path(f"/proc/{pid}/cmdline").exists() else rec.get("argv0")
                if cmd == rec.get("argv0"):
                    os.killpg(int(rec.get("pgid") or pid), signal.SIGTERM)
                    killed.append(pid)
        except (OSError, ValueError, KeyError):
            pass
        f.unlink(missing_ok=True)
    return killed


class CodexCliAdapter(CliAgentAdapter):
    id = "codex_cli"
    title = "Codex CLI"
    cli_name = "codex"

    def build_argv(self, ctx: CallContext, prompt: str, images: list[Path] | None = None) -> list[str]:
        # an explicit allow-list: no vendor params ever become flags
        sandbox = ctx.options.get("sandbox") or "read-only"
        session = checked_session(ctx.inputs.get("session"))
        argv = ["exec"] + (["resume"] if session else [])
        argv += ["--json", "--skip-git-repo-check", "-s", sandbox]
        if ctx.model:
            argv += ["-m", checked_model(ctx.model)]
        effort = ctx.options.get("reasoning_effort")
        if effort in EFFORTS:
            argv += ["-c", f'model_reasoning_effort="{effort}"']
        for img in images or []:
            argv += ["-i", str(img)]
        return argv + ["--"] + ([session] if session else []) + [prompt]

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

    def build_argv(self, ctx: CallContext, prompt: str, images: list[Path] | None = None) -> list[str]:
        argv = ["-p", "--output-format", "json"]
        mode = "acceptEdits" if ctx.options.get("sandbox") == "workspace-write" else "plan"
        argv += ["--permission-mode", mode]
        if ctx.model:
            argv += ["--model", checked_model(ctx.model)]
        session = checked_session(ctx.inputs.get("session"))
        if session:
            argv += ["--resume", session]
        if images:
            for d in dict.fromkeys(str(p.parent) for p in images):
                argv += ["--add-dir", d]
            refs = "\n".join(f"- {p}" for p in images)
            prompt = f"Inspect the following image file(s) before answering:\n{refs}\n\n{prompt}"
        return argv + ["--", prompt]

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

    def build_argv(self, ctx: CallContext, prompt: str, images: list[Path] | None = None) -> list[str]:
        argv = ["--output-format", "json", "--approval-mode", "auto_edit" if ctx.options.get("sandbox") == "workspace-write" else "default"]
        if ctx.model:
            argv += ["-m", checked_model(ctx.model)]
        if images:
            refs = "\n".join(f"@{p}" for p in images)
            prompt = f"{refs}\n\n{prompt}"
        return argv + ["--prompt=" + prompt]

    def parse(self, stdout: str) -> tuple[str, str, dict[str, Any]]:
        try:
            obj = json.loads(stdout.strip()[stdout.strip().find("{"):])
        except ValueError:
            return stdout.strip()[-4000:], "", {}
        return str(obj.get("response") or obj.get("result") or ""), str(obj.get("session_id") or ""), dict(obj.get("stats") or {})

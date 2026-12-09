"""Subscription credentials and code-agent CLIs: detection, private installs,
per-credential HOMEs, search registration, the local gateway, inject /
official-client runs and OAuth sign-in. No network, no real keys, never the
real HOME."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import stat
import tarfile
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from helpers import PLUGIN, standalone_kernel

from mesh_kernel.clis import CliManager, platform_key
from mesh_kernel.credentials import Credential
from mesh_kernel.errors import IntegrityError, InvalidRequest
from mesh_kernel.gateway import LocalGateway
from mesh_kernel.oauth import check_recipes, manifest_recipes
from mesh_kernel.transport import AuthSpec, HttpRequest, ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import MemoryBackend


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


def npm_tgz(files: dict[str, bytes], extra_member: str | None = None) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo("package/" + name)
            info.size, info.mode = len(data), 0o755
            tf.addfile(info, io.BytesIO(data))
        if extra_member:
            info = tarfile.TarInfo(extra_member)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
    return raw.getvalue()


def integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def wait_until(fn, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return fn()


class CliManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.real_home = self.tmp / "realhome"
        (self.real_home / ".local/share/mcp-relay").mkdir(parents=True)
        (self.real_home / ".local/share/mcp-relay/relay.py").write_text("# relay\n")
        (self.real_home / ".gitconfig").write_text("[user]\n")
        self.state = self.tmp / "state"

    def manager(self, specs, routes=()):
        t = StandaloneTransport(self.state, MemoryBackend(), ReplaySender(list(routes)))
        return CliManager(self.state, specs, t, real_home=self.real_home)

    def test_detect_execute_only_and_pick(self) -> None:
        desk = script(self.tmp / "opt/tool", "print('tool 1.0.0')\n")
        user = script(self.real_home / ".local/bin/tool", "print('tool version 1.5.3')\n")
        before = {p: (p.read_bytes(), p.stat().st_mtime) for p in (desk, user)}
        m = self.manager({"tool": {"title": "Tool", "adapter": None, "binary": "mesh-test-tool-absent", "min_version": "1.2.0",
                                   "sources": [{"kind": "desktop_app", "plugin": "tool-app", "path": str(desk)}, {"kind": "file", "path": "~/.local/bin/tool"}]}})
        found = m.detect("tool")
        self.assertEqual([(f["source"], f["version"], f["meets_minimum"]) for f in found], [("desktop_app", "1.0.0", False), ("user", "1.5.3", True)])
        self.assertEqual(found[0]["plugin"], "tool-app")
        self.assertEqual(m.pick("tool", found)["path"], str(user))
        ov = m.overview()[0]
        self.assertFalse(ov["outdated"])
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime) for p in (desk, user)}, before, "shared installs are execute-only")
        with self.assertRaises(InvalidRequest):
            m.remove_private("tool", "1.5.3")

    def test_private_install_verified_and_unpacked_without_scripts(self) -> None:
        tgz = npm_tgz({"bin/tool": b"#!/bin/sh\necho tool 9.9.9\n", "package.json": b'{"scripts":{"postinstall":"rm -rf /"}}'})
        url = "https://registry.npmjs.org/tool/-/tool-9.9.9.tgz"
        spec = {"title": "Tool", "adapter": None, "binary": "mesh-test-tool-absent", "min_version": "9.0.0", "sources": [],
                "private": {"version": "9.9.9", "platforms": {platform_key(): {"tarballs": [{"url": url, "integrity": integrity(tgz), "dir": "pkg"}], "entry": "pkg/bin/tool"}}}}
        m = self.manager({"tool": spec}, [{"method": "GET", "url": url, "body_bytes": tgz}])
        res = m.install_private("tool")
        self.assertTrue(os.access(res["path"], os.X_OK))
        self.assertEqual(m.detect("tool")[0]["source"], "private")
        self.assertEqual(m.detect("tool")[0]["version"], "9.9.9")
        self.assertEqual(m.remove_private("tool", "9.9.9"), {"ok": True})
        bad = dict(spec)
        bad["private"] = {"version": "9.9.9", "platforms": {platform_key(): {"tarballs": [{"url": url, "integrity": integrity(b"other"), "dir": "pkg"}], "entry": "pkg/bin/tool"}}}
        with self.assertRaises(IntegrityError):
            self.manager({"tool": bad}, [{"method": "GET", "url": url, "body_bytes": tgz}]).install_private("tool")
        self.assertFalse((self.state / "clis/tool/9.9.9").exists())
        evil = npm_tgz({"bin/tool": b"x"}, extra_member="package/../../escape")
        spec_evil = dict(spec)
        spec_evil["private"] = {"version": "9.9.9", "platforms": {platform_key(): {"tarballs": [{"url": url, "integrity": integrity(evil), "dir": "pkg"}], "entry": "pkg/bin/tool"}}}
        with self.assertRaises(IntegrityError):
            self.manager({"tool": spec_evil}, [{"method": "GET", "url": url, "body_bytes": evil}]).install_private("tool")

    def test_per_credential_home_and_search_registration(self) -> None:
        specs = json.loads((PLUGIN / "catalog/clis.json").read_text())["clis"]
        m = self.manager(specs)
        cred = Credential(id="codex-a", adapter="codex_cli", kind="subscription", mode="official_client")
        env = m.prepare_home("codex", cred, register_search=True)
        home = self.state / "homes/codex-a"
        self.assertEqual(env["HOME"], str(home))
        self.assertEqual(env["CODEX_HOME"], str(home / ".codex"))
        toml = (home / ".codex/config.toml").read_text()
        self.assertIn("[mcp_servers.computer]", toml)
        self.assertIn(str(self.real_home / ".local/share/mcp-relay/relay.py"), toml)
        m.prepare_home("codex", cred, register_search=True)
        agents = (home / ".codex/AGENTS.md").read_text()
        self.assertEqual(agents.count("project-search: kept by the workbench"), 1)
        self.assertEqual(toml.count("[mcp_servers.computer]"), 1)
        self.assertTrue((home / ".gitconfig").is_symlink())
        claude = Credential(id="claude-a", adapter="claude_cli", kind="subscription", mode="official_client")
        cenv = m.prepare_home("claude", claude, register_search=True)
        cfg = json.loads((self.state / "homes/claude-a/.claude/.claude.json").read_text())
        self.assertEqual(cfg["mcpServers"]["computer"]["command"], "/usr/bin/python3")
        self.assertEqual(cenv["CLAUDE_CONFIG_DIR"], str(self.state / "homes/claude-a/.claude"))
        for real in (".codex", ".claude", ".gemini"):
            self.assertFalse((self.real_home / real).exists(), "the real HOME's client folders are never touched")
        m.prepare_home("gemini", Credential(id="g", adapter="gemini_cli", kind="subscription", mode="official_client"), register_search=False)
        self.assertFalse((self.state / "homes/g/.gemini/settings.json").exists(), "standalone mode registers nothing")

    def test_credential_homes_stay_out_of_the_application_data_under_either_name(self) -> None:
        # Cage 0.2.11 keeps its data in ~/.local/share/workbench. An updated
        # environment also has a link at the former name, ~/.local/share/cage;
        # a fresh one has only the new folder; older Cage only the former one.
        specs = json.loads((PLUGIN / "catalog/clis.json").read_text())["clis"]
        cred = Credential(id="codex-a", adapter="codex_cli", kind="subscription", mode="official_client")
        data = self.real_home / ".local/share"

        def refused(state: Path) -> None:
            t = StandaloneTransport(state, MemoryBackend(), ReplaySender([]))
            with self.assertRaises(InvalidRequest, msg=str(state)):
                CliManager(state, specs, t, real_home=self.real_home).prepare_home("codex", cred, register_search=False)
            self.assertFalse((state / "homes").exists(), str(state))

        (data / "workbench").mkdir(parents=True)
        refused(data / "workbench/mesh")  # fresh install of the new layout
        (data / "cage").symlink_to("workbench")
        refused(data / "workbench/mesh")  # updated environment, either name
        refused(data / "cage/mesh")
        (data / "cage").unlink()
        (data / "workbench").rmdir()
        (data / "cage").mkdir()
        refused(data / "cage/mesh")  # older Cage

class GatewayTests(unittest.TestCase):
    def test_per_job_key_and_injection(self) -> None:
        state = Path(tempfile.mkdtemp())
        sender = ReplaySender([{"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [{"type": "text", "text": "hi"}]}}])
        t = StandaloneTransport(state, MemoryBackend(), sender)
        cred = Credential(id="ak", adapter="anthropic", secret_ref="mesh/ak", hosts=["api.anthropic.com"])
        t.secret_put(cred, "sk-ant-real-test-0001")
        gw = LocalGateway(t)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"m"})

        def post(path, k):
            req = urllib.request.Request(url + path if not path.startswith("http") else path, data=b'{"model":"m"}', method="POST",
                                         headers={"x-api-key": k, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, r.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()

        self.assertEqual(post("/v1/messages", key)[0], 200)
        self.assertEqual(sender.calls[-1].headers["x-api-key"], "sk-ant-real-test-0001")
        self.assertEqual(sender.calls[-1].url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(post("/v1/messages", "mesh-wrong")[0], 401)
        other = url.rsplit("/", 1)[0] + "/someoneelse/v1/messages"
        self.assertEqual(post(other, key)[0], 401, "a key only opens its own session")
        gw.close_session(key)
        self.assertEqual(post("/v1/messages", key)[0], 401, "the key dies with the job")
        self.assertEqual(len(sender.calls), 1)


class CliJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.real_home = self.tmp / "realhome"
        self.real_home.mkdir()

    def test_inject_mode_cli_never_sees_the_key(self) -> None:
        dump = self.tmp / "env.json"
        fake = script(self.tmp / "bin/claude", f"""
import json, os, sys, urllib.request
base, key = os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"]
json.dump(dict(os.environ), open({str(dump)!r}, "w"))
req = urllib.request.Request(base + "/v1/messages", data=b'{{"model":"claude-x","messages":[]}}', headers={{"x-api-key": key, "content-type": "application/json"}}, method="POST")
reply = json.load(urllib.request.urlopen(req))
print(json.dumps({{"result": reply["content"][0]["text"], "session_id": "s-77"}}))
""")
        routes = [{"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [{"type": "text", "text": "hi from upstream"}]}}]
        k, sender = standalone_kernel(routes, project=self.tmp, real_home=self.real_home)
        self.addCleanup(k.gateway.close)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "anthropic-key", "adapter": "anthropic", "kind": "api_key"})
        k.set_secret("anthropic-key", "sk-ant-real-test-0002")
        k.put_credential({"id": "claude-1", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "anthropic-key"}})
        self.assertEqual(next(c for c in k.list_credentials() if c["id"] == "claude-1")["state"], "ok", "uses the other credential's key")
        k.put_route({"id": "coder", "capability": "code", "members": [{"credential": "claude-1", "model": "claude-x"}]})
        done = k.job_status(k.submit_job("code", {"task": "say hi"})["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual(done["text"], "hi from upstream")
        self.assertIn("ran in inject mode", done["notes"])
        self.assertEqual(sender.calls[-1].headers["x-api-key"], "sk-ant-real-test-0002")
        env = json.loads(dump.read_text())
        self.assertFalse(any("sk-ant-real" in v for v in env.values()), "the CLI process holds no real key")
        self.assertTrue(env["ANTHROPIC_API_KEY"].startswith("mesh-"))
        self.assertEqual(env["HOME"], str(k.state_dir / "homes/claude-1"))
        self.assertEqual(k.gateway.active(), 0, "the job's gateway key is closed")

    def test_official_client_runs_cli_as_is_in_its_own_home(self) -> None:
        dump = self.tmp / "env.json"
        fake = script(self.tmp / "bin/codex", f"""
import json, os, sys
json.dump({{"HOME": os.environ.get("HOME"), "CODEX_HOME": os.environ.get("CODEX_HOME"), "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY"), "argv": sys.argv[1:]}}, open({str(dump)!r}, "w"))
print(json.dumps({{"type": "thread.started", "thread_id": "th-1"}}))
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": "done"}}}}))
""")
        os.environ["OPENAI_API_KEY"] = "sk-should-not-leak"
        self.addCleanup(os.environ.pop, "OPENAI_API_KEY", None)
        k, _ = standalone_kernel([], project=self.tmp, real_home=self.real_home)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "codex-1", "adapter": "codex_cli", "kind": "subscription", "extra": {"bin": str(fake)}})
        cred = next(c for c in k.list_credentials() if c["id"] == "codex-1")
        self.assertEqual((cred["mode"], cred["token_visible"], cred["state"]), ("official_client", "official_client", "ok"), "catalog default mode")
        k.put_route({"id": "coder", "capability": "code", "members": [{"credential": "codex-1", "model": ""}]})
        done = k.job_status(k.submit_job("code", {"task": "do it"})["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        env = json.loads(dump.read_text())
        home = str(k.state_dir / "homes/codex-1")
        self.assertEqual((env["HOME"], env["CODEX_HOME"], env["OPENAI_API_KEY"]), (home, home + "/.codex", None))
        self.assertFalse((self.real_home / ".codex").exists())

    def test_official_client_login_session(self) -> None:
        fake = script(self.tmp / "bin/codex", """
import os, sys
print("Open https://auth.openai.com/codex/device and enter code ABCD-12345", flush=True)
line = sys.stdin.readline().strip()
print("got " + line + " home=" + os.environ["HOME"], flush=True)
""")
        k, _ = standalone_kernel([], real_home=self.real_home)
        k.put_credential({"id": "codex-2", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client", "extra": {"bin": str(fake)}})
        v = k.cli_login("codex-2")
        v = wait_until(lambda: (lambda x: x if x["urls"] else None)(k.clis.login_view(v["session"])))
        self.assertEqual((v["urls"], v["codes"]), (["https://auth.openai.com/codex/device"], ["ABCD-12345"]))
        k.clis.login_input(v["session"], "hello")
        v = wait_until(lambda: (lambda x: x if x["done"] else None)(k.clis.login_view(v["session"])))
        self.assertTrue(any(l.startswith("got hello home=" + str(k.state_dir / "homes/codex-2")) for l in v["lines"]), v)

    def test_mode_rules(self) -> None:
        k, _ = standalone_kernel([], real_home=self.real_home)
        with self.assertRaises(InvalidRequest):
            k.put_credential({"id": "x", "adapter": "claude_cli", "kind": "subscription", "mode": "release"})
        with self.assertRaises(InvalidRequest):
            k.put_credential({"id": "y", "adapter": "fal", "kind": "api_key", "mode": "inject"})
        k.put_credential({"id": "z", "adapter": "claude_cli", "kind": "subscription", "mode": "release", "cli": {"env": "TOKEN"}})
        self.assertEqual(next(c for c in k.list_credentials() if c["id"] == "z")["token_visible"], "released")


TEST_RECIPE = {
    "id": "test-vendor", "title": "Test", "cli": "codex",
    "authorizeUrl": "https://auth.vendor.test/authorize", "tokenUrl": "https://auth.vendor.test/token",
    "clientId": "cid-test", "scopes": ["openid", "offline_access"],
    "redirect": {"host": "127.0.0.1", "port": 0, "path": "/cb"},
    "api_base": "https://api.vendor.test/v1", "api_hosts": ["api.vendor.test"],
    "account_claim": "acct.id", "account_header": "x-account",
}


def jwt(claims: dict) -> str:
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{b({'alg': 'none'})}.{b(claims)}.sig"


class OAuthTests(unittest.TestCase):
    def test_standalone_sign_in_refresh_and_retry(self) -> None:
        routes = [
            {"method": "POST", "url": "https://auth.vendor.test/token", "responses": [
                {"json": {"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3600, "id_token": jwt({"acct": {"id": "acct-42"}})}},
                {"json": {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600}},
                {"json": {"access_token": "at-3", "refresh_token": "rt-3", "expires_in": 3600}},
            ]},
            {"method": "GET", "url": "https://api.vendor.test/v1/models", "responses": [{"status": 401, "json": {}}, {"json": {"ok": 1}}, {"json": {"ok": 2}}]},
        ]
        k, sender = standalone_kernel(routes, real_home=Path(tempfile.mkdtemp()))
        k.oauth.recipes = {"test-vendor": TEST_RECIPE}
        k.catalog.approve_hosts(["auth.vendor.test", "api.vendor.test"])
        k.put_credential({"id": "sub-1", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        start = k.oauth_start("sub-1")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start["authorize_url"]).query))
        self.assertEqual((q["client_id"], q["code_challenge_method"], q["redirect_uri"]), ("cid-test", "S256", start["redirect_uri"]))
        with urllib.request.urlopen(start["redirect_uri"] + "?" + urllib.parse.urlencode({"state": q["state"], "code": "code-1"}), timeout=10) as r:
            self.assertEqual(r.status, 200)
        st = wait_until(lambda: (lambda s: s if s["state"] != "waiting" else None)(k.oauth_status(start["flow"])))
        self.assertEqual(st["state"], "done", st)
        token_req = urllib.parse.parse_qs(sender.calls[0].body.decode())
        self.assertEqual((token_req["grant_type"], token_req["code"]), (["authorization_code"], ["code-1"]))
        self.assertIn("code_verifier", token_req)
        cred = k.credentials.get("sub-1")
        self.assertEqual(cred.extra["account_id"], "acct-42")
        self.assertTrue(cred.secret_set)
        # 401 → one refresh → retry
        r = k.transport.request(HttpRequest("GET", "https://api.vendor.test/v1/models", auth=AuthSpec()), cred)
        self.assertEqual(r.json(), {"ok": 1})
        api = [c for c in sender.calls if "api.vendor.test" in c.url]
        self.assertEqual([c.headers["Authorization"] for c in api], ["Bearer at-1", "Bearer at-2"])
        # close to expiry → refresh first
        k.oauth.meta.update(lambda d: d["credentials"]["sub-1"].__setitem__("expires", time.time() + 5))
        k.transport.request(HttpRequest("GET", "https://api.vendor.test/v1/models", auth=AuthSpec()), cred)
        self.assertEqual([c for c in sender.calls if "api.vendor.test" in c.url][-1].headers["Authorization"], "Bearer at-3")
        for p in k.state_dir.rglob("*.json"):
            for tok in ("at-1", "rt-1", "at-3", "rt-3"):
                self.assertNotIn(f'"{tok}"', p.read_text(), p)

    def test_failed_refresh_marks_relogin(self) -> None:
        routes = [{"method": "POST", "url": "https://auth.vendor.test/token", "status": 400, "json": {"error": "invalid_grant"}},
                  {"method": "GET", "url": "https://api.vendor.test/v1/models", "status": 401, "json": {}}]
        k, _ = standalone_kernel(routes, real_home=Path(tempfile.mkdtemp()))
        k.oauth.recipes = {"test-vendor": TEST_RECIPE}
        k.put_credential({"id": "sub-2", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        cred = k.credentials.get("sub-2")
        k.transport.secrets.put(cred.secret_ref, "old")
        k.transport.secrets.put(cred.secret_ref + "#refresh", "rt-old")
        k.oauth.meta.update(lambda d: d.setdefault("credentials", {}).__setitem__("sub-2", {"recipe": "test-vendor", "expires": None, "relogin": False}))
        with self.assertRaises(Exception) as cm:
            k.transport.request(HttpRequest("GET", "https://api.vendor.test/v1/models", auth=AuthSpec()), cred)
        self.assertEqual(cm.exception.detail.get("platform_code"), "relogin_required")
        self.assertTrue(next(c for c in k.list_credentials() if c["id"] == "sub-2")["oauth"]["relogin"])

    def test_platform_sign_in_happens_on_the_host(self) -> None:
        from fake_platform import FakePlatform
        from mesh_kernel.kernel import MeshKernel
        from mesh_kernel.transport import PlatformClient, PlatformTransport

        plat = FakePlatform(ReplaySender([]))
        self.addCleanup(plat.close)
        k = MeshKernel(Path(tempfile.mkdtemp()), transport=PlatformTransport(PlatformClient.from_env(plat.env())), real_home=Path(tempfile.mkdtemp()))
        k.put_credential({"id": "sub-3", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["sub-3"] = "at-on-host"
        r = k.oauth_start("sub-3")
        self.assertEqual(r["where"], "host")
        st = wait_until(lambda: (lambda s: s if s["state"] != "waiting" else None)(k.oauth_status(r["flow"])))
        self.assertEqual(st["state"], "done", st)
        self.assertEqual((plat.vault["sub-3"]["kind"], plat.vault["sub-3"]["recipe"]), ("oauth", "openai-codex"))
        self.assertEqual(plat.vault["sub-3"]["hosts"], ["chatgpt.com"])
        self.assertTrue(k.transport.secret_status(k.credentials.get("sub-3"))["set"])

    def test_shipped_manifest_recipes_are_valid(self) -> None:
        recipes = {r["id"]: r for r in json.loads((PLUGIN / "catalog/oauth.json").read_text())["recipes"]}
        manifest = json.loads((PLUGIN / "plugin.json").read_text())
        shipped = manifest["contributes"]["platform"].get("oauth") or []
        self.assertEqual(check_recipes(shipped), [])
        self.assertTrue(all(r["id"] in recipes for r in shipped), "the manifest only mirrors recipes the catalog has")
        urls = manifest["contributes"]["views"][0]["openUrls"]
        for r in recipes.values():
            host = urllib.parse.urlsplit(r["authorizeUrl"]).hostname
            self.assertIn(f"https://{host}/*", urls)

if __name__ == "__main__":
    unittest.main()

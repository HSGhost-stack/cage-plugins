"""CLI sign-ins and the environment browser: the BROWSER helper holds no token,
URLs go through Mesh, only the vendor's sign-in hosts are opened."""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from helpers import standalone_kernel


def script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body)
    path.chmod(0o755)
    return path


def wait_for(fn, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return fn()


AUTH_URL = "https://auth.openai.com/oauth/authorize?client_id=x&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback"

LISTENING_AUTH = "https://auth.openai.com/oauth/authorize?client_id=x&redirect_uri=http%3A%2F%2Flocalhost%3A{port}%2Fauth%2Fcallback"

LISTENING_LOGIN = """
import json, os, socket, subprocess, sys, time
s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1)
port = s.getsockname()[1]
open(os.environ["HOME"] + "/port", "w").write(str(port))
json.dump({k: v for k, v in os.environ.items()}, open(os.environ["HOME"] + "/login-env.json", "w"))
subprocess.run([os.environ["BROWSER"], "https://auth.openai.com/oauth/authorize?client_id=x&redirect_uri=http%3A%2F%2Flocalhost%3A" + str(port) + "%2Fauth%2Fcallback"])
subprocess.run(["xdg-open", "https://evil.example/steal"])
print("args=" + " ".join(sys.argv[1:]), flush=True)
while not os.path.exists(os.environ["HOME"] + "/finish"):
    time.sleep(0.05)
"""

FAKE_LOGIN = """
import json, os, subprocess, sys
json.dump({k: v for k, v in os.environ.items()}, open(os.environ["HOME"] + "/login-env.json", "w"))
subprocess.run([os.environ["BROWSER"], "https://auth.openai.com/oauth/authorize?client_id=x&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback"])
subprocess.run(["xdg-open", "https://evil.example/steal"])
print("args=" + " ".join(sys.argv[1:]), flush=True)
"""


class HelperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.fake = script(self.tmp / "bin/codex", FAKE_LOGIN)

    def test_helper_spools_urls_and_mesh_checks_hosts(self) -> None:
        os.environ["PLUGIN_PLATFORM_TOKEN"] = "f" * 64
        self.addCleanup(os.environ.pop, "PLUGIN_PLATFORM_TOKEN", None)
        k, _ = standalone_kernel([], real_home=self.tmp / "home")
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client", "extra": {"bin": str(self.fake)}})
        v = k.cli_login("cx")
        v = wait_for(lambda: (lambda x: x if x["done"] and len(x["opened"]) == 2 else None)(k.clis.login_view(v["session"])))
        self.assertEqual(v["urls"], [AUTH_URL], "refused URLs never become buttons")
        self.assertEqual(v["opened"][0], {"url": AUTH_URL, "opened": False, "where": "panel"}, "standalone: shown in the panel")
        self.assertIn("not one of", v["opened"][1]["error"], "only the vendor's sign-in hosts")
        self.assertIn("args=login --device-auth", "\n".join(v["lines"]), "no environment browser: device-code login")
        env = json.loads((k.state_dir / "homes/cx/login-env.json").read_text())
        self.assertNotIn("PLUGIN_PLATFORM_TOKEN", env, "the CLI never sees the platform token")
        self.assertTrue(env["BROWSER"].endswith("bin/mesh-open-url"))
        self.assertFalse(any("TOKEN" in k2 for k2 in env), sorted(env))
        folder = k.state_dir / "homes/cx/.mesh-login"
        for _ in range(100):  # removed when the login thread finishes, which may trail the view
            if not (folder.exists() and any(folder.iterdir())):
                break
            time.sleep(0.05)
        self.assertFalse(folder.exists() and any(folder.iterdir()), "the sign-in folder is removed afterwards")

    def test_panel_button_refuses_foreign_hosts(self) -> None:
        k, _ = standalone_kernel([], real_home=self.tmp / "home")
        k.put_credential({"id": "cl", "adapter": "claude_cli", "kind": "subscription", "mode": "official_client"})
        self.assertEqual(k.open_signin_url("cl", "https://claude.ai/oauth/authorize?x=1"), {"url": "https://claude.ai/oauth/authorize?x=1", "opened": False, "where": "panel"})
        with self.assertRaises(Exception):
            k.open_signin_url("cl", "https://evil.example/")
        with self.assertRaises(Exception):
            k.open_signin_url("cl", "http://claude.ai/")


class PlatformBrowserTests(unittest.TestCase):
    def kernel(self, features):
        from fake_platform import FakePlatform
        from helpers import seed_models_dev
        from mesh_kernel.kernel import MeshKernel
        from mesh_kernel.transport import PlatformClient, PlatformTransport, ReplaySender

        plat = FakePlatform(ReplaySender([]), features=features)
        self.addCleanup(plat.close)
        tmp = Path(tempfile.mkdtemp())
        k = MeshKernel(tmp / "state", transport=PlatformTransport(PlatformClient.from_env(plat.env())), real_home=tmp / "home")
        seed_models_dev(k)
        return k, plat, tmp

    def test_cli_browser_call_reaches_the_environment_browser(self) -> None:
        k, plat, tmp = self.kernel(("secrets", "inject", "release", "nodes", "egress", "netns", "events", "browser"))
        fake = script(tmp / "bin/codex", LISTENING_LOGIN)
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client", "extra": {"bin": str(fake)}})
        self.assertEqual(plat.vault["cx"]["kind"], "network", "official-client credentials are network-only on the platform")
        self.assertTrue(k.status()["env_browser"])
        v = k.cli_login("cx")
        v = wait_for(lambda: (lambda x: x if len(x["opened"]) == 2 else None)(k.clis.login_view(v["session"])))
        port = int((k.state_dir / "homes/cx/port").read_text())
        auth_url = LISTENING_AUTH.format(port=port)
        self.assertEqual(v["opened"][0], {"url": auth_url, "opened": True, "where": "environment browser"})
        self.assertIn("error", v["opened"][1])
        self.assertEqual([e["url"] for e in plat.log if e["op"] == "browser"], [auth_url],
                         "only the vendor's sign-in page reached the browser")
        env = json.loads((k.state_dir / "homes/cx/login-env.json").read_text())
        self.assertFalse(any(k2.startswith("PLUGIN_PLATFORM") for k2 in env))
        sess = k.clis.session_of(v["session"])
        self.assertEqual(sess.callbacks, {port: "/auth/callback"}, "learned from the sign-in page's redirect_uri")
        self.assertEqual(k.open_signin_url("cx", f"http://localhost:{port}/auth/callback?code=x", sess)["opened"], True, "this login's callback")
        for bad in (f"http://localhost:{port}/auth/callback/../../admin", f"http://localhost:{port}/auth/callback/x",
                    f"http://localhost:{port}/auth%2fcallback", "http://localhost:9999/auth/callback", f"http://localhost:{port}/admin"):
            with self.assertRaises(Exception, msg=bad):
                k.open_signin_url("cx", bad, sess)
        with self.assertRaises(Exception):
            k.open_signin_url("cx", f"http://localhost:{port}/auth/callback", None)
        # a later sign-in URL cannot register another callback (e.g. port 22)
        k.check_signin_url("cx", "https://auth.openai.com/oauth/authorize?redirect_uri=http%3A%2F%2F127.0.0.1%3A22%2F", sess)
        self.assertEqual(sess.callbacks, {port: "/auth/callback"})
        (k.state_dir / "homes/cx/finish").write_text("1")
        v = wait_for(lambda: (lambda x: x if x["done"] else None)(k.clis.login_view(v["session"])))
        self.assertIn("args=login", "\n".join(v["lines"]))
        self.assertNotIn("--device-auth", "\n".join(v["lines"]), "with the environment browser the callback login is used")
        r = k.open_signin_url_async("cx", "https://chatgpt.com/auth", v["session"])
        self.assertTrue(r["pending"])
        wait_for(lambda: len(k.clis.login_view(v["session"])["opened"]) == 3)
        self.assertTrue(k.clis.login_view(v["session"])["opened"][2]["opened"])

    def test_without_browser_feature_node_bound_credentials_are_warned(self) -> None:
        k, plat, tmp = self.kernel(("secrets", "inject", "release", "nodes", "egress", "netns", "events"))
        fake = script(tmp / "bin/codex", FAKE_LOGIN)
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client",
                          "egress": {"mode": "node", "node": "node-tokyo"}, "extra": {"bin": str(fake)}})
        v = k.cli_login("cx")
        self.assertIn("will not go through", v["warning"])
        v = wait_for(lambda: (lambda x: x if x["done"] and len(x["opened"]) == 2 else None)(k.clis.login_view(v["session"])))
        self.assertEqual(v["opened"][0]["where"], "panel")
        self.assertEqual([e for e in plat.log if e["op"] == "browser"], [])

    def test_device_code_fallback_skips_the_environment_browser(self) -> None:
        k, plat, tmp = self.kernel(("secrets", "inject", "release", "nodes", "egress", "netns", "events", "browser"))
        fake = script(tmp / "bin/codex", FAKE_LOGIN)
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client", "extra": {"bin": str(fake)}})
        first = k.cli_login("cx")
        self.assertTrue(first["can_device"], "a browser-flow login can be restarted with a code")
        self.assertFalse(first["device"])
        k.clis.login_cancel(first["session"])
        before = len([e for e in plat.log if e["op"] == "browser"])
        v = k.cli_login("cx", device=True)
        self.assertTrue(v["device"])
        self.assertFalse(v["can_device"])
        v = wait_for(lambda: (lambda x: x if x["done"] and len(x["opened"]) == 2 else None)(k.clis.login_view(v["session"])))
        self.assertIn("args=login --device-auth", "\n".join(v["lines"]))
        self.assertEqual(v["opened"][0], {"url": AUTH_URL, "opened": False, "where": "panel"}, "for the user's own browser")
        self.assertIn("error", v["opened"][1], "the host check still applies")
        self.assertEqual(len([e for e in plat.log if e["op"] == "browser"]), before, "nothing opened in the environment")

    def test_login_command_flag(self) -> None:
        k, _, tmp = self.kernel(("secrets", "inject", "release", "nodes", "egress", "netns", "events", "browser"))
        k.put_credential({"id": "gm", "adapter": "gemini_cli", "kind": "subscription", "mode": "official_client",
                          "extra": {"bin": str(script(tmp / "bin/gemini", "print('x')"))}})
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client",
                          "extra": {"bin": str(script(tmp / "bin/codex", FAKE_LOGIN))}})
        flags = {c["id"]: c.get("login_cmd") for c in k.list_credentials(False)}
        self.assertEqual(flags, {"gm": False, "cx": True})
        with self.assertRaises(Exception):
            k.cli_login("gm", device=True)


if __name__ == "__main__":
    unittest.main()

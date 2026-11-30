"""Regression tests for the second independent review of mesh/kernel (5ad4ce7).
One class per item; the probe for reserved-key spellings comes first."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import FAKE_KEY, PLUGIN, RODIN, ROOT, add_fal, fal_rodin_routes, seed_models_dev, standalone_kernel, tiny_glb

from mesh_kernel.credentials import Credential
from mesh_kernel.errors import ApprovalRequired, IntegrityError, InvalidRequest
from mesh_kernel.transport import AuthSpec, ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import EncryptedFileBackend, MemoryBackend
from test_review_fixes import Finding2And7JobsAfterRestart, chat_kernel, script

HERE = Path(__file__).resolve().parent


class ProbeReservedKeySpellings(unittest.TestCase):
    def test_whitespace_and_compatibility_forms_are_refused(self) -> None:
        k, sender = chat_kernel()
        for params in ({"Stream ": True}, {"stream_options ": 1}, {"ｍodel": "x"}, {"MODEL": "x"}, {"mo\tdel": "x"}):
            with self.assertRaises(InvalidRequest, msg=params):
                k.submit_job("chat", {"prompt": "hi"}, params=params)
        for bad in ({"prompt": "hi", "model ": "x"}, {"prompt": "hi", "ｍodel": "x"}):
            with self.assertRaises(InvalidRequest, msg=bad):
                k.submit_job("chat", bad)
        self.assertEqual([c for c in sender.calls if "chat/completions" in c.url], [])


CHILD = r'''
import fcntl, json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from helpers import fal_rodin_routes
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import EncryptedFileBackend
state, log = Path(sys.argv[1]), Path(sys.argv[2])
replay = ReplaySender(fal_rodin_routes())
def sender(out, cancel=None):
    if out.method == "POST":
        with open(log, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(out.url + "\n")
    return replay(out, cancel)
while not (state / "go").exists():
    time.sleep(0.005)
k = MeshKernel(state, transport=StandaloneTransport(state, EncryptedFileBackend(state), sender), poll_scale=0.01)
time.sleep(1.5)
'''


class Item1AtomicClaim(unittest.TestCase):
    def test_two_processes_never_submit_one_job_twice(self) -> None:
        for trial in range(4):
            state = Path(tempfile.mkdtemp())
            k0, _ = standalone_kernel([], state=state, secrets=EncryptedFileBackend(state))
            add_fal(k0)
            k0.set_spend_guard(enabled=False)
            k0.jobs._stop.set()
            rec = Finding2And7JobsAfterRestart._base(None, "j" + "b" * 16, "queued")
            rec["hold_reason"] = None
            Finding2And7JobsAfterRestart._record(None, state, rec)
            log = state / "posts.log"
            procs = [subprocess.Popen([sys.executable, "-c", CHILD, str(state), str(log), str(HERE)]) for _ in range(2)]
            time.sleep(0.5)
            (state / "go").write_text("1")
            for p in procs:
                self.assertEqual(p.wait(timeout=60), 0)
            posts = log.read_text().splitlines() if log.exists() else []
            self.assertEqual(len(posts), 1, f"trial {trial}: {posts}")


class Item2SignInUrls(unittest.TestCase):
    def test_confusable_urls_are_refused_and_good_ones_rebuilt(self) -> None:
        from mesh_kernel.util import checked_url

        hosts = ["auth.openai.com", "chatgpt.com"]
        for u in ("https://evil.com\\@auth.openai.com/x", "https://evil.com\\.auth.openai.com/", "https://auth.openai.com:8443/x",
                  "https://user@auth.openai.com/", "https://auth.openai.com./x", "https://auth.openai.com/a b", "https://auth.openai.com/\x00",
                  "http://auth.openai.com/", "http://localhost:8080@evil.com/", "https://chatgpt.com%2f@evil.com/", "https://evil.com#@auth.openai.com",
                  "javascript:alert(1)", "http://localhost:1455/"):
            with self.assertRaises(InvalidRequest, msg=u):
                checked_url(u, hosts)
        self.assertEqual(checked_url("https://AUTH.openai.com/oauth?x=1#f", hosts), "https://auth.openai.com/oauth?x=1#f")
        self.assertEqual(checked_url("https://auth.openai.com:443/x", hosts), "https://auth.openai.com/x")
        self.assertEqual(checked_url("http://localhost:1455/cb", hosts, {1455}), "http://localhost:1455/cb")

    def test_kernel_forwards_only_the_rebuilt_url(self) -> None:
        k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client"})
        with self.assertRaises(InvalidRequest):
            k.open_signin_url("cx", "https://evil.com\\@auth.openai.com/x")
        self.assertEqual(k.open_signin_url("cx", "https://Auth.OpenAI.com/x")["url"], "https://auth.openai.com/x")


def raw_request(port: int, head: bytes, body: bytes = b"", read_timeout: float = 5.0) -> bytes:
    s = socket.create_connection(("127.0.0.1", port), timeout=read_timeout)
    try:
        s.sendall(head + body)
        out = b""
        while True:
            try:
                chunk = s.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            out += chunk
        return out
    finally:
        s.close()


class Item3And4Gateway(unittest.TestCase):
    def setUp(self) -> None:
        from mesh_kernel.gateway import LocalGateway

        self.sender = ReplaySender([
            {"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [], "usage": {"input_tokens": 1000, "output_tokens": 1000}}},
            {"method": "POST", "url": "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent", "json": {"usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 10}}},
        ])
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), self.sender)
        self.cred = Credential(id="ak", adapter="anthropic", secret_ref="mesh/ak", hosts=["api.anthropic.com", "generativelanguage.googleapis.com"])
        t.secret_put(self.cred, "sk-ant-test")
        self.gw = LocalGateway(t)
        self.addCleanup(self.gw.close)

    def open(self, **kw):
        url, key = self.gw.open(self.cred, kw.pop("upstream", "https://api.anthropic.com"), AuthSpec("header", "x-api-key", "{secret}"), **kw)
        return url, key, url.split("127.0.0.1:")[1].split("/", 1)[1]

    def test_key_before_body_and_framing_limits(self) -> None:
        url, key, path = self.open(allowed_models={"claude-x"})
        port = self.gw.port
        r = raw_request(port, f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nContent-Length: 1000000000000\r\n\r\n".encode())
        self.assertIn(b" 401 ", r.split(b"\r\n")[0], "no key: refused before any body is read")
        for head in (
            f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: 999999999999\r\n\r\n",
            f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n",
            f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nTransfer-Encoding: chunked\r\n\r\n0x10\r\n",
            f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nTransfer-Encoding: chunked\r\n\r\nFFFFFFFF\r\n",
            f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nTransfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n",
        ):
            r = raw_request(port, head.encode())
            status = r.split(b"\r\n")[0]
            self.assertTrue(b" 400 " in status or b" 413 " in status, (head, status))
        body = b'{"model":"claude-x"}'
        r = raw_request(port, f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: {len(body)}\r\n\r\n".encode(), body)
        self.assertIn(b" 200 ", r.split(b"\r\n")[0])
        self.assertIn(b"Connection: close", r)
        self.assertEqual(len(self.sender.calls), 1)

    def test_models_are_limited_and_priced_per_request(self) -> None:
        prices = {"claude-x": 2.0, "gemini-x": 100.0}
        url, key, path = self.open(allowed_models={"claude-x", "gemini-x"}, pricer=lambda m, i, o: (i + o) * prices[m] / 1e6)
        port = self.gw.port

        def post(p, body):
            r = raw_request(port, f"POST /{path}{p} HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: {len(body)}\r\n\r\n".encode(), body)
            return int(r.split(b" ")[1])

        self.assertEqual(post("/v1/messages", b'{"model":"claude-opus-expensive"}'), 403)
        self.assertEqual(post("/v1/messages", b'{"messages":[]}'), 403, "a request must name its model")
        self.assertEqual(post("/v1beta/models/gemini-pro-other:generateContent", b"{}"), 403, "Gemini puts the model in the path")
        self.assertEqual(post("/v1/messages", b'{"model":"claude-x"}'), 200)
        self.assertEqual(len(self.sender.calls), 1)
        url2, key2, path2 = self.open(upstream="https://generativelanguage.googleapis.com", allowed_models={"gemini-x"},
                                      pricer=lambda m, i, o: (i + o) * prices[m] / 1e6)
        body = b"{}"
        r = raw_request(port, f"POST /{path2}/v1beta/models/gemini-x:generateContent HTTP/1.1\r\nHost: x\r\nx-goog-api-key: {key2}\r\nContent-Length: 2\r\n\r\n".encode(), body)
        self.assertIn(b" 200 ", r.split(b"\r\n")[0])
        u1, u2 = self.gw.close_session(key), self.gw.close_session(key2)
        self.assertAlmostEqual(u1["cost_usd"], 2000 * 2.0 / 1e6)
        self.assertAlmostEqual(u2["cost_usd"], 20 * 100.0 / 1e6)

    def test_spend_guard_per_request_stops_the_session(self) -> None:
        url, key, path = self.open(allowed_models={"claude-x"}, pricer=lambda m, i, o: 0.6,
                                   guard=lambda cost: "over the per-call limit" if cost > 1.0 else None)
        port = self.gw.port
        body = b'{"model":"claude-x"}'
        codes = []
        for _ in range(3):
            r = raw_request(port, f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: {len(body)}\r\n\r\n".encode(), body)
            codes.append(int(r.split(b" ")[1]))
        self.assertEqual(codes, [200, 402, 402], "spent 0.6 plus this request's 0.6 estimate passes $1: refused before sending")
        self.assertIn("per-call", self.gw.stopped(key))

    def test_kernel_guard_and_job_stop(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        fake = script(tmp / "bin/claude", """
import json, os, urllib.request, urllib.error
base, key = os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"]
for i in range(5):
    req = urllib.request.Request(base + "/v1/messages", data=b'{"model":"claude-x"}', headers={"x-api-key": key}, method="POST")
    try:
        urllib.request.urlopen(req)
    except urllib.error.HTTPError as e:
        if e.code == 402:
            import time; time.sleep(5)
print(json.dumps({"result": "done"}))
""")
        routes = [{"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [], "usage": {"input_tokens": 100000, "output_tokens": 100000}}}]
        k, _ = standalone_kernel(routes, project=tmp, real_home=tmp / "home")
        self.addCleanup(k.gateway.close)
        seed_models_dev(k, {"anthropic": {"models": {"claude-x": {"cost": {"input": 3.0, "output": 15.0}}}}})
        k.set_spend_guard(enabled=True, per_call_usd=2.5, per_day_usd=100)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key"})
        k.set_secret("ak", "sk-ant-test")
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "ak"}})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x"}]})
        done = k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=40)
        self.assertEqual(done["status"], "failed", done)
        self.assertIn("spend guard", done["error"]["message"])
        self.assertGreater(k.quota.usage("ak")["usd_24h"], 2.5, "what the stopped job spent is still booked")


class Item5EffectiveCostValues(unittest.TestCase):
    def test_passthrough_cost_drivers_are_estimated(self) -> None:
        k, _ = chat_kernel()
        seed_models_dev(k, {"openai": {"models": {"allowed-model": {"cost": {"input": 1.0, "output": 10.0}}}}})
        m = k.routes.get("think").members[0]
        small = k.member_estimate("chat", m, {"inputs": {"prompt": "x"}, "options": {}, "params": {}})
        big = k.member_estimate("chat", m, {"inputs": {"prompt": "x"}, "options": {}, "params": {"max_completion_tokens": 128000}})
        self.assertAlmostEqual(big, 128000 * 10 / 1e6, places=3)
        self.assertGreater(big, small)
        k.put_credential({"id": "v", "adapter": "fal"})
        k.catalog.models.append({"adapter": "fal", "model": "fal-ai/video-x", "capability": "video.generate", "price_usd": 0.1, "price_unit": "second"})
        k.put_route({"id": "vid", "capability": "video.generate", "members": [{"credential": "v", "model": "fal-ai/video-x"}]})
        vm = k.routes.get("vid").members[0]
        self.assertAlmostEqual(k.member_estimate("video.generate", vm, {"options": {}, "params": {"duration": 60}}), 6.0)
        self.assertAlmostEqual(k.member_estimate("video.generate", vm, {"options": {}, "params": {"num_frames": 240, "fps": 24}}), 1.0)


class Item6VaultV1(unittest.TestCase):
    def test_v1_entries_open_and_are_rewritten(self) -> None:
        d = Path(tempfile.mkdtemp())
        b = EncryptedFileBackend(d)
        enc, mac = b._derive()
        nonce, pt = b"\x01" * 16, b"old-secret-value"
        ct = bytes(x ^ y for x, y in zip(pt, b._stream(enc, nonce, len(pt))))
        tag = hmac.new(mac, b"v1" + b"ref1" + nonce + ct, hashlib.sha256).digest()
        e = lambda x: base64.b64encode(x).decode()  # noqa: E731
        data = json.loads((d / "vault.json").read_text()) if (d / "vault.json").exists() else {"v": 1, "kdf": None, "entries": {}}
        data["entries"]["ref1"] = {"n": e(nonce), "c": e(ct), "t": e(tag)}
        (d / "vault.json").write_text(json.dumps(data))
        self.assertEqual(EncryptedFileBackend(d).get("ref1"), "old-secret-value")
        self.assertEqual(json.loads((d / "vault.json").read_text())["entries"]["ref1"]["v"], 2, "rewritten as v2")
        self.assertEqual(EncryptedFileBackend(d).get("ref1"), "old-secret-value")


class Item7RecipesAtRuntime(unittest.TestCase):
    GOOD = {"id": "r", "title": "R", "cli": "codex", "authorizeUrl": "https://auth.r.test/a", "tokenUrl": "https://auth.r.test/t", "clientId": "c",
            "redirect": {"host": "localhost", "port": 0, "path": "/cb"}, "api_hosts": ["api.r.test"]}

    def test_invalid_recipes_are_dropped_and_checked_case_insensitively(self) -> None:
        from mesh_kernel.oauth import OAuthManager, check_recipes

        bad1 = dict(self.GOOD, id="b1", authorizeUrl="https://auth.r.test/a?redirect_uri=https://evil")
        bad2 = dict(self.GOOD, id="b2", authorizeParams={"Redirect_URI": "https://evil"})
        bad3 = dict(self.GOOD, id="b3", redirect={"host": "0.0.0.0", "port": 0, "path": "/cb"})
        for b in (bad1, bad2, bad3):
            self.assertTrue(check_recipes([b]), b["id"])
        m = OAuthManager(Path(tempfile.mkdtemp()), [self.GOOD, bad1, bad2, bad3], StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend()))
        self.assertEqual(list(m.recipes), ["r"])
        self.assertEqual(len(m.problems), 3)

    def test_loopback_only_and_mesh_host_approval(self) -> None:
        k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        k.oauth.recipes = {"r": self.GOOD}
        k.put_credential({"id": "s", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        with self.assertRaises(ApprovalRequired):
            k.oauth_start("s")
        self.assertEqual(sorted(h["host"] for h in k.catalog.pending_hosts() if h["manifest"] == "oauth:openai-codex"), [])
        k.catalog.approve_hosts(["auth.r.test", "api.r.test"])
        r = k.oauth_start("s")
        self.assertTrue(r["redirect_uri"].startswith("http://localhost:"))
        port = int(r["redirect_uri"].split(":")[2].split("/")[0])
        listeners = Path("/proc/net/tcp").read_text().lower()
        self.assertIn(f"0100007f:{port:04x}", listeners, "bound to 127.0.0.1 only")
        self.assertNotIn(f"00000000:{port:04x}", listeners)

    def test_install_rejects_bad_recipes_and_new_hosts_wait(self) -> None:
        import shutil

        from mesh_kernel.catalog import Catalog, build_index
        from mesh_kernel.util import sha256_bytes

        bundled = Path(tempfile.mkdtemp()) / "c"
        shutil.copytree(PLUGIN / "catalog", bundled)
        state = Path(tempfile.mkdtemp())
        c = Catalog(state, bundled)
        self.assertEqual(c.pending_hosts(), [], "shipped recipe and sign-in hosts are approved by shipping")
        upd = Path(tempfile.mkdtemp()) / "u"
        shutil.copytree(bundled, upd)
        oauth = json.loads((upd / "oauth.json").read_text())
        oauth["recipes"].append(dict(self.GOOD, authorizeParams={"STATE": "fixed"}))
        (upd / "oauth.json").write_text(json.dumps(oauth))
        build_index(upd, "2099.1.1.1")
        with self.assertRaises(IntegrityError):
            c.install(str(upd), sha256_bytes((upd / "index.json").read_bytes()))
        oauth["recipes"][-1] = self.GOOD
        (upd / "oauth.json").write_text(json.dumps(oauth))
        build_index(upd, "2099.1.1.2")
        c.install(str(upd), sha256_bytes((upd / "index.json").read_bytes()))
        self.assertEqual(sorted({h["host"] for h in c.pending_hosts()}), ["api.r.test", "auth.r.test"])


class Item8CeilingRules(unittest.TestCase):
    def test_exact_platform_rules(self) -> None:
        from mesh_kernel.kernel import host_covered

        ceiling = ["*.fal.run", "api.openai.com", "**.example.com", "api.x.test:8443"]
        cases = {"queue.fal.run": True, "a.b.fal.run": False, "fal.run": False, "*.fal.run": True, "**.fal.run": False,
                 "api.openai.com": True, "api.openai.com:8443": False, "api.openai.com:443": True,
                 "a.b.example.com": True, "*.a.example.com": True, "**.a.example.com": True, "example.com": False,
                 "api.x.test:8443": True, "api.x.test": False}
        for h, want in cases.items():
            self.assertEqual(host_covered(h, ceiling), want, h)
        from mesh_kernel.transport.standalone import host_matches

        self.assertTrue(host_matches("relay.test", ["relay.test:8443"], 8443))
        self.assertFalse(host_matches("relay.test", ["relay.test"], 8443))
        k, _ = standalone_kernel([])
        k.put_credential({"id": "r", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.test:8443/v1"})
        self.assertEqual(k.credentials.get("r").hosts, ["relay.test:8443"], "ports are kept for the platform's host check")


class Item9PanelShowsWhatIsOutside(unittest.TestCase):
    def test_extra_hosts_and_signin_markers_reach_the_panel(self) -> None:
        from fake_platform import FakePlatform
        from mesh_kernel.kernel import MeshKernel
        from mesh_kernel.transport import PlatformClient, PlatformTransport

        plat = FakePlatform(ReplaySender([]), features=("secrets", "inject", "nodes", "egress", "extra_hosts"))
        self.addCleanup(plat.close)
        k = MeshKernel(Path(tempfile.mkdtemp()), transport=PlatformTransport(PlatformClient.from_env(plat.env())), real_home=Path(tempfile.mkdtemp()))
        seed_models_dev(k)
        k.put_credential({"id": "relay", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://relay.example-llm.test"})
        plat.pending_values["relay"] = FAKE_KEY
        k.request_secret("relay")
        plat.vault["relay"]["extra_hosts"] = ["relay.example-llm.test"]
        row = next(c for c in k.list_credentials() if c["id"] == "relay")
        self.assertEqual(row["secret"]["extra_hosts"], ["relay.example-llm.test"])
        rec = dict(Item7RecipesAtRuntime.GOOD, id="vx")
        k.oauth.recipes = {"vx": rec}
        k.catalog.approve_hosts(["auth.r.test", "api.r.test"])
        k.put_credential({"id": "s", "adapter": "codex_cli", "kind": "subscription", "mode": "inject"})
        plat.pending_values["s"] = "at"
        flow = k.oauth_start("s")["flow"]
        st = k.oauth_status(flow)
        self.assertTrue(st["inline"])
        self.assertEqual(st["outside_ceiling"], ["api.r.test"])


class Item10SpoolLimits(unittest.TestCase):
    def test_rate_limit_and_only_checked_urls(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        fake = script(tmp / "bin/codex", """
import os, subprocess
for i in range(15):
    subprocess.run([os.environ["BROWSER"], f"https://auth.openai.com/p{i}"])
subprocess.run([os.environ["BROWSER"], "https://evil.com\\\\@auth.openai.com/x"])
print("https://evil.example/printed and https://auth.openai.com/printed", flush=True)
""")
        k, _ = standalone_kernel([], real_home=tmp / "home")
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client", "extra": {"bin": str(fake)}})
        v = k.cli_login("cx")
        deadline = time.time() + 15
        while time.time() < deadline and not k.clis.login_view(v["session"])["done"]:
            time.sleep(0.05)
        time.sleep(0.5)
        v = k.clis.login_view(v["session"])
        self.assertLessEqual(len(v["urls"]), 8)
        self.assertTrue(all(u.startswith("https://auth.openai.com/") for u in v["urls"]), v["urls"])
        self.assertTrue(any("are ignored" in line for line in v["lines"]))


class Item12RestartRecheck(unittest.TestCase):
    def _queued(self, state, jid, **kw):
        rec = Finding2And7JobsAfterRestart._base(None, jid, "queued")
        rec["hold_reason"] = None
        rec["request"]["options"] = {"count": 1}
        rec.update(kw)
        Finding2And7JobsAfterRestart._record(None, state, rec)

    def test_recheck_uses_stored_request_and_ignores_its_own_reservation(self) -> None:
        from mesh_kernel.kernel import MeshKernel

        state = Path(tempfile.mkdtemp())
        k0, _ = standalone_kernel([], state=state, secrets=EncryptedFileBackend(state))
        add_fal(k0)
        k0.set_spend_guard(enabled=True, per_call_usd=1.0, per_day_usd=0.5)
        k0.jobs._stop.set()
        self._queued(state, "j" + "1" * 16)
        k0.quota.reserve("j" + "1" * 16, 0.4)  # the dead process's own reservation
        self._queued(state, "j" + "2" * 16, confirmed_at="2026-11-30T00:00:00Z")
        k = MeshKernel(state, transport=StandaloneTransport(state, EncryptedFileBackend(state), ReplaySender(fal_rodin_routes())), poll_scale=0.01)
        a = k.job_status("j" + "1" * 16)
        b = k.job_status("j" + "2" * 16)
        self.assertNotEqual(a["status"], "needs_confirmation", "its own stale 0.4 must not count against it")
        self.assertNotEqual(b["status"], "needs_confirmation", "a confirmed job is never held again")

    def test_daily_reservation_is_cross_process(self) -> None:
        state = Path(tempfile.mkdtemp())
        code = (f"import sys; sys.path.insert(0, {str(PLUGIN)!r})\n"
                "from pathlib import Path\nfrom mesh_kernel.quota import QuotaTracker\n"
                f"q = QuotaTracker(Path({str(state)!r}))\n"
                "ok = sum(1 for i in range(20) if q.guarded_reserve(sys.argv[1] + str(i), 0.1, 1.0, 'UTC') is None)\n"
                "print(ok)\n")
        procs = [subprocess.Popen([sys.executable, "-c", code, f"p{n}-"], stdout=subprocess.PIPE) for n in range(3)]
        total = sum(int(p.communicate(timeout=60)[0]) for p in procs)
        self.assertEqual(total, 10, "exactly $1.00 of $0.10 reservations across all processes")


class Item13BuildRootViews(unittest.TestCase):
    def test_root_level_pages_are_scanned(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        import build  # noqa: E402

        folder = Path(tempfile.mkdtemp()) / "demo"
        folder.mkdir()
        (folder / "index.html").write_text("<p>ok</p>")
        (folder / "page.js").write_text('const s = "runs in the guest";')
        (folder / "plugin.json").write_text('{"engines": {"cage": ">=0.2.5"}}')
        data = {"contributes": {"views": [{"entry": "index.html"}]}}
        with self.assertRaises(SystemExit):
            build.check_view_files(folder, data)
        (folder / "page.js").write_text('const s = "runs in the workspace";')
        build.check_view_files(folder, data)


class Item14NoNameRace(unittest.TestCase):
    def test_parallel_conversions_get_distinct_names(self) -> None:
        from mesh_kernel.convert import ConverterRegistry

        d = Path(tempfile.mkdtemp())
        src = d / "src.glb"
        src.write_bytes(tiny_glb())
        out = d / "out"
        results: list[list[Path]] = []

        def run():
            results.append(ConverterRegistry(d).convert(src, "gltf", out, "model"))

        ts = [threading.Thread(target=run) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        names = [r[0].name for r in results]
        self.assertEqual(len(set(names)), 8, names)
        bins = [r[1].name for r in results]
        self.assertEqual(len(set(bins)), 8, bins)


if __name__ == "__main__":
    unittest.main()

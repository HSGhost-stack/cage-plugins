"""Regression tests for the third verification round of mesh/kernel (2b09046)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace

from helpers import FAKE_KEY, PLUGIN, ROOT, seed_models_dev, standalone_kernel

from mesh_kernel.credentials import Credential
from mesh_kernel.errors import InvalidRequest
from mesh_kernel.transport import AuthSpec, ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import MemoryBackend
from test_review2_fixes import raw_request
from test_review_fixes import script


class SlowSender(ReplaySender):
    def __call__(self, out, cancel=None):
        time.sleep(0.3)
        return super().__call__(out, cancel)


def gateway(routes, sender_cls=ReplaySender):
    from mesh_kernel.gateway import LocalGateway

    sender = sender_cls(routes)
    t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), sender)
    cred = Credential(id="ak", adapter="anthropic", secret_ref="mesh/ak", hosts=["api.anthropic.com", "generativelanguage.googleapis.com"])
    t.secret_put(cred, "sk-ant-test")
    return LocalGateway(t), cred, sender


def post(port, path, key, body, header="x-api-key"):
    r = raw_request(port, f"POST /{path} HTTP/1.1\r\nHost: x\r\n{header}: {key}\r\nContent-Length: {len(body)}\r\n\r\n".encode(), body)
    return int(r.split(b" ")[1]), r


MSG_ROUTE = {"method": "POST", "url": "https://api.anthropic.com/v1/messages", "json": {"content": [], "usage": {"input_tokens": 10, "output_tokens": 10}}}


class Item1ParallelRequestsAreReserved(unittest.TestCase):
    def test_parallel_requests_cannot_pass_the_guard_together(self) -> None:
        gw, cred, sender = gateway([MSG_ROUTE] * 20, SlowSender)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=lambda m, i, o: 0.6, guard=lambda total: "over $1" if total > 1.0 else None)
        path = url.split("127.0.0.1:")[1].split("/", 1)[1]
        codes: list[int] = []
        ts = [threading.Thread(target=lambda: codes.append(post(gw.port, path + "/v1/messages", key, b'{"model":"claude-x"}')[0])) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(codes.count(200), 1, codes)
        self.assertEqual(len(sender.calls), 1, "only one request was forwarded")
        self.assertLessEqual(gw.close_session(key)["cost_usd"], 1.0)

    def test_kernel_guard_reserves_across_jobs(self) -> None:
        k, _ = standalone_kernel([])
        k.set_spend_guard(enabled=True, per_call_usd=5, per_day_usd=1.0)
        self.assertIsNone(k.job_cost_guard("ja", 0.6))
        self.assertAlmostEqual(k.quota.reserved("ja"), 0.6)
        self.assertIsNotNone(k.job_cost_guard("jb", 0.6), "0.6 reserved by job a plus 0.6 passes the daily $1")
        self.assertEqual(k.quota.reserved("jb"), 0.0, "nothing is reserved when the check refuses")
        self.assertIsNotNone(k.job_cost_guard("ja", 6.0), "per-call limit on the job's prospective total")


class Item2CallbackChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        self.k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client"})

    def test_only_the_first_authorize_url_names_the_callback(self) -> None:
        sess = SimpleNamespace(callbacks={}, callback_learned=False, listening=lambda port: True)
        first = "https://auth.openai.com/oauth/authorize?redirect_uri=" + urllib.parse.quote("http://localhost:1455/auth/callback", safe="")
        self.k.check_signin_url("cx", first, sess)
        self.k.check_signin_url("cx", "https://auth.openai.com/x?redirect_uri=http%3A%2F%2F127.0.0.1%3A22%2F", sess)
        self.assertEqual(sess.callbacks, {1455: "/auth/callback"})
        self.assertEqual(self.k.check_signin_url("cx", "http://localhost:1455/auth/callback?code=1", sess), "http://localhost:1455/auth/callback?code=1")
        for bad in ("http://127.0.0.1:22/", "http://localhost:1455/auth/callback/../../admin", "http://localhost:1455/auth/callback/",
                    "http://localhost:1455/auth%2Fcallback", "http://localhost:1455//auth/callback", "http://localhost:1455/auth/callbackx"):
            with self.assertRaises(InvalidRequest, msg=bad):
                self.k.check_signin_url("cx", bad, sess)

    def test_a_listener_must_exist(self) -> None:
        sess = SimpleNamespace(callbacks={1455: "/auth/callback"}, callback_learned=True, listening=lambda port: False)
        with self.assertRaises(InvalidRequest):
            self.k.check_signin_url("cx", "http://localhost:1455/auth/callback?code=1", sess)

    def test_unsafe_redirect_uri_is_not_learned(self) -> None:
        sess = SimpleNamespace(callbacks={}, callback_learned=False, listening=lambda port: True)
        self.k.check_signin_url("cx", "https://auth.openai.com/a?redirect_uri=" + urllib.parse.quote("http://localhost:1455/a/../admin", safe=""), sess)
        self.assertEqual(sess.callbacks, {})


class Item3ContentLength(unittest.TestCase):
    def test_non_ascii_or_signed_lengths_are_400(self) -> None:
        gw, cred, _ = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"}, protocol="anthropic")
        path = url.split("127.0.0.1:")[1].split("/", 1)[1]
        for cl in ("²", "+5", "-1", "5 5", "0x10", "١"):
            r = raw_request(gw.port, f"POST /{path}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: {cl}\r\n\r\n".encode("utf-8"))
            self.assertIn(b" 400 ", r.split(b"\r\n")[0], cl)


class Item4ModelShape(unittest.TestCase):
    def test_vendor_shapes_disagreements_and_duplicates(self) -> None:
        from mesh_kernel.gateway import _BadBody, request_model

        self.assertEqual(request_model("/v1beta/models/gemini-x:generateContent", b"{}", "gemini"), "gemini-x")
        self.assertEqual(request_model("/v1/messages", b'{"model":"claude-x"}', "anthropic"), "claude-x")
        for path, body, proto in (
            ("/v1beta/models/gemini-x:generateContent", b'{"model":"gemini-pro"}', "gemini"),
            ("/v1/messages;x=1", b'{"model":"claude-x"}', "anthropic"),
            ("/v1/messages", b'{"model":"claude-x","model":"claude-opus"}', "anthropic"),
            ("/v1/models/claude-opus", b'{"messages":[]}', "anthropic"),
            ("/v1beta/models%2fgemini-x:generateContent", b"{}", "gemini"),
            ("/v1/messages", b'{"model":7}', "anthropic"),
        ):
            with self.assertRaises(_BadBody, msg=(path, body)):
                request_model(path, body, proto)

    def test_gateway_answers_400(self) -> None:
        gw, cred, sender = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"}, protocol="anthropic")
        path = url.split("127.0.0.1:")[1].split("/", 1)[1]
        self.assertEqual(post(gw.port, path + "/v1/messages", key, b'{"model":"claude-x","model":"claude-opus"}')[0], 400)
        self.assertEqual(sender.calls, [])


class Item5AuxiliaryModels(unittest.TestCase):
    def test_background_model_is_the_member_model_and_aux_models_are_allowed(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        fake = script(tmp / "bin/claude", """
import json, os, urllib.request, urllib.error
json.dump(dict(os.environ), open(os.environ["HOME"] + "/env.json", "w"))
base, key = os.environ["ANTHROPIC_BASE_URL"], os.environ["ANTHROPIC_API_KEY"]
codes = {}
for m in ("claude-x", "claude-x-20250929", "claude-fast", "claude-opus-other"):
    req = urllib.request.Request(base + "/v1/messages", data=json.dumps({"model": m}).encode(), headers={"x-api-key": key}, method="POST")
    try:
        codes[m] = urllib.request.urlopen(req).status
    except urllib.error.HTTPError as e:
        codes[m] = [e.code, json.loads(e.read())["error"]["message"]]
json.dump(codes, open(os.environ["HOME"] + "/codes.json", "w"))
print(json.dumps({"result": "ok"}))
""")
        k, _ = standalone_kernel([MSG_ROUTE] * 4, project=tmp, real_home=tmp / "home")
        self.addCleanup(k.gateway.close)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key", "models": ["claude-x", "claude-fast"]})
        k.set_secret("ak", FAKE_KEY)
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "ak"}})
        with self.assertRaises(InvalidRequest):
            k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x", "aux_models": ["claude-opus-other"]}]})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x", "aux_models": ["claude-fast"]}]})
        done = k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        home = k.state_dir / "homes/cc"
        env = json.loads((home / "env.json").read_text())
        for var in ("ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_MODEL"):
            self.assertEqual(env[var], "claude-x", var)
        codes = json.loads((home / "codes.json").read_text())
        # exact match: a dated variant is only allowed through the catalog's model_aliases (round 4)
        self.assertEqual((codes["claude-x"], codes["claude-x-20250929"][0], codes["claude-fast"]), (200, 403, 200))
        self.assertEqual(codes["claude-opus-other"][0], 403)
        self.assertIn("claude-opus-other", codes["claude-opus-other"][1])
        self.assertIn("auxiliary models", codes["claude-opus-other"][1])

    def test_gemini_settings_point_at_the_member_model(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        k, _ = standalone_kernel([], real_home=tmp / "home")
        cred = Credential(id="g", adapter="gemini_cli", kind="subscription", mode="inject")
        k.clis.prepare_home("gemini", cred, False)
        spec = k.clis.spec("gemini")["gateway"]["model_settings"]
        k.clis.apply_settings("gemini", cred, spec, "gemini-x")
        self.assertEqual(json.loads((k.state_dir / "homes/g/.gemini/settings.json").read_text())["model"]["name"], "gemini-x")


class Item6UnpricedIsUnknown(unittest.TestCase):
    def test_unpriced_gateway_traffic_has_unknown_cost(self) -> None:
        gw, cred, _ = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=lambda m, i, o: None)
        path = url.split("127.0.0.1:")[1].split("/", 1)[1]
        self.assertEqual(post(gw.port, path + "/v1/messages", key, b'{"model":"claude-x"}')[0], 200)
        u = gw.close_session(key)
        self.assertEqual((u["cost_usd"], u["unpriced"]), (0.0, 1))  # known part kept, unpriced counted

    def test_job_shows_unknown_cost(self) -> None:
        tmp = Path(tempfile.mkdtemp())
        fake = script(tmp / "bin/claude", """
import json, os, urllib.request
req = urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=b'{"model":"claude-x"}', headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"]}, method="POST")
urllib.request.urlopen(req)
print(json.dumps({"result": "ok"}))
""")
        k, _ = standalone_kernel([MSG_ROUTE], project=tmp, real_home=tmp / "home")
        self.addCleanup(k.gateway.close)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key"})
        k.set_secret("ak", FAKE_KEY)
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "ak"}})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x"}]})
        done = k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertTrue(done.get("cost_unknown"))
        self.assertEqual((done.get("cost_usd"), done.get("cost_unpriced")), (0.0, 1))
        self.assertEqual(k.quota.stats(1)["calls_without_price"], 1, "booked as unknown, not as $0")


class Item7AuthorizeUrls(unittest.TestCase):
    def test_existing_query_is_merged_and_bad_urls_refused(self) -> None:
        from mesh_kernel.oauth import OAuthManager, check_recipes

        rec = {"id": "r", "cli": "codex", "authorizeUrl": "https://auth.r.test/a?prompt=login&audience=api", "tokenUrl": "https://auth.r.test/t",
               "clientId": "c", "redirect": {"host": "localhost", "port": 0, "path": "/cb"}}
        state = Path(tempfile.mkdtemp())
        t = StandaloneTransport(state, MemoryBackend())
        m = OAuthManager(state, [rec], t)
        cred = Credential(id="s", adapter="codex_cli", kind="subscription", mode="inject", secret_ref="mesh/s")
        url = m.start(cred, "r", t.secrets, None)["authorize_url"]
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parts.query)
        self.assertEqual(parts.path, "/a")
        self.assertEqual((q["prompt"], q["audience"], q["client_id"], q["response_type"]), (["login"], ["api"], ["c"], ["code"]))
        self.assertEqual(url.count("?"), 1)
        for bad in ("https://u@auth.r.test/a", "https://auth.r.test\\@evil/a", "https://auth.r.test/a b"):
            self.assertTrue(check_recipes([dict(rec, authorizeUrl=bad)]), bad)
            self.assertTrue(check_recipes([dict(rec, tokenUrl=bad)]), bad)


class Item8BuildScansEverything(unittest.TestCase):
    def test_nested_files_of_root_views(self) -> None:
        sys.path.insert(0, str(ROOT / "scripts"))
        import build  # noqa: E402

        for layout in ({"index.html": "ok", "js/app.js": "runs in the guest"}, {"index.html": "ok", "ui/page.html": "a vm here"}):
            folder = Path(tempfile.mkdtemp()) / "p"
            for rel, txt in layout.items():
                (folder / rel).parent.mkdir(parents=True, exist_ok=True)
                (folder / rel).write_text(txt)
            with self.assertRaises(SystemExit, msg=layout):
                build.check_view_files(folder, {"contributes": {"views": [{"entry": "index.html"}]}})


if __name__ == "__main__":
    unittest.main()

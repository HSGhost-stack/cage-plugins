"""Round-4 review: spend estimates refuse NaN, infinity and negative numbers; the guard fails closed."""
import math
import tempfile
import unittest
from pathlib import Path

from test_review3_fixes import MSG_ROUTE, gateway  # noqa: F401
from helpers import standalone_kernel
from mesh_kernel.errors import InvalidRequest
from mesh_kernel.gateway import _BadBody, request_estimate
from mesh_kernel.kernel import effective_cost_options
from mesh_kernel.quota import QuotaTracker
from mesh_kernel.util import cost_number

TOK = lambda m, i, o: (i + o) * 10 / 1e6  # noqa: E731


class EstimateNumbers(unittest.TestCase):
    def test_cost_number(self):
        for bad in (float("nan"), float("inf"), -1, "-1e9", "NaN", True, "x"):
            with self.assertRaises(InvalidRequest):
                cost_number(bad, "max_tokens", 1000)
        self.assertEqual(cost_number(1000, "max_tokens", 1000), 1000)
        with self.assertRaises(InvalidRequest):  # round 5: over the limit is refused, not clamped
            cost_number(1e12, "max_tokens", 1000)

    def test_gateway_estimate_refuses_nan_and_negative(self):
        for body in (b'{"max_tokens":NaN}', b'{"max_tokens":Infinity}', b'{"max_tokens":-1e9}', b'{"max_tokens":1e400}',
                     b'{"generationConfig":{"maxOutputTokens":-5}}'):
            with self.assertRaises(_BadBody, msg=body):
                request_estimate(TOK, "m", body)
        self.assertTrue(math.isfinite(request_estimate(TOK, "m", b'{"max_tokens":2000000}')))
        with self.assertRaises(_BadBody):  # round 5: over the limit is refused, not clamped
            request_estimate(TOK, "m", b'{"max_tokens":1e15}')

    def test_contract_options_refuse_nan(self):
        for opts, params in (({"max_tokens": float("nan")}, {}), ({}, {"max_tokens": -1}), ({}, {"duration": float("inf")}),
                             ({"count": -3}, {})):
            with self.assertRaises(InvalidRequest):
                effective_cost_options(opts, params)

    def test_guard_fails_closed(self):
        k, _ = standalone_kernel([])
        k.set_spend_guard(enabled=True, per_call_usd=100, per_day_usd=1.0)
        self.assertIsNotNone(k.job_cost_guard("j", float("nan")))
        self.assertIsNotNone(k.job_cost_guard("j", -1.0))
        q = QuotaTracker(Path(tempfile.mkdtemp()))
        self.assertIsNotNone(q.guarded_reserve("j", float("nan"), 1.0, None))
        with self.assertRaises(InvalidRequest):
            q.reserve("j", float("nan"))
        # a poisoned ledger entry refuses instead of letting every comparison pass
        q._store.update(lambda d: d.setdefault("pending", {}).__setitem__("old", {"usd": float("nan"), "at": 0}))
        self.assertIsNotNone(q.guarded_reserve("j2", 0.1, 1.0, None))


class GatewayNaNPoison(unittest.TestCase):
    def test_one_nan_request_cannot_open_the_cap(self):
        import http.client
        from mesh_kernel.transport import AuthSpec

        gw, cred, sender = gateway([MSG_ROUTE] * 40)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=TOK, guard=lambda total: "over $1" if total > 1.0 else None)
        path = "/" + url.split("127.0.0.1:")[1].split("/", 1)[1] + "/v1/messages"

        def post(body):
            c = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
            c.request("POST", path, body=body, headers={"x-api-key": key, "Content-Type": "application/json"})
            r = c.getresponse(); r.read(); c.close()
            return r.status

        self.assertEqual(post(b'{"model":"claude-x","max_tokens":NaN}'), 400)
        self.assertEqual(post(b'{"model":"claude-x","max_tokens":-1e9}'), 400)
        # the session's reservation stayed finite, so an estimate over the cap ($2) is still refused
        self.assertEqual(post(b'{"model":"claude-x","max_tokens":200000}'), 402)
        gw.close_session(key)
        gw.close()


AUTH = None


def _auth():
    from mesh_kernel.transport import AuthSpec

    return AuthSpec("header", "x-api-key", "{secret}")


def _path(url):
    return "/" + url.split("127.0.0.1:")[1].split("/", 1)[1]


def _post(port, path, key, body, headers=None):
    import http.client

    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"x-api-key": key, "Content-Type": "application/json"}
    h.update(headers or {})
    c.request("POST", path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


class Item3NoUmask(unittest.TestCase):
    def test_unix_session_never_changes_umask(self):
        import os
        import stat
        from unittest import mock

        gw, cred, _ = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        d = Path(tempfile.mkdtemp()) / "gw" / "x1"
        with mock.patch("os.umask", side_effect=AssertionError("os.umask is process-wide")):
            _prefix, key, sock = gw.open_unix(cred, "https://api.anthropic.com", _auth(), d, allowed_models={"claude-x"}, protocol="anthropic")
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(sock).st_mode), 0o600)
        gw.close_session(key)


class Item4KnownCostStays(unittest.TestCase):
    def test_known_sum_and_unpriced_count(self):
        gw, cred, _ = gateway([MSG_ROUTE] * 4)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", _auth(), allowed_models={"claude-x", "claude-fast"}, protocol="anthropic",
                           pricer=lambda m, i, o: 2.5 if m == "claude-x" else None)
        for m in ("claude-x", "claude-x", "claude-fast"):
            self.assertEqual(_post(gw.port, _path(url) + "/v1/messages", key, ('{"model":"%s"}' % m).encode())[0], 200)
        u = gw.close_session(key)
        self.assertEqual((u["cost_usd"], u["unpriced"]), (5.0, 1))
        k, _ = standalone_kernel([])
        k.quota.record("ak", "code", u["cost_usd"], u, adapter="anthropic", unpriced=u["unpriced"])
        self.assertAlmostEqual(k.quota.spend_today(), 5.0, msg="the known $5 counts toward the caps")
        self.assertEqual(k.quota.stats(1)["calls_without_price"], 1)


class Item5GatewayPaths(unittest.TestCase):
    def test_normalise_path(self):
        from mesh_kernel.gateway import normalise_path

        self.assertEqual(normalise_path("/v1/mess%61ges"), "/v1/messages")
        for bad in ("/v1/messages/%2e%2e/x", "/v1/%2E/x", "/v1/a%2fb", "/v1/a%5cb", "/v1/%252e%252e/x", "/v1/../x", "/v1/./x",
                    "/v1//x", "/v1/x;a=1", "/v1/a\\b", "/v1/a%00b", "/v1/a%E2%80%8Bb"):
            with self.assertRaises(_BadBody, msg=bad):
                normalise_path(bad)

    def test_gemini_path_shapes(self):
        from mesh_kernel.gateway import request_model

        ok = {"/v1beta/models/gemini-x:generateContent": "gemini-x", "/v1/models/gemini-x:streamGenerateContent": "gemini-x",
              "/v1beta/models/gemini-x:countTokens": "gemini-x"}
        for path, model in ok.items():
            self.assertEqual(request_model(path, b"{}", "gemini"), model)
        self.assertIsNone(request_model("/v1beta/models", None, "gemini", "GET"))
        for path, body in (("/v1beta/tunedModels/foo:generateContent", b'{"model":"gemini-x"}'),
                           ("/v1beta/models/gemini-x:batchGenerateContent", b"{}"),
                           ("/v1beta/models/gemini-x:generateContent/", b"{}"),
                           ("/v1beta/cachedContents", b'{"model":"gemini-x"}'),
                           ("/v1beta/models", b'{"model":"gemini-x"}')):
            with self.assertRaises(_BadBody, msg=path):
                request_model(path, body, "gemini")
        with self.assertRaises(_BadBody):
            request_model("/v1beta/models/gemini-x:generateContent", b'{"model":"models/gemini-pro"}', "gemini")

    def test_forwarded_path_is_the_normalised_one(self):
        gw, cred, sender = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", _auth(), allowed_models={"claude-x"}, protocol="anthropic")
        self.assertEqual(_post(gw.port, _path(url) + "/v1/mess%61ges", key, b'{"model":"claude-x"}')[0], 200)
        self.assertEqual(sender.calls[-1].url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(_post(gw.port, _path(url) + "/v1/messages/%2e%2e/models", key, b'{"model":"claude-x"}')[0], 400)


class DuplicateContentLength(unittest.TestCase):
    def test_two_different_lengths_are_refused(self):
        from test_review2_fixes import raw_request

        gw, cred, sender = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", _auth(), allowed_models={"claude-x"}, protocol="anthropic")
        body = b'{"model":"claude-x"}'
        head = (f"POST {_path(url)}/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {key}\r\nContent-Length: {len(body)}\r\n"
                f"Content-Length: {len(body) + 5}\r\nConnection: close\r\n\r\n").encode()
        self.assertTrue(raw_request(gw.port, head, body).startswith(b"HTTP/1.1 400"))
        self.assertEqual(len(sender.calls), 0)


class Item10Usage(unittest.TestCase):
    def test_thinking_and_cache_tokens(self):
        from mesh_kernel.gateway import cache_usage_of, usage_of

        self.assertEqual(usage_of(b'{"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":5,"thoughtsTokenCount":5000}}'), (10, 5005))
        body = b'{"usage":{"input_tokens":3,"cache_creation_input_tokens":90000,"cache_read_input_tokens":50000,"output_tokens":5}}'
        self.assertEqual(cache_usage_of(body), (50000, 90000))
        self.assertEqual(usage_of(b'{"usage":{"input_tokens":NaN,"output_tokens":-4}}'), (0, 0))

    def test_cache_tokens_are_priced(self):
        from helpers import seed_models_dev

        k, _ = standalone_kernel([])
        seed_models_dev(k, {"anthropic": {"models": {"claude-x": {"cost": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}},
                                                      "claude-y": {"cost": {"input": 2, "output": 10}}}}})
        self.assertAlmostEqual(k.token_cost("anthropic", "claude-x", 0, 0, cache_read=1e6, cache_write=1e6), 4.05)
        # no cache prices known: never cheaper than input (read) and 1.25x input (write)
        self.assertAlmostEqual(k.token_cost("anthropic", "claude-y", 0, 0, cache_read=1e6, cache_write=1e6), 2 + 2.5)

    def test_gateway_books_cache_tokens(self):
        route = dict(MSG_ROUTE, json={"content": [], "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 1000}})
        gw, cred, _ = gateway([route])
        self.addCleanup(gw.close)
        seen = []
        url, key = gw.open(cred, "https://api.anthropic.com", _auth(), allowed_models={"claude-x"}, protocol="anthropic",
                           pricer=lambda m, i, o, cache_read=0, cache_write=0: seen.append(cache_read) or 0.01)
        _post(gw.port, _path(url) + "/v1/messages", key, b'{"model":"claude-x"}')
        u = gw.close_session(key)
        self.assertIn(1000, seen)
        self.assertEqual(u["cache_read_tokens"], 1000)


class AuxModelsExact(unittest.TestCase):
    def test_exact_match_only(self):
        from mesh_kernel.gateway import model_allowed

        for m in ("gpt-4o-2024-05-13", "gpt-4o-latest", "gpt-4o-mini"):
            self.assertFalse(model_allowed(m, {"gpt-4o"}), m)
        self.assertTrue(model_allowed("gpt-4o", {"gpt-4o"}))

    def test_catalog_lists_cli_expansions(self):
        import json as _json
        from helpers import PLUGIN

        clis = _json.loads((PLUGIN / "catalog/clis.json").read_text())["clis"]
        self.assertIn("claude-sonnet-4-5-20250929", clis["claude"]["model_aliases"]["claude-sonnet-4-5"])

    def test_aux_without_upstream_list_needs_a_known_model(self):
        from helpers import FAKE_KEY, seed_models_dev

        k, _ = standalone_kernel([])
        seed_models_dev(k, {"anthropic": {"models": {"claude-x": {}, "claude-opus-4-1": {}}}, "openai": {"models": {"gpt-5": {}}}})
        k.put_credential({"id": "an", "adapter": "anthropic", "kind": "api_key"})
        k.set_secret("an", FAKE_KEY)
        k.put_credential({"id": "cn", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"upstream": "an"}})
        with self.assertRaises(InvalidRequest):
            k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cn", "model": "claude-x", "aux_models": ["gpt-5"]}]})
        with self.assertRaises(InvalidRequest):
            k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cn", "model": "claude-x", "aux_models": ["made-up"]}]})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cn", "model": "claude-x", "aux_models": ["claude-opus-4-1"]}]})


class Item9NoLeakOnSetupFailure(unittest.TestCase):
    def test_gateway_session_closed_when_settings_fail(self):
        from unittest import mock
        from helpers import FAKE_KEY
        from test_review_fixes import script

        tmp = Path(tempfile.mkdtemp())
        fake = script(tmp / "bin/claude", "print('{}')")
        k, _ = standalone_kernel([MSG_ROUTE], project=tmp, real_home=tmp / "home")
        self.addCleanup(k.gateway.close)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "ak", "adapter": "anthropic", "kind": "api_key", "models": ["claude-x"]})
        k.set_secret("ak", FAKE_KEY)
        k.put_credential({"id": "cc", "adapter": "claude_cli", "kind": "subscription", "mode": "inject", "extra": {"bin": str(fake), "upstream": "ak"}})
        k.put_route({"id": "c", "capability": "code", "members": [{"credential": "cc", "model": "claude-x"}]})
        with mock.patch.object(k.clis, "apply_settings", side_effect=OSError("disk full")):
            done = k.job_status(k.submit_job("code", {"task": "x"})["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "failed", done)
        self.assertEqual(k.gateway.active(), 0, "the gateway session did not outlive the failure")


SECRET = "sk-ant-stream-test-0123456789"


def _slow_upstream(pause=1.0):
    """A local vendor that streams SSE: one event, a pause, then the rest (echoing the
    secret split across two writes)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class U(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            def chunk(b):
                self.wfile.write(b"%x\r\n" % len(b) + b + b"\r\n")
                self.wfile.flush()

            chunk(b'data: {"type":"message_start","message":{"usage":{"input_tokens":7}}}\n\n')
            import time as _t
            _t.sleep(pause)
            half = len(SECRET) // 2
            chunk(b"data: {\"echo\":\"" + SECRET[:half].encode())
            chunk(SECRET[half:].encode() + b'"}\n\n')
            chunk(b'data: {"type":"message_delta","usage":{"output_tokens":9}}\n\n')
            self.wfile.write(b"0\r\n\r\n")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), U)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class Item2Streaming(unittest.TestCase):
    def test_sse_arrives_as_produced_and_redacted(self):
        import http.client
        import time as _t
        from mesh_kernel.credentials import Credential
        from mesh_kernel.gateway import LocalGateway
        from mesh_kernel.transport import StandaloneTransport
        from mesh_kernel.transport.secretstore import MemoryBackend
        from mesh_kernel.transport.sender import urllib_send

        up = _slow_upstream(1.0)
        self.addCleanup(up.shutdown)
        port = up.server_address[1]
        t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), urllib_send)
        cred = Credential(id="ak", adapter="anthropic", secret_ref="mesh/ak", hosts=[f"127.0.0.1:{port}"])
        t.secret_put(cred, SECRET)
        gw = LocalGateway(t)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, f"http://127.0.0.1:{port}", _auth(), allowed_models={"claude-x"}, protocol="anthropic",
                           pricer=lambda m, i, o: (i + o) / 1e6)
        c = http.client.HTTPConnection("127.0.0.1", gw.port, timeout=10)
        start = _t.monotonic()
        c.request("POST", _path(url) + "/v1/messages", body=b'{"model":"claude-x","stream":true}',
                  headers={"x-api-key": key, "Content-Type": "application/json", "Accept-Encoding": "gzip"})
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        first = r.read1(65536)
        self.assertIn(b"message_start", first)
        self.assertLess(_t.monotonic() - start, 0.8, "the first event is relayed before the upstream finishes")
        rest = r.read()
        c.close()
        self.assertGreaterEqual(_t.monotonic() - start, 0.9)
        self.assertNotIn(SECRET.encode(), first + rest, "a secret split across writes is still redacted")
        self.assertIn(b"[redacted]", rest)
        u = gw.close_session(key)
        self.assertEqual((u["input_tokens"], u["output_tokens"]), (7, 9), "usage read from the relayed copy")

    def test_forwarder_outlasts_the_gateway_upstream_timeout(self):
        import re as _re
        from helpers import PLUGIN
        from mesh_kernel.gateway import UPSTREAM_TIMEOUT

        src = (PLUGIN / "bin/mesh-tcp-unix").read_text()
        up = int(_re.search(r"^GATEWAY_UPSTREAM_SECONDS = (\d+)", src, _re.M).group(1))
        self.assertEqual(up, UPSTREAM_TIMEOUT, "the forwarder knows the gateway's timeout")
        self.assertIn("IDLE_SECONDS = GATEWAY_UPSTREAM_SECONDS + 120", src)


class Item8ForwarderKeyCheck(unittest.TestCase):
    def setUp(self):
        import hashlib
        import subprocess
        import sys
        from helpers import PLUGIN

        self.gw, cred, self.sender = gateway([MSG_ROUTE] * 4)
        self.addCleanup(self.gw.close)
        d = Path(tempfile.mkdtemp()) / "gw" / "f1"
        self.prefix, self.key, sock = self.gw.open_unix(cred, "https://api.anthropic.com", _auth(), d, allowed_models={"claude-x"},
                                                        protocol="anthropic")
        self.proc = subprocess.Popen([sys.executable, str(PLUGIN / "bin/mesh-tcp-unix"), sock], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self.proc.kill)
        self.proc.stdin.write(hashlib.sha256(self.key.encode()).hexdigest().encode() + b"\n")
        self.proc.stdin.flush()
        self.port = int(self.proc.stdout.readline())

    def _req(self, key):
        return _post(self.port, self.prefix + "/v1/messages", key, b'{"model":"claude-x"}')[0]

    def test_wrong_key_is_refused_by_the_forwarder(self):
        self.assertEqual(self._req("mesh-wrong"), 401)
        self.assertEqual(len(self.sender.calls), 0)
        self.assertEqual(self._req(self.key), 200)

    def test_idle_connections_cannot_lock_the_job_out(self):
        import socket
        import time as _t

        idle = [socket.create_connection(("127.0.0.1", self.port)) for _ in range(40)]
        self.addCleanup(lambda: [x.close() for x in idle])
        self.assertEqual(self._req(self.key), 200, "the job's own request still gets through")
        _t.sleep(6)
        idle[0].settimeout(2)
        self.assertEqual(idle[0].recv(10), b"", "an unauthenticated connection is closed after 5 s")


class Item6CallbackLearning(unittest.TestCase):
    def setUp(self):
        self.k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        self.k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client"})

    def test_only_the_logins_authorize_url_teaches_the_callback(self):
        import urllib.parse
        from types import SimpleNamespace

        q = lambda u: urllib.parse.quote(u, safe="")  # noqa: E731
        sess = SimpleNamespace(callbacks={}, callback_learned=False, listening=lambda port: True)
        # a help page and another page with a redirect_uri do not use up the learning
        self.k.check_signin_url("cx", "https://auth.openai.com/help", sess)
        self.k.check_signin_url("cx", "https://chatgpt.com/x?redirect_uri=" + q("http://localhost:2222/auth/callback"), sess)
        self.assertEqual((sess.callbacks, sess.callback_learned), ({}, False))
        self.k.check_signin_url("cx", "https://auth.openai.com/oauth/authorize?redirect_uri=" + q("http://localhost:1455/auth/callback"), sess)
        self.assertEqual((sess.callbacks, sess.callback_learned), ({1455: "/auth/callback"}, True))

    def test_listener_must_be_the_logins_own_socket(self):
        import socket
        import subprocess
        from types import SimpleNamespace
        from mesh_kernel.clis import LoginSession

        other = socket.socket()
        other.bind(("127.0.0.1", 0))
        other.listen(1)
        self.addCleanup(other.close)
        proc = subprocess.Popen(["sleep", "5"])
        self.addCleanup(proc.kill)
        fake = SimpleNamespace(proc=proc)
        fake.process_tree = lambda: LoginSession.process_tree(fake)
        self.assertFalse(LoginSession.listening(fake, other.getsockname()[1]),
                         "a port held by a process outside the login's tree does not count")
        mine = SimpleNamespace(proc=SimpleNamespace(pid=__import__("os").getpid()))
        mine.process_tree = lambda: [mine.proc.pid]
        self.assertTrue(LoginSession.listening(mine, other.getsockname()[1]), "the tree's own listening socket counts")


class Item7PreviewIntegrity(unittest.TestCase):
    def setUp(self):
        from helpers import add_fal, fal_rodin_routes, standalone_kernel as sk

        self.tmp = Path(tempfile.mkdtemp())
        self.k, _ = sk(fal_rodin_routes(), project=self.tmp)
        add_fal(self.k)
        self.k.set_spend_guard(enabled=False)
        jid = self.k.submit_job("3d.generate", {"prompt": "a crate"})["job_id"]
        self.done = self.k.job_status(jid, wait_seconds=30)
        self.assertEqual(self.done["status"], "succeeded", self.done)
        self.jid = jid
        self.rel = self.done["files"][0]["path"]

    def _preview(self):
        from mesh_kernel.api import PANEL

        return PANEL["jobs.preview"](self.k, {"job_id": self.jid, "path": self.rel})

    def test_reads_the_recorded_file(self):
        self.assertIn("data_url", self._preview())

    def test_symlink_swap_is_refused(self):
        import os

        secret = self.tmp.parent / ("outside-" + os.urandom(4).hex())
        secret.write_text("private key material")
        target = self.tmp / self.rel
        target.unlink()
        os.symlink(secret, target)
        with self.assertRaises(InvalidRequest):
            self._preview()

    def test_replaced_file_is_refused(self):
        target = self.tmp / self.rel
        target.unlink()
        target.write_bytes(b"something else")
        with self.assertRaises(InvalidRequest):
            self._preview()

    def test_symlinked_folder_is_refused(self):
        import os
        import shutil

        target = self.tmp / self.rel
        folder = target.parent
        moved = self.tmp.parent / ("moved-" + os.urandom(4).hex())
        shutil.move(str(folder), str(moved))
        os.symlink(moved, folder)
        with self.assertRaises(InvalidRequest):
            self._preview()

    def test_media_cap_is_lower(self):
        from mesh_kernel.api import MEDIA_MAX_BYTES, PREVIEW_MAX_BYTES

        self.assertLessEqual(MEDIA_MAX_BYTES, 100 * 1024 * 1024)
        self.assertEqual(PREVIEW_MAX_BYTES, 25 * 1024 * 1024)


class UrlCharacters(unittest.TestCase):
    def test_recipe_urls(self):
        from mesh_kernel.oauth import check_recipes

        base = {"id": "r", "cli": "codex", "tokenUrl": "https://auth.r.test/t", "clientId": "c", "redirect": {"host": "localhost", "port": 0, "path": "/cb"}}
        for bad in ("https://auth.r.test/a\u200b", "https://auth.r.test/a\x7f", "https://auth.r.test%40evil.test/a", "https://auth.r.test/a%40b",
                    "https://auth.r.test#@evil.test/", "https://auth.r.test/\u00e4", "https://auth.r.test/a\u3000"):
            self.assertTrue(check_recipes([dict(base, authorizeUrl=bad)]), bad)
            self.assertTrue(check_recipes([dict(base, authorizeUrl="https://auth.r.test/a", tokenUrl=bad)]), bad)
        self.assertEqual(check_recipes([dict(base, authorizeUrl="https://auth.r.test/a?prompt=login")]), [])

    def test_signin_urls(self):
        from mesh_kernel.util import checked_url

        for bad in ("https://auth.openai.com/a\u200b", "https://auth.openai.com/a\x7f", "https://auth.openai.com%40evil.test/a",
                    "https://auth.openai.com\u200b/a"):
            with self.assertRaises(InvalidRequest, msg=repr(bad)):
                checked_url(bad, ["auth.openai.com"])


class BuildScanBreadth(unittest.TestCase):
    def _trial(self, layout, entry="index.html", link=None):
        import os
        import sys
        from helpers import ROOT

        sys.path.insert(0, str(ROOT / "scripts"))
        import build

        folder = Path(tempfile.mkdtemp()) / "p"
        for rel, txt in layout.items():
            (folder / rel).parent.mkdir(parents=True, exist_ok=True)
            (folder / rel).write_text(txt)
        if link:
            ext = Path(tempfile.mkdtemp())
            (ext / "x.js").write_text("fine")
            os.symlink(ext, folder / link)
        try:
            build.check_view_files(folder, {"contributes": {"views": [{"entry": entry}]}})
            return False
        except SystemExit:
            return True

    def test_svg_md_nested_and_symlinks(self):
        bad = "a " + "v" + "m here"
        self.assertTrue(self._trial({"index.html": "ok", "img/a.svg": f"<svg><text>{bad}</text></svg>"}))
        self.assertTrue(self._trial({"index.html": "ok", "docs/a.md": bad}))
        self.assertTrue(self._trial({"index.html": "ok", "sub/plugin.json": bad}))
        self.assertTrue(self._trial({"index.html": "ok"}, link="lib"), "a symlinked folder is refused")
        self.assertFalse(self._trial({"index.html": "ok", "img/a.svg": "<svg/>"}))


if __name__ == "__main__":
    unittest.main()

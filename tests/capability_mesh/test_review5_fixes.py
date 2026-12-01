"""Regression tests for the round-5 review of the capability-mesh kernel."""
import hashlib
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

from helpers import PLUGIN, seed_models_dev, standalone_kernel
from test_review3_fixes import MSG_ROUTE, gateway, post
from mesh_kernel.credentials import Credential
from mesh_kernel.errors import InvalidRequest
from mesh_kernel.gateway import LocalGateway, _BadBody, normalise_path, read_usage, request_estimate, request_model, usage_of
from mesh_kernel.transport import AuthSpec, ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import MemoryBackend

TOK = lambda m, i, o, **kw: (i + o) * 10 / 1e6  # noqa: E731
GEM = "https://generativelanguage.googleapis.com"
OAI = "https://api.openai.com/v1"


def _gw(routes):
    sender = ReplaySender(routes)
    t = StandaloneTransport(Path(tempfile.mkdtemp()), MemoryBackend(), sender)
    cred = Credential(id="up", adapter="openai", secret_ref="mesh/up",
                      hosts=["api.openai.com", "api.anthropic.com", "generativelanguage.googleapis.com"])
    t.secret_put(cred, "sk-test-not-real")
    return LocalGateway(t), cred, sender


def _prefix(url):
    return url.split("127.0.0.1:")[1].split("/", 1)[1]


class H1UnreadableUsageIsBookedAtTheEstimate(unittest.TestCase):
    GEM_ARRAY = json.dumps([{"candidates": [{"content": {"parts": [{"text": "x"}]}}]},
                            {"candidates": [], "usageMetadata": {"promptTokenCount": 100000, "candidatesTokenCount": 60000}}])

    def test_gemini_json_array_stream_is_read(self):
        self.assertEqual(usage_of(self.GEM_ARRAY.encode()), (100000, 60000))
        self.assertTrue(read_usage(self.GEM_ARRAY.encode())[4])

    def test_gemini_array_stream_trips_the_guard(self):
        routes = [{"method": "POST", "url": f"{GEM}/v1beta/models/gemini-2.5-pro:streamGenerateContent", "text": self.GEM_ARRAY}] * 5
        gw, cred, _ = _gw(routes)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, GEM, AuthSpec("header", "x-goog-api-key", "{secret}"), allowed_models={"gemini-2.5-pro"},
                           protocol="gemini", pricer=lambda m, i, o, **kw: (i * 1.25 + o * 10) / 1e6,
                           guard=lambda total: "over $1" if total > 1.0 else None)
        codes = [post(gw.port, _prefix(url) + "/v1beta/models/gemini-2.5-pro:streamGenerateContent", key, b'{"contents":[]}',
                      header="x-goog-api-key")[0] for _ in range(5)]
        self.assertIn(402, codes)
        # round 6: the larger default output estimate trips the guard one request earlier
        self.assertGreater(gw.close_session(key)["cost_usd"], 0.7, "the real usage from the array is booked")

    def test_stream_without_usage_books_the_estimate(self):
        sse = "data: " + json.dumps({"choices": [{"delta": {"content": "hi"}}]}) + "\n\ndata: [DONE]\n\n"
        gw, cred, sender = _gw([{"method": "POST", "url": f"{OAI}/chat/completions", "text": sse}] * 3)
        self.addCleanup(gw.close)
        url, key = gw.open(cred, OAI, AuthSpec("header", "Authorization", "Bearer {secret}"), allowed_models={"gpt-x"},
                           protocol="openai", pricer=TOK)
        body = b'{"model":"gpt-x","stream":true,"max_tokens":1000}'
        code, _ = post(gw.port, _prefix(url) + "/chat/completions", key, body, header="x-api-key")
        self.assertEqual(code, 200)
        u = gw.close_session(key)
        self.assertEqual(u["estimated"], 1)
        self.assertAlmostEqual(u["cost_usd"], round(request_estimate(TOK, "gpt-x", body), 6), places=6)
        self.assertGreater(u["cost_usd"], 0.0, "never booked at $0")
        sent = json.loads(sender.calls[-1].body)
        self.assertEqual(sent["stream_options"], {"include_usage": True}, "a chat stream is asked to report its usage")

    def test_token_counting_is_free(self):
        gw, cred, _ = _gw([{"method": "POST", "url": "https://api.anthropic.com/v1/messages/count_tokens", "json": {"input_tokens": 5}}])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=TOK)
        self.assertEqual(post(gw.port, _prefix(url) + "/v1/messages/count_tokens", key, b'{"model":"claude-x"}')[0], 200)
        u = gw.close_session(key)
        self.assertEqual((u["cost_usd"], u["estimated"]), (0.0, 0))

    def test_error_answers_are_not_booked(self):
        gw, cred, _ = _gw([{"method": "POST", "url": "https://api.anthropic.com/v1/messages", "status": 400, "json": {"error": {}}}])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=TOK)
        self.assertEqual(post(gw.port, _prefix(url) + "/v1/messages", key, b'{"model":"claude-x"}')[0], 400)
        self.assertEqual(gw.close_session(key)["estimated"], 0)


def _forwarder_module(idle):
    src = PLUGIN / "bin/mesh-tcp-unix"
    mod = types.ModuleType("fwd")
    exec(compile(src.read_text(), str(src), "exec"), mod.__dict__)
    mod.IDLE_SECONDS = idle
    return mod


class M1ForwarderIdleMeansBothDirections(unittest.TestCase):
    def _run(self, idle, answer):
        mod = _forwarder_module(idle)
        d = tempfile.mkdtemp()
        path = os.path.join(d, "gw.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        self.addCleanup(srv.close)

        def gateway_side():
            c, _ = srv.accept()
            c.recv(65536)
            try:
                answer(c)
            except OSError:
                pass
            finally:
                c.close()

        threading.Thread(target=gateway_side, daemon=True).start()
        a, b = socket.socketpair()
        pend, auth = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
        pend.acquire()
        threading.Thread(target=mod.serve, args=(b, path, hashlib.sha256(b"k").hexdigest(), pend, auth), daemon=True).start()
        a.sendall(b"POST /x HTTP/1.1\r\nAuthorization: Bearer k\r\n\r\n")
        a.settimeout(10)
        got, t0 = b"", time.monotonic()
        while True:
            try:
                x = a.recv(65536)
            except OSError:
                break
            if not x:
                break
            got += x
        return got, time.monotonic() - t0

    def test_a_flowing_answer_is_not_cut(self):
        def answer(c):
            c.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            for _ in range(10):  # flows for 3 s, longer than the idle limit, a piece every 0.3 s
                c.sendall(b"5\r\npiece\r\n")
                time.sleep(0.3)
            c.sendall(b"0\r\n\r\n")

        got, _ = self._run(1.0, answer)
        self.assertEqual(got.count(b"piece"), 10)
        self.assertTrue(got.endswith(b"0\r\n\r\n"))

    def test_silence_both_ways_still_ends_the_link(self):
        got, took = self._run(0.5, lambda c: (c.sendall(b"HTTP/1.1 200 OK\r\n\r\n"), time.sleep(4)))
        self.assertLess(took, 3.0, "no bytes either way for the idle limit closes the connection")


class M2PathAllowLists(unittest.TestCase):
    def _code(self, proto, method, path, body=b""):
        try:
            request_model(normalise_path(path), body or None, proto, method)
            return 200
        except _BadBody as exc:
            return exc.status

    def test_only_model_calls_and_listing(self):
        for proto, method, path in (("openai", "GET", "/v1/files"), ("openai", "GET", "/v1/files/file-abc/content"),
                                    ("openai", "GET", "/v1/organization/users"), ("anthropic", "GET", "/v1/messages/batches/x/results"),
                                    ("anthropic", "GET", "/v1/files"), ("openai", "POST", "/v1/fine_tuning/jobs"),
                                    ("anthropic", "POST", "/v1/messages/batches"), ("openai", "GET", "/responses"),
                                    ("gemini", "GET", "/v1beta/models/gemini-2.5-pro:generateContent")):
            body = b'{"model":"m"}' if method == "POST" else b""
            self.assertEqual(self._code(proto, method, path, body), 403, (proto, method, path))
        for proto, method, path in (("openai", "POST", "/responses"), ("openai", "POST", "/chat/completions"),
                                    ("openai", "POST", "/v1/embeddings"), ("openai", "GET", "/models"),
                                    ("anthropic", "POST", "/v1/messages"), ("anthropic", "POST", "/v1/messages/count_tokens"),
                                    ("anthropic", "GET", "/v1/models"), ("gemini", "POST", "/v1beta/models/m:generateContent")):
            body = b'{"model":"m"}' if method == "POST" and proto != "gemini" else (b"{}" if method == "POST" else b"")
            self.assertEqual(self._code(proto, method, path, body), 200, (proto, method, path))

    def test_refused_path_is_never_forwarded(self):
        gw, cred, sender = _gw([])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, OAI, AuthSpec("header", "Authorization", "Bearer {secret}"), allowed_models={"gpt-x"},
                           protocol="openai", pricer=TOK)
        self.assertEqual(post(gw.port, _prefix(url) + "/fine_tuning/jobs", key, b'{"model":"gpt-x"}')[0], 403)
        self.assertEqual(len(sender.calls), 0)


class M3ListenerCheckWithForeignHops(unittest.TestCase):
    def setUp(self):
        if os.access("/proc/1/fd", os.R_OK):
            self.skipTest("needs a process whose fds this user cannot read (pid 1 as non-root)")
        from mesh_kernel.clis import LoginSession

        self.LS = LoginSession
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.addCleanup(self.srv.close)
        self.port = self.srv.getsockname()[1]
        self.child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(self.child.kill)

    def _listening(self, tree, port):
        s = self.LS.__new__(self.LS)
        s.process_tree = lambda: tree
        return s.listening(port)

    def test_root_owned_hop_does_not_skip_the_check(self):
        self.assertIs(self._listening([self.child.pid, 1], self.port), False, "a foreign listener is still refused")
        self.assertIs(self._listening([os.getpid(), 1], self.port), True)

    def test_no_readable_process_cannot_be_verified(self):
        # round 6: no namespace-wide fallback (the root hop's table is the host's): unknown
        self.assertIsNone(self._listening([1], self.port))

    def test_unknown_is_refused(self):
        k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        k.put_credential({"id": "cx", "adapter": "codex_cli", "kind": "subscription", "mode": "official_client"})
        sess = SimpleNamespace(callbacks={1455: "/auth/callback"}, callback_learned=True, listening=lambda port: None)
        with self.assertRaises(InvalidRequest):
            k.check_signin_url("cx", "http://localhost:1455/auth/callback?code=x", sess)


class L1HugeIntegers(unittest.TestCase):
    def test_gateway_answers_400(self):
        gw, cred, sender = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=TOK, guard=lambda t: None)
        body = b'{"model":"claude-x","max_tokens":1' + b"0" * 400 + b"}"
        self.assertEqual(post(gw.port, _prefix(url) + "/v1/messages", key, body)[0], 400)
        self.assertEqual(len(sender.calls), 0)

    def test_contract_option(self):
        from mesh_kernel.kernel import effective_cost_options

        with self.assertRaises(InvalidRequest):
            effective_cost_options({"count": 10 ** 400}, {})

    def test_an_unexpected_error_still_gets_an_answer(self):
        gw, cred, _ = gateway([MSG_ROUTE])
        self.addCleanup(gw.close)

        def broken(*a, **kw):
            raise RuntimeError("pricer bug")

        url, key = gw.open(cred, "https://api.anthropic.com", AuthSpec("header", "x-api-key", "{secret}"), allowed_models={"claude-x"},
                           protocol="anthropic", pricer=broken)
        self.assertEqual(post(gw.port, _prefix(url) + "/v1/messages", key, b'{"model":"claude-x"}')[0], 500)


class L2PoisonedLedger(unittest.TestCase):
    def setUp(self):
        from mesh_kernel.quota import QuotaTracker

        self.q = QuotaTracker(Path(tempfile.mkdtemp()))
        now = time.time()
        self.q._store.update(lambda d: d.setdefault("credentials", {}).setdefault("c", {
            "events": [[now, float("nan"), "text", "x", False, False], [now, 3.0, "text", "x", False, False]],
            "exhausted_until": 0, "balance": None}))
        self.cred = Credential(id="c", adapter="openai", caps={"daily_usd": 10})

    def test_caps_count_as_reached_and_repair_clears_it(self):
        until, why = self.q.blocked_until(self.cred)
        self.assertGreater(until, time.time())
        self.assertIn("repair", why)
        self.assertEqual(self.q.stats()["ledger_bad"], 1)
        self.assertIsNotNone(self.q.guarded_reserve("j", 1.0, 100.0, None))
        self.assertEqual(self.q.repair(), {"events": 1, "pending": 0})
        self.assertEqual(self.q.blocked_until(self.cred), (0.0, ""))
        self.assertEqual(self.q.stats()["ledger_bad"], 0)
        self.assertIsNone(self.q.guarded_reserve("j", 1.0, 100.0, None))

    def test_panel_action(self):
        from mesh_kernel.api import PANEL

        self.assertIn("spend.repair_ledger", PANEL)


class L3Estimates(unittest.TestCase):
    def test_snake_case_n_and_candidates(self):
        base = request_estimate(TOK, "m", b'{"max_tokens":1000}')
        self.assertAlmostEqual(request_estimate(TOK, "m", b'{"generation_config":{"max_output_tokens":100000}}'),
                               TOK("m", len(b'{"generation_config":{"max_output_tokens":100000}}') / 3.0, 100000))
        self.assertGreater(request_estimate(TOK, "m", b'{"max_tokens":1000,"n":8}'), base * 7)
        self.assertGreater(request_estimate(TOK, "m", b'{"generationConfig":{"maxOutputTokens":1000,"candidateCount":4}}'), base * 3)

    def test_over_limit_is_refused(self):
        from mesh_kernel.kernel import effective_cost_options

        with self.assertRaises(InvalidRequest):
            effective_cost_options({"count": 5000}, {})
        for body in (b'{"max_tokens":1000,"n":5000}', b'{"max_tokens":3000000}'):
            with self.assertRaises(_BadBody):
                request_estimate(TOK, "m", body)


class L4PricesAreValidated(unittest.TestCase):
    def setUp(self):
        self.k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))

    def test_models_dev_nan_and_own_provider(self):
        seed_models_dev(self.k, {
            "aaa-reseller": {"models": {"claude-x": {"cost": {"input": 1.0, "output": 2.0, "cache_read": 0.01, "cache_write": 0.02}}}},
            "anthropic": {"models": {"claude-x": {"cost": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}},
                                     "claude-bad": {"cost": {"input": float("nan"), "output": 1.0}}}},
        })
        self.assertEqual(self.k.token_price("anthropic", "claude-x"), (3.0, 15.0))
        self.assertEqual(self.k.cache_price("anthropic", "claude-x", 3.0), (0.3, 3.75), "the credential's own provider")
        self.assertIsNone(self.k.token_price("anthropic", "claude-bad"), "a NaN price is ignored")

    def test_member_price_nan_is_refused(self):
        from mesh_kernel.routing import RouteMember

        self.k.put_credential({"id": "f", "adapter": "fal", "kind": "api_key"})
        m = RouteMember(credential="f", model="x", params={"_price_usd": float("nan")})
        with self.assertRaises(InvalidRequest):
            self.k.member_estimate("image.generate", m, {})


class L5RedactionHoldsOnlyAPrefix(unittest.TestCase):
    def test_unrelated_tail_is_not_delayed_and_nothing_leaks(self):
        import random

        from mesh_kernel.transport.sender import RedactingSink

        class Col:
            def __init__(self):
                self.out = b""

            def head(self, *a):
                pass

            def write(self, d):
                self.out += d

            def end(self):
                pass

        c = Col()
        s = RedactingSink(c, "sk-secret-123")
        s.write(b"data: {}\n\n")
        self.assertEqual(c.out, b"data: {}\n\n", "an SSE event goes out at once")
        s.write(b"x sk-se")
        self.assertEqual(c.out, b"data: {}\n\nx ", "only the secret's possible beginning is held")
        s.write(b"cret-123 y")
        s.end()
        self.assertEqual(c.out, b"data: {}\n\nx [redacted] y")
        random.seed(5)
        for _ in range(2000):
            secret = "".join(random.choice("ab") for _ in range(random.randint(2, 6)))
            text = "".join(random.choice("ab") for _ in range(random.randint(0, 40))).encode()
            c, i = Col(), 0
            s = RedactingSink(c, secret)
            while i < len(text):
                n = random.randint(1, 5)
                s.write(text[i:i + n])
                i += n
            s.end()
            self.assertNotIn(secret.encode(), c.out.replace(b"[redacted]", b"|"))


class L6IdentityFromTheWrittenFile(unittest.TestCase):
    def test_hardlink_swap_after_write_is_not_recorded(self):
        from mesh_kernel.adapters.base import OutputFile
        from mesh_kernel.jobs import JobStore
        from mesh_kernel.util import write_bytes_atomic

        project = Path(tempfile.mkdtemp())
        target = project / "out.png"
        st = write_bytes_atomic(target, b"mesh output")
        other = project.parent / ("other-" + os.urandom(4).hex())
        other.write_bytes(b"someone else's file")
        target.unlink()
        os.link(other, target)
        e = JobStore._file_entry(target, project, OutputFile(kind="image", role="primary", format="png"), st)
        self.assertEqual(e["ino"], st.st_ino)
        self.assertNotEqual(e["ino"], other.stat().st_ino)


class SignInUrlCap(unittest.TestCase):
    def test_spooled_and_printed_urls_share_one_cap(self):
        from mesh_kernel.clis import MAX_SPOOL_URLS, LoginSession

        spool = Path(tempfile.mkdtemp()) / "spool"
        spool.write_text("".join(json.dumps({"url": f"https://auth.openai.com/p{i}"}) + "\n" for i in range(3)))
        fake = SimpleNamespace(spool=spool, proc=SimpleNamespace(poll=lambda: 0), spooled=0, lines=[], opened=[],
                               urls=[f"https://auth.openai.com/printed{i}" for i in range(MAX_SPOOL_URLS - 1)],
                               _lock=threading.Lock(), on_open=lambda url, s: {"url": url, "opened": False})
        LoginSession._watch_spool(fake)
        self.assertEqual(len(fake.urls), MAX_SPOOL_URLS)


if __name__ == "__main__":
    unittest.main()

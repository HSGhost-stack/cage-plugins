"""Regression tests for the round-6 review of the capability-mesh kernel."""
import hashlib
import http.client
import http.server
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import standalone_kernel
from test_review5_fixes import OAI, TOK, _forwarder_module, _gw, _prefix
from mesh_kernel.errors import InvalidRequest, TransportError
from mesh_kernel.gateway import LocalGateway, _BadBody, read_usage, request_estimate
from mesh_kernel.transport import AuthSpec

AN = "https://api.anthropic.com"
GEM = "https://generativelanguage.googleapis.com"
BEARER = AuthSpec("header", "Authorization", "Bearer {secret}")
XKEY = AuthSpec("header", "x-api-key", "{secret}")


def _req(port, path, key, body, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"x-api-key": key, "Content-Type": "application/json"}
    h.update(headers or {})
    c.request("POST", "/" + path, body=body, headers=h)
    r = c.getresponse()
    data = r.read()
    c.close()
    return r.status, data


class Item1StoredInputAndBackground(unittest.TestCase):
    LIM = {"context": 400000.0, "output": 128000.0}

    def test_background_is_refused_and_not_forwarded(self):
        gw, cred, sender = _gw([{"method": "POST", "url": f"{OAI}/responses", "json": {"status": "queued", "usage": None}}])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, OAI, BEARER, allowed_models={"m"}, protocol="openai", pricer=TOK)
        code, data = _req(gw.port, _prefix(url) + "/responses", key, b'{"model":"m","background":true,"input":"x"}')
        self.assertEqual(code, 403)
        self.assertIn(b"background", data)
        self.assertEqual(len(sender.calls), 0)

    def test_stored_input_is_estimated_at_the_context_limit(self):
        for body in (b'{"model":"m","previous_response_id":"resp_1","input":"go on"}', b'{"model":"m","conversation":"conv_1"}',
                     b'{"contents":[],"cachedContent":"cachedContents/x"}'):
            self.assertAlmostEqual(request_estimate(TOK, "m", body, limits=self.LIM), TOK("m", 400000.0, 128000.0), msg=body)
            with self.assertRaises(_BadBody, msg=body):  # context size unknown: refused, never estimated from the body
                request_estimate(TOK, "m", body)

    def test_missing_output_limit_uses_the_models_maximum(self):
        body = b'{"model":"m","input":"x"}'
        self.assertAlmostEqual(request_estimate(TOK, "m", body, limits=self.LIM), TOK("m", len(body) / 3.0, 128000.0))
        self.assertAlmostEqual(request_estimate(TOK, "m", body), TOK("m", len(body) / 3.0, 32768.0), msg="unknown model: 32768")
        self.assertAlmostEqual(request_estimate(TOK, "m", b'{"max_output_tokens":100}', limits=self.LIM),
                               TOK("m", len(b'{"max_output_tokens":100}') / 3.0, 100.0), msg="an explicit limit still wins")

    def test_model_limits_from_models_dev(self):
        from helpers import seed_models_dev

        k, _ = standalone_kernel([], real_home=Path(tempfile.mkdtemp()))
        seed_models_dev(k, {"openai": {"models": {"gpt-x": {"cost": {"input": 1.0, "output": 10.0},
                                                            "limit": {"context": 400000, "output": 128000}}}}})
        self.assertEqual(k.model_limits("openai", "gpt-x"), {"context": 400000.0, "output": 128000.0})
        self.assertIsNone(k.model_limits("openai", "nope"))

    def test_unreadable_or_incomplete_usage_is_estimated(self):
        start = json.dumps({"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}})
        cut = f"event: message_start\ndata: {start}\n\n".encode()
        self.assertFalse(read_usage(cut)[4], "an Anthropic stream without its final usage is not a real count")
        done = cut + b'data: {"type":"message_delta","usage":{"output_tokens":50}}\n\n'
        self.assertTrue(read_usage(done)[4])
        self.assertFalse(read_usage(b'{"choices":[],"usage":{}}')[4], "an empty usage block is not a count")
        self.assertFalse(read_usage(b'{"usage":null}')[4])

    def test_legacy_completions_stream_asks_for_usage(self):
        sse = 'data: {"choices":[{"text":"x"}]}\n\ndata: [DONE]\n\n'
        gw, cred, sender = _gw([{"method": "POST", "url": f"{OAI}/completions", "text": sse}])
        self.addCleanup(gw.close)
        url, key = gw.open(cred, OAI, BEARER, allowed_models={"m"}, protocol="openai", pricer=TOK)
        self.assertEqual(_req(gw.port, _prefix(url) + "/completions", key, b'{"model":"m","stream":true,"max_tokens":100}')[0], 200)
        self.assertEqual(json.loads(sender.calls[-1].body)["stream_options"], {"include_usage": True})
        self.assertEqual(gw.close_session(key)["estimated"], 1)

    def test_best_of_and_unreadable_json(self):
        base = request_estimate(TOK, "m", b'{"max_tokens":1000}')
        self.assertGreater(request_estimate(TOK, "m", b'{"max_tokens":1000,"best_of":5}'), base * 4)
        with self.assertRaises(_BadBody):
            request_estimate(TOK, "m", b'{"max_tokens":' + b"9" * 5000 + b"}")


class _Victim:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.victim = self.tmp / "outside.txt"
        self.victim.write_text("precious\n")


class Item2OutputWrites(_Victim, unittest.TestCase):
    def _server(self, body=b"PNGBYTES!"):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(s):
                s.send_response(200)
                s.send_header("Content-Length", str(len(body)))
                s.end_headers()
                s.wfile.write(body)

            def log_message(s, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/x"

    def test_planted_part_and_target_links_are_not_followed(self):
        from mesh_kernel.transport.sender import Outgoing, urllib_send
        from mesh_kernel.util import open_dir_chain

        project = self.tmp / "project"
        out = project / ".mesh/outputs/job1"
        out.mkdir(parents=True)
        os.symlink(self.victim, out / "image.png.part")  # the old predictable temporary name
        os.symlink(self.victim, out / "image.png")  # and the output name itself
        dfd = open_dir_chain(project, ".mesh/outputs/job1")
        self.addCleanup(os.close, dfd)
        r = urllib_send(Outgoing("GET", self._server(), {}, None, 10.0, stream_to=out / "image.png", stream_dir_fd=dfd))
        self.assertEqual(self.victim.read_text(), "precious\n")
        self.assertFalse((out / "image.png").is_symlink())
        self.assertEqual((out / "image.png").read_bytes(), b"PNGBYTES!")
        self.assertEqual(r.stat.st_ino, (out / "image.png").stat().st_ino, "identity from the written descriptor")

    def test_symlinked_folder_component_is_refused(self):
        from mesh_kernel.util import open_dir_chain

        project = self.tmp / "project"
        project.mkdir()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, project / ".mesh")
        with self.assertRaises(OSError):
            open_dir_chain(project, ".mesh/outputs/job1")
        self.assertEqual(list(elsewhere.iterdir()), [], "nothing created through the link")

    def test_job_with_a_symlinked_output_folder_fails_cleanly(self):
        from helpers import add_fal, fal_rodin_routes

        project = self.tmp / "project"
        project.mkdir()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, project / ".mesh")
        k, _ = standalone_kernel(fal_rodin_routes(), project=project)
        add_fal(k)
        k.set_spend_guard(enabled=False)
        jid = k.submit_job("3d.generate", {"prompt": "a crate"})["job_id"]
        done = k.job_status(jid, wait_seconds=30)
        self.assertEqual(done["status"], "failed", done)
        self.assertIn("output folder", json.dumps(done))
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_namespace_download_never_gets_the_path(self):
        from mesh_kernel.transport.platform import PlatformTransport
        from mesh_kernel.transport.sender import Outgoing
        from mesh_kernel.util import open_dir_chain

        project = self.tmp / "project"
        (project / "out").mkdir(parents=True)
        os.symlink(self.victim, project / "out" / "a.bin")
        dfd = open_dir_chain(project, "out")
        self.addCleanup(os.close, dfd)
        out = Outgoing("GET", self._server(b"NSBYTES"), {}, None, 10.0, stream_to=project / "out" / "a.bin", stream_dir_fd=dfd)
        r = PlatformTransport.__new__(PlatformTransport)._fetch_in_namespace([], out, None)
        self.assertEqual((project / "out" / "a.bin").read_bytes(), b"NSBYTES")
        self.assertEqual(self.victim.read_text(), "precious\n")
        self.assertEqual(r.stat.st_ino, (project / "out" / "a.bin").stat().st_ino)

    def test_state_files_still_atomic_and_private(self):
        from mesh_kernel.util import write_json

        p = self.tmp / "s" / "state.json"
        write_json(p, {"a": 1}, private=True)
        self.assertEqual(json.loads(p.read_text()), {"a": 1})
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual([x.name for x in p.parent.iterdir()], ["state.json"], "no temporary file left")


class Item3ListenerUnknownIsRefused(unittest.TestCase):
    def test_all_unreadable_tree_is_unknown(self):
        if os.access("/proc/1/fd", os.R_OK):
            self.skipTest("needs pid 1 unreadable (non-root)")
        from mesh_kernel.clis import LoginSession

        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        self.addCleanup(srv.close)
        s = LoginSession.__new__(LoginSession)
        s.process_tree = lambda: [1]  # only a root-owned hop: a host listener must not pass
        self.assertIsNone(s.listening(srv.getsockname()[1]))


class _CutTransport:
    """Starts relaying a 2xx answer, then breaks."""

    def request(self, req, credential=None, cancel=None):
        req.sink.head(200, {"content-type": "text/event-stream"})
        req.sink.write(b"data: {}\n\n")
        raise TransportError("stream broke")


class Item4CutStreamWithoutPrice(unittest.TestCase):
    def test_counted_as_unpriced_and_estimated(self):
        from mesh_kernel.credentials import Credential

        gw = LocalGateway(_CutTransport())
        self.addCleanup(gw.close)
        cred = Credential(id="up", adapter="anthropic", hosts=["api.anthropic.com"])
        url, key = gw.open(cred, AN, XKEY, allowed_models={"m"}, protocol="anthropic", pricer=lambda *a, **k: None)
        try:
            _req(gw.port, _prefix(url) + "/v1/messages", key, b'{"model":"m","max_tokens":10}')
        except (http.client.HTTPException, OSError):
            pass
        time.sleep(0.2)
        u = gw.close_session(key)
        self.assertEqual((u["cost_usd"], u["unpriced"], u["estimated"]), (0.0, 1, 1))


class Item5ForwarderLinger(unittest.TestCase):
    def test_silent_client_releases_its_slot_after_the_answer(self):
        mod = _forwarder_module(60.0)
        d = tempfile.mkdtemp()
        path = os.path.join(d, "g.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        srv.listen(1)
        self.addCleanup(srv.close)

        def gw_side():
            c, _ = srv.accept()
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
            c.close()

        threading.Thread(target=gw_side, daemon=True).start()
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        pend, auth = threading.BoundedSemaphore(1), threading.BoundedSemaphore(1)
        pend.acquire()
        t = threading.Thread(target=mod.serve, args=(b, path, hashlib.sha256(b"k").hexdigest(), pend, auth), daemon=True)
        t.start()
        a.sendall(b"POST /x HTTP/1.1\r\nAuthorization: Bearer k\r\n\r\n")
        got = b""
        a.settimeout(5)
        while not got.endswith(b"ok"):
            got += a.recv(100)
        t0 = time.monotonic()
        t.join(10)  # the client keeps its socket open and says nothing
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - t0, mod.LINGER_SECONDS + 2, "not held up to IDLE_SECONDS")
        self.assertTrue(auth.acquire(blocking=False), "the slot is free again")


class Item6VendorTools(unittest.TestCase):
    def _open(self, proto, upstream, path, resp=None, **kw):
        gw, cred, sender = _gw([{"method": "POST", "url": upstream + path, "json": resp or {"usage": {"input_tokens": 10, "output_tokens": 10}}}] * 3)
        self.addCleanup(gw.close)
        auth = {"openai": BEARER, "anthropic": XKEY}.get(proto, AuthSpec("header", "x-goog-api-key", "{secret}"))
        url, key = gw.open(cred, upstream, auth, allowed_models={"m"}, protocol=proto, pricer=TOK, **kw)
        return gw, sender, url, key

    def test_remote_mcp_is_off_by_default(self):
        body = json.dumps({"model": "m", "tools": [{"type": "mcp", "server_url": "https://x.test/mcp", "server_label": "x"}]}).encode()
        gw, sender, url, key = self._open("openai", OAI, "/responses")
        code, data = _req(gw.port, _prefix(url) + "/responses", key, body)
        self.assertEqual((code, len(sender.calls)), (403, 0))
        self.assertIn(b"MCP", data)
        gw, sender, url, key = self._open("openai", OAI, "/responses", remote_mcp=True)
        self.assertEqual(_req(gw.port, _prefix(url) + "/responses", key, body)[0], 200)

    def test_anthropic_mcp_servers_and_betas(self):
        gw, sender, url, key = self._open("anthropic", AN, "/v1/messages")
        p = _prefix(url) + "/v1/messages"
        self.assertEqual(_req(gw.port, p, key, json.dumps({"model": "m", "mcp_servers": [{"url": "https://x.test"}]}).encode())[0], 403)
        self.assertEqual(_req(gw.port, p, key, b'{"model":"m"}', {"anthropic-beta": "mcp-client-2025-04-04"})[0], 403)
        self.assertEqual(_req(gw.port, p, key, b'{"model":"m"}', {"anthropic-beta": "files-api-2025-04-14"})[0], 403, "not on the list")
        self.assertEqual(len(sender.calls), 0)
        ok = "claude-code-20250219,interleaved-thinking-2025-05-14,fine-grained-tool-streaming-2025-05-14,context-management-2025-06-27"
        self.assertEqual(_req(gw.port, p, key, b'{"model":"m"}', {"anthropic-beta": ok})[0], 200)
        gw, sender, url, key = self._open("anthropic", AN, "/v1/messages", extra_betas=["files-api"])
        self.assertEqual(_req(gw.port, _prefix(url) + "/v1/messages", key, b'{"model":"m"}', {"anthropic-beta": "files-api-2025-04-14"})[0],
                         200, "the catalog can add a name")

    def test_web_search_counts_an_unpriced_part(self):
        body = json.dumps({"model": "m", "max_tokens": 10, "tools": [{"type": "web_search_20250305", "name": "web_search"}]}).encode()
        gw, _, url, key = self._open("anthropic", AN, "/v1/messages")
        self.assertEqual(_req(gw.port, _prefix(url) + "/v1/messages", key, body)[0], 200)
        u = gw.close_session(key)
        self.assertGreater(u["cost_usd"], 0.0, "the token part stays known")
        self.assertEqual(u["unpriced"], 1, "the tool fee is the unknown part")

    def test_priced_tool_uses_max_uses(self):
        body = json.dumps({"model": "m", "max_tokens": 10, "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}]}).encode()
        gw, _, url, key = self._open("anthropic", AN, "/v1/messages", tool_prices={"web_search": 0.01})
        self.assertEqual(_req(gw.port, _prefix(url) + "/v1/messages", key, body)[0], 200)
        u = gw.close_session(key)
        self.assertEqual(u["unpriced"], 0)
        self.assertAlmostEqual(u["cost_usd"], round(TOK("m", 10, 10) + 3 * 0.01, 6), places=6)

    def test_group_switch_off_refuses_vendor_tools(self):
        gw, sender, url, key = self._open("gemini", GEM, "/v1beta/models/m:generateContent", vendor_tools=False)
        code, data = _req(gw.port, _prefix(url) + "/v1beta/models/m:generateContent", key,
                          b'{"contents":[],"tools":[{"googleSearch":{}}]}', {"x-goog-api-key": key})
        self.assertEqual((code, len(sender.calls)), (403, 0))
        self.assertIn("允许厂商端联网工具", json.loads(data)["error"]["message"])
        gw, sender, url, key = self._open("openai", OAI, "/chat/completions", vendor_tools=False)
        self.assertEqual(_req(gw.port, _prefix(url) + "/chat/completions", key, b'{"model":"m","web_search_options":{}}')[0], 403)

    def test_group_defaults_and_round_trip(self):
        from mesh_kernel.routing import RoutingGroup

        g = RoutingGroup.from_dict({"id": "g", "capability": "code", "members": [{"credential": "c", "model": "m"}]})
        self.assertEqual((g.vendor_tools, g.remote_mcp), (True, False))
        g2 = RoutingGroup.from_dict({**g.to_dict(), "vendor_tools": False, "remote_mcp": True})
        self.assertEqual((g2.vendor_tools, g2.remote_mcp), (False, True))


if __name__ == "__main__":
    unittest.main()

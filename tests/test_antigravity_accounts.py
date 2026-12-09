"""Antigravity account adapter: identity and model quota from fake files and a fake language server."""

import http.server
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest


SERVER = Path(__file__).resolve().parents[1] / "plugins" / "antigravity-accounts" / "server.py"
spec = importlib.util.spec_from_file_location("antigravity_accounts", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

TOKEN = "fake-csrf"


def user_status(email="someone@example.com"):
    return {"userStatus": {
        "email": email, "name": "Some One",
        "planStatus": {"planInfo": {"planName": "Pro"}},
        "cascadeModelConfigData": {
            "defaultOverrideModelConfig": {"modelOrAlias": {"model": "MODEL_B"}},
            "clientModelConfigs": [
                {"label": "Model A", "modelOrAlias": {"model": "MODEL_A"},
                 "quotaInfo": {"remainingFraction": 0.4, "resetTime": "2099-01-01T00:00:00.123456789Z"}},
                {"label": "Model B", "modelOrAlias": {"model": "MODEL_B"}, "quotaInfo": {"resetTime": "2099-01-02T00:00:00Z"}},
                {"label": "Model C", "modelOrAlias": {"model": "MODEL_C"}, "quotaInfo": {}},
                {"label": "Model D", "modelOrAlias": {"model": "MODEL_D"}, "disabled": True, "quotaInfo": {"remainingFraction": 1}},
            ]}}}


class FakeLanguageServer(http.server.BaseHTTPRequestHandler):
    answer = {}
    calls = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeLanguageServer.calls.append((self.path, self.headers.get("x-codeium-csrf-token"), body))
        if self.headers.get("x-codeium-csrf-token") != TOKEN or self.path != "/" + server.STATUS_PATH:
            self.send_response(403)
            self.end_headers()
            return
        data = json.dumps(FakeLanguageServer.answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def stdio(requests, env=None):
    run = subprocess.run([sys.executable, "-I", "-B", str(SERVER)],
                         input="".join(json.dumps(r) + "\n" for r in requests).encode(),
                         capture_output=True, check=True, timeout=60, env=env)
    return [json.loads(line) for line in run.stdout.splitlines()]


def call(ident, name, home):
    return {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
            "params": {"name": name, "arguments": {"account": {"id": "b" * 24, "home": str(home), "default": False}}}}


class AntigravityAccountsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        server.SEEN.clear()
        FakeLanguageServer.answer = user_status()
        FakeLanguageServer.calls = []
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLanguageServer)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def write_hub(self, pid=None, port=None, token=TOKEN):
        folder = self.home / ".gemini/antigravity/daemon"
        folder.mkdir(parents=True, exist_ok=True)
        pid = pid or os.getpid()
        (folder / ("hub_%d.json" % pid)).write_text(json.dumps(
            {"pid": pid, "httpsPort": 1, "httpPort": port or self.http.server_address[1], "lsVersion": "x", "csrfToken": token}))

    def write_last_login(self, email):
        folder = self.home / ".config/Antigravity"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "app_storage.json").write_text(json.dumps({server.LAST_LOGIN_KEY: email, "theme-preset-dark": "true"}))

    def write_selected(self, model):
        folder = self.home / ".gemini/antigravity"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "antigravity_state.pbtxt").write_text(
            'post_onboarding {\n  completed_steps: 1\n}\nlast_selected_agent_model: %s\ninstallation_uuid: "u"\n' % model)

    def test_nothing_known_is_signed_out(self):
        self.assertEqual(server.identity(self.home), {"logged_in": False, "email": "", "organization": "", "plan": "", "display": ""})
        self.assertEqual(server.quota(self.home), {"status": "unavailable", "scope": "", "windows": []})

    def test_running_app_answers_identity_and_quota(self):
        self.write_hub()
        self.write_selected("MODEL_A")
        self.assertEqual(server.identity(self.home), {"logged_in": True, "email": "someone@example.com", "organization": "",
                                                      "plan": "Pro", "display": "Some One"})
        before = int(time.time())
        answer = server.quota(self.home)
        self.assertEqual((answer["status"], answer["scope"]), ("reported", "MODEL_A"))
        windows = {w["key"]: w for w in answer["windows"]}
        self.assertEqual(sorted(windows), ["MODEL_A", "MODEL_B"])
        self.assertEqual(windows["MODEL_A"]["remaining_percent"], 40.0)
        self.assertEqual(windows["MODEL_A"]["resets_at"], server.unix_time("2099-01-01T00:00:00Z"))
        self.assertEqual(windows["MODEL_B"]["remaining_percent"], 0.0)  # Fraction left out: used up.
        self.assertEqual((windows["MODEL_B"]["label"], windows["MODEL_B"]["kind"]), ("Model B", "model"))
        self.assertTrue(before <= windows["MODEL_B"]["observed_at"] <= int(time.time()))
        # The quota summary is asked for too (0.1.2); the status call carries the app's token.
        self.assertIn(("/" + server.STATUS_PATH, TOKEN, b"{}"), FakeLanguageServer.calls)

    def test_unknown_selected_model_falls_back_to_default(self):
        self.write_hub()
        self.write_selected("MODEL_GONE")
        self.assertEqual(server.quota(self.home)["scope"], "MODEL_B")

    def test_stopped_app_uses_last_login_and_remembered_plan(self):
        self.write_last_login("someone@example.com")
        self.assertEqual(server.identity(self.home), {"logged_in": True, "email": "someone@example.com", "organization": "",
                                                      "plan": "", "display": ""})
        self.write_hub()
        server.identity(self.home)
        for hub in (self.home / ".gemini/antigravity/daemon").iterdir():
            hub.unlink()  # The app stopped.
        self.assertEqual(server.identity(self.home)["plan"], "Pro")
        self.assertEqual(server.quota(self.home)["status"], "unavailable")
        self.write_last_login("other@example.com")
        self.assertEqual(server.identity(self.home)["plan"], "")

    def test_running_app_signed_out_wins_over_last_login(self):
        self.write_last_login("someone@example.com")
        FakeLanguageServer.answer = {"userStatus": {}}
        self.write_hub()
        self.assertFalse(server.identity(self.home)["logged_in"])
        self.assertEqual(server.quota(self.home)["status"], "unavailable")

    def test_dead_process_hub_is_ignored(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.write_hub(pid=child.pid)
        self.write_last_login("someone@example.com")
        self.assertEqual(server.identity(self.home)["plan"], "")
        self.assertEqual(FakeLanguageServer.calls, [])
        self.assertEqual(server.quota(self.home)["status"], "unavailable")

    def test_running_app_that_refuses_is_an_error(self):
        self.write_hub(token="wrong")
        self.assertEqual(server.quota(self.home)["status"], "error")
        self.write_last_login("someone@example.com")
        self.assertEqual(server.identity(self.home)["email"], "someone@example.com")

    def test_bad_last_login_is_not_an_identity(self):
        self.write_last_login("not an address")
        self.assertFalse(server.identity(self.home)["logged_in"])

    def test_stdio_protocol_ignores_proxy_settings(self):
        self.write_hub()
        env = dict(os.environ, http_proxy="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9", no_proxy="", NO_PROXY="")
        replies = stdio([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            call(3, "account_identity", self.home),
            call(4, "account_quota", self.home),
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "account_quota", "arguments": {}}},
        ], env=env)
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5])
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["account_identity", "account_quota"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["email"], "someone@example.com")
        self.assertEqual(replies[3]["result"]["structuredContent"]["status"], "reported")
        self.assertNotIn(TOKEN, json.dumps(replies))
        self.assertTrue(replies[4]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()

"""Antigravity account adapter: identity and model quota from fake files and a fake language server."""

import http.server
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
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
    summaries = {}

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeLanguageServer.calls.append((self.path, self.headers.get("x-codeium-csrf-token"), body))
        if self.headers.get("x-codeium-csrf-token") != TOKEN or self.headers.get("x-antigravity-csrf-token") != TOKEN:
            self.send_response(403)
            self.end_headers()
            return
        answer = FakeLanguageServer.answer if self.path == "/" + server.STATUS_PATH else self.summaries.get(self.path)
        if answer is None:
            self.send_error(404)
            return
        data = json.dumps(answer).encode()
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
        FakeLanguageServer.summaries = {}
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

    def test_quota_summary_new_and_legacy(self):
        self.write_hub()
        group = {"displayName": "Shared", "description": "Models within this group: Model B",
                 "buckets": [{"bucketId": "shared-weekly", "window": "weekly", "remainingFraction": 0.25},
                             {"bucketId": "shared-5h", "window": "5h", "remainingFraction": 0.7}]}
        summary = {"response": {"groups": [group]}, "overageInfo": {"enabled": True}}
        new, old = "/" + server.GET_SUMMARY_PATH, "/" + server.SUMMARY_PATH
        for routes, expected in [({new: {"summary": summary}}, [new]),
                                 ({old: summary}, [new, old]),
                                 ({new: {"summary": {}}, old: summary}, [new, old])]:
            with self.subTest(expected=expected):
                FakeLanguageServer.calls = []
                FakeLanguageServer.summaries = routes
                result = server.quota(self.home)
                self.assertEqual([path for path, _, _ in FakeLanguageServer.calls][1:], expected)
                self.assertEqual(result["scope"], "shared")
                self.assertEqual(result["windows"][0]["remaining_percent"], 25)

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
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["account_identity", "account_quota", "account_token_stats"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["email"], "someone@example.com")
        self.assertEqual(replies[3]["result"]["structuredContent"]["status"], "reported")
        self.assertNotIn(TOKEN, json.dumps(replies))
        self.assertTrue(replies[4]["result"]["isError"])


def varint(value):
    out = bytearray()
    while True:
        out.append(value & 0x7F | (0x80 if value > 0x7F else 0))
        value >>= 7
        if not value:
            return bytes(out)


def record(*parts):
    """A record as Antigravity writes them: (number, value) pairs, a value
    being a whole number, a text or the bytes of an inner record."""
    out = b""
    for number, value in parts:
        if isinstance(value, int):
            out += varint(number << 3) + varint(value)
        else:
            value = value.encode() if isinstance(value, str) else value
            out += varint(number << 3 | 2) + varint(len(value)) + value
    return out


def step(answer, ident, when, used=None, model=1532):
    """The metadata of a step that came from an answer of the model."""
    parts = [(1, record((1, when), (2, 39827900))), (3, 2), (6, record((1, when + 3), (2, 5)))]
    if used:
        parts.append((9, record((1, model), (2, used[0]), (3, used[1]), *([(5, used[2])] if used[2] else []), (6, 24), (7, ident))))
        parts.append((20, record((1, "c" * 36), (2, 7), *([(3, answer)] if answer else []), (4, "e" * 36))))
    return record(*parts)


def chat(name, label="Model (High)"):
    """A row of gen_metadata: the conversation sent, then the model's names."""
    return record((1, record((1, "what was said " * 400), (4, record((2, 5))), (19, name), (20, record((2, "MODEL_X"))), (21, label))),
                  (2, 1), (8, "f" * 36))


class AntigravityTokenTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        (self.home / server.CONVERSATIONS).mkdir(parents=True)
        os.environ["XDG_CACHE_HOME"] = str(self.home.parent / "cache")
        self.addCleanup(os.environ.pop, "XDG_CACHE_HOME", None)

    def conversation(self, name, steps, answers, mtime=None):
        path = self.home / server.CONVERSATIONS / (name + ".db")
        path.unlink(missing_ok=True)
        database = sqlite3.connect(path)
        database.execute("create table steps (idx integer primary key, step_type integer, metadata blob)")
        database.execute("create table gen_metadata (idx integer primary key, data blob, size integer)")
        database.executemany("insert into steps values (?, 1, ?)", list(enumerate(steps)))
        database.executemany("insert into gen_metadata values (?, ?, 0)", list(answers.items()))
        database.commit()
        database.close()
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def days(self, since=0):
        return {(d["date"], d["model"]): (d["input_tokens"], d["output_tokens"], d["cache_read_input_tokens"],
                                          d["cache_creation_input_tokens"], d["requests"])
                for d in server.token_stats(self.home, since)["days"]}

    def day(self, when):
        return server.datetime.fromtimestamp(when).strftime("%Y-%m-%d")

    def test_answers_are_counted_once_by_day_and_model(self):
        first, later = 1767261600, 1767261600 + 3 * 86400
        self.conversation("one", [
            step(0, "", first),                                          # What the user said: no answer.
            step(0, "resp-a", first + 1, (1000, 50, 0)),
            step(0, "resp-a", first + 2, (1000, 50, 0)),                 # The same answer made a second step.
            step(1, "resp-b", first + 3, (200, 20, 9000)),
            step(2, "resp-c", later, (30, 3, 0), model=7),
            step(3, "resp-d", later, (0, 0, 0)),                         # An answer that used nothing.
            b"\xff\xff not a record",
            None,
        ], {0: chat("model-one"), 2: chat("", label="Model Two (Low)")})
        self.conversation("two", [step(0, "resp-z", first + 9, (5, 5, 5), model=9)], {})
        self.assertEqual(self.days(), {
            (self.day(first), "model-one"): (1200, 70, 9000, 0, 2),
            (self.day(first), "model-9"): (5, 5, 5, 0, 1),               # No record of the answer: the model's number.
            (self.day(later), "Model Two (Low)"): (30, 3, 0, 0, 1),
        })
        # Counted conversations are kept and read again only when they change.
        original = server.count_conversation
        self.addCleanup(setattr, server, "count_conversation", original)
        server.count_conversation = lambda *a: self.fail("a counted conversation was read again")
        self.assertEqual(len(self.days()), 3)
        server.count_conversation = original
        # A database keeps its size as it grows by less than a page: the time of the change tells.
        self.conversation("two", [step(0, "resp-z", first + 9, (5, 5, 5), model=9), step(1, "resp-y", first + 20, (1, 1, 1), model=9)], {},
                          mtime=time.time() + 5)
        self.assertEqual(self.days()[(self.day(first), "model-9")], (6, 6, 6, 0, 2))

    def test_cleared_statistics_leave_earlier_answers_out(self):
        early, late = 1767261600, 1767261600 + 5 * 86400
        self.conversation("old", [step(0, "a", early, (10, 1, 0))], {0: chat("m")}, mtime=early)
        self.conversation("new", [step(0, "b", early, (20, 2, 0)), step(1, "c", late, (30, 3, 0))], {0: chat("m")}, mtime=late)
        self.assertEqual(self.days(early + 86400), {(self.day(late), "m"): (30, 3, 0, 0, 1)})
        self.assertEqual(sum(v[4] for v in self.days().values()), 3)

    def test_what_cannot_be_read_is_left_out(self):
        self.conversation("good", [step(0, "a", 1767261600, (10, 1, 0))], {0: chat("m")})
        (self.home / server.CONVERSATIONS / "broken.db").write_bytes(b"not a database at all")
        (self.home / server.CONVERSATIONS / "empty.db").write_bytes(b"")
        other = sqlite3.connect(self.home / server.CONVERSATIONS / "other.db")
        other.execute("create table something (a)")
        other.commit()
        other.close()
        self.assertEqual(list(self.days().values()), [(10, 1, 0, 0, 1)])
        self.assertEqual(server.token_stats(self.home.parent / "nobody", 0), {"days": []})

    def test_a_long_history_is_counted_over_several_calls(self):
        for name in ("one", "two"):
            self.conversation(name, [step(0, name, 1767261600, (10, 1, 0))], {0: chat("m")})
        self.addCleanup(setattr, server, "STATS_SECONDS", server.STATS_SECONDS)
        server.STATS_SECONDS = -1
        with self.assertRaises(server.Refused):
            server.token_stats(self.home, 0)
        server.STATS_SECONDS = 20
        self.assertEqual(list(self.days().values()), [(20, 2, 0, 0, 2)])

    def test_token_stats_over_stdio(self):
        self.conversation("one", [step(0, "a", 1767261600, (10, 1, 7))], {0: chat("m")})
        request = call(1, "account_token_stats", self.home)
        request["params"]["arguments"]["since"] = 0
        replies = stdio([request], env=dict(os.environ))
        self.assertEqual(replies[0]["result"]["structuredContent"]["days"],
                         [{"date": self.day(1767261600), "model": "m", "input_tokens": 10, "output_tokens": 1,
                           "cache_read_input_tokens": 7, "cache_creation_input_tokens": 0, "requests": 1}])


if __name__ == "__main__":
    unittest.main()

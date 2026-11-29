"""Codex account adapter: identity and usage limits from fake files in a temporary home."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest


SERVER = Path(__file__).resolve().parents[1] / "plugins" / "codex-accounts" / "server.py"
spec = importlib.util.spec_from_file_location("codex_accounts", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)


def fake_jwt(claims):
    part = lambda data: base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return part({"alg": "none"}) + "." + part(claims) + ".c2lnbmF0dXJl"


def stdio(requests):
    run = subprocess.run([sys.executable, "-I", "-B", str(SERVER)],
                         input="".join(json.dumps(r) + "\n" for r in requests).encode(),
                         capture_output=True, check=True, timeout=60)
    return [json.loads(line) for line in run.stdout.splitlines()]


def call(ident, name, home):
    return {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
            "params": {"name": name, "arguments": {"account": {"id": "a" * 24, "home": str(home), "default": False}}}}


class CodexAccountsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        (self.home / ".codex").mkdir()

    def write_auth(self, claims, **extra):
        tokens = {"id_token": fake_jwt(claims), "access_token": "fake-access", "refresh_token": "fake-refresh",
                  "account_id": "acct-from-tokens"}
        data = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "tokens": tokens}
        data.update(extra)
        (self.home / ".codex" / "auth.json").write_text(json.dumps(data))

    def write_log(self, day, name, lines, mtime=None):
        folder = self.home / ".codex" / "sessions" / day
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / name
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def token_count(self, stamp, primary, secondary=None):
        limits = {"primary": primary, "secondary": secondary, "plan_type": "plus"}
        return {"timestamp": stamp, "type": "event_msg",
                "payload": {"type": "token_count", "info": None, "rate_limits": limits}}

    def test_signed_out_without_auth_or_with_api_key(self):
        self.assertFalse(server.identity(self.home)["logged_in"])
        (self.home / ".codex" / "auth.json").write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "sk-fake"}))
        self.assertEqual(server.identity(self.home), {"logged_in": False, "email": "", "organization": "", "plan": "", "display": ""})

    def test_personal_plan_identity_never_returns_tokens(self):
        self.write_auth({"email": "someone@example.com", "name": "Some One",
                         server.AUTH_CLAIMS: {"chatgpt_plan_type": "plus", "chatgpt_account_id": "acct-1"}})
        answer = server.identity(self.home)
        self.assertEqual(answer, {"logged_in": True, "email": "someone@example.com", "organization": "", "plan": "Plus",
                                  "display": "Some One"})
        self.assertNotIn("fake", json.dumps(answer))

    def test_workspace_plan_tells_workspaces_apart(self):
        self.write_auth({"email": "someone@example.com", server.AUTH_CLAIMS: {"chatgpt_plan_type": "team", "chatgpt_account_id": "ws-42"}})
        answer = server.identity(self.home)
        self.assertEqual((answer["organization"], answer["plan"]), ("ws-42", "Team"))

    def test_broken_token_is_signed_out(self):
        (self.home / ".codex" / "auth.json").write_text(json.dumps({"tokens": {"id_token": "not.a-jwt"}}))
        self.assertFalse(server.identity(self.home)["logged_in"])
        (self.home / ".codex" / "auth.json").write_text("{half")
        self.assertFalse(server.identity(self.home)["logged_in"])

    def test_no_logs_is_unavailable(self):
        self.assertEqual(server.quota(self.home), {"status": "unavailable", "scope": "", "windows": []})

    def test_latest_token_count_of_newest_log(self):
        now = int(time.time())
        old = self.write_log("2026/11/27", "rollout-old.jsonl",
                             [self.token_count("2026-11-27T10:00:00Z", {"used_percent": 99.0, "window_minutes": 300, "resets_at": now + 60})],
                             mtime=now - 7200)
        self.assertTrue(old.exists())
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - 30))
        self.write_log("2026/11/29", "rollout-new.jsonl", [
            {"timestamp": stamp, "type": "session_meta", "payload": {"id": "x"}},
            self.token_count(stamp, {"used_percent": 10.0, "window_minutes": 300, "resets_at": now + 600},
                             {"used_percent": 40.5, "window_minutes": 10080, "resets_at": now + 86400}),
            self.token_count(stamp, {"used_percent": 25.0, "window_minutes": 300, "resets_at": now + 600},
                             {"used_percent": 41.0, "window_minutes": 10080, "resets_at": now + 86400}),
            {"timestamp": stamp, "type": "response_item", "payload": {"type": "message"}},
        ], mtime=now - 10)
        answer = server.quota(self.home)
        self.assertEqual(answer["status"], "reported")
        self.assertEqual(answer["scope"], "")
        self.assertEqual(answer["windows"], [
            {"key": "five_hour", "label": "5h", "kind": "window", "remaining_percent": 75.0, "resets_at": now + 600, "observed_at": now - 30},
            {"key": "seven_day", "label": "7d", "kind": "window", "remaining_percent": 59.0, "resets_at": now + 86400, "observed_at": now - 30},
        ])

    def test_log_without_limits_falls_back_to_older_log(self):
        now = int(time.time())
        self.write_log("2026/11/28", "rollout-a.jsonl",
                       [self.token_count("2026-11-28T10:00:00Z", {"used_percent": 100, "window_minutes": 300, "resets_in_seconds": 120})],
                       mtime=now - 600)
        self.write_log("2026/11/29", "rollout-b.jsonl", [{"timestamp": "2026-11-29T00:00:00Z", "type": "session_meta", "payload": {}}],
                       mtime=now - 5)
        window = server.quota(self.home)["windows"][0]
        observed = server.unix_time("2026-11-28T10:00:00Z")
        self.assertEqual((window["remaining_percent"], window["resets_at"], window["observed_at"]), (0.0, observed + 120, observed))

    def test_future_timestamp_is_clamped_and_odd_windows_named(self):
        now = int(time.time())
        self.write_log("2026/11/29", "rollout-c.jsonl",
                       [self.token_count("2099-01-01T00:00:00Z", {"used_percent": 150, "window_minutes": 90},
                                         {"used_percent": "bad"})])
        answer = server.quota(self.home)
        self.assertEqual(len(answer["windows"]), 1)
        window = answer["windows"][0]
        self.assertEqual((window["key"], window["label"], window["remaining_percent"], window["resets_at"]), ("window_90m", "90m", 0.0, 0))
        self.assertLessEqual(window["observed_at"], int(time.time()))
        self.assertGreaterEqual(window["observed_at"], now)

    def test_stdio_protocol(self):
        self.write_auth({"email": "someone@example.com", server.AUTH_CLAIMS: {"chatgpt_plan_type": "pro"}})
        replies = stdio([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            call(3, "account_identity", self.home),
            call(4, "account_quota", self.home),
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "account_identity", "arguments": {"account": {"home": "relative"}}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "account_events", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 7, "method": "nope"},
        ])
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], ["account_identity", "account_quota"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["email"], "someone@example.com")
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["plan"], "Pro")
        self.assertEqual(replies[3]["result"]["structuredContent"]["status"], "unavailable")
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()

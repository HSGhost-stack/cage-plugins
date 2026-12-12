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
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]],
                         ["account_identity", "account_quota", "account_token_stats", "account_handoff_prepare", "account_handoff_apply"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["email"], "someone@example.com")
        self.assertEqual(json.loads(replies[2]["result"]["content"][0]["text"])["plan"], "Pro")
        self.assertEqual(replies[3]["result"]["structuredContent"]["status"], "unavailable")
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32601)


ONE = "01a2651c-edc0-7520-bdc9-20f3e01e3c1d"
TWO = "01a26521-2a3e-7e61-bb6c-f3f255b72981"


def usage(given, cached, output, write=0):
    return {"input_tokens": given, "cached_input_tokens": cached, "cache_write_input_tokens": write,
            "output_tokens": output, "reasoning_output_tokens": 0, "total_tokens": given + output}


class Conversation:
    """The lines of a log as Codex 0.173 writes them."""

    def __init__(self, ident, cwd="/project", source="cli", **meta):
        self.ident, self.lines, self.total = ident, [], usage(0, 0, 0)
        self.add("2026-01-01T10:00:00.000Z", "session_meta",
                 dict({"id": ident, "session_id": ident, "cwd": cwd, "source": source, "thread_source": "user",
                       "base_instructions": {"text": "x" * 3000}}, **meta))

    def add(self, stamp, kind, payload):
        self.lines.append({"timestamp": stamp, "ordinal": len(self.lines), "type": kind, "payload": payload})

    def model(self, stamp, name):
        self.add(stamp, "turn_context", {"model": name, "cwd": "/project"})

    def answer(self, stamp, answer, used):
        for key in used:
            self.total[key] += used[key]
        self.add(stamp, "token_usage_record", {"thread_id": self.ident, "response_id": answer, "usage": used,
                                               "thread_token_usage": dict(self.total)})
        self.add(stamp, "event_msg", {"type": "token_count", "rate_limits": None,
                                      "info": {"total_token_usage": dict(self.total), "last_token_usage": used}})

    def name(self):
        return "rollout-2026-01-01T10-00-00-%s.jsonl" % self.ident


class CodexLogTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.home, self.other = self.root / "one", self.root / "two"
        for home in (self.home, self.other):
            (home / ".codex").mkdir(parents=True)
        os.environ["XDG_CACHE_HOME"] = str(self.root / "cache")
        self.addCleanup(os.environ.pop, "XDG_CACHE_HOME", None)

    def write(self, home, conversation, day="2026/01/01", folder="sessions", mtime=None):
        place = home / ".codex" / folder / day
        place.mkdir(parents=True, exist_ok=True)
        path = place / conversation.name()
        path.write_text("".join(json.dumps(line) + "\n" for line in conversation.lines))
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def days(self, home, since=0):
        return {(d["date"], d["model"]): (d["input_tokens"], d["output_tokens"], d["cache_read_input_tokens"],
                                          d["cache_creation_input_tokens"], d["requests"])
                for d in server.token_stats(home, since)["days"]}

    def local(self, stamp):
        return server.local_day(server.unix_time(stamp))

    def test_answers_are_counted_once_by_day_and_model(self):
        talk = Conversation(ONE)
        talk.model("2026-01-01T10:00:01Z", "model-a")
        talk.answer("2026-01-01T10:00:02Z", "resp_1", usage(1000, 300, 50))
        # The limits changed and nothing else: the same totals again.
        talk.add("2026-01-01T10:00:03Z", "event_msg", {"type": "token_count", "rate_limits": {"primary": None},
                                                       "info": {"total_token_usage": dict(talk.total), "last_token_usage": usage(1000, 300, 50)}})
        talk.answer("2026-01-01T10:00:04Z", "resp_2", usage(2000, 600, 100, write=400))
        # A record written twice counts once.
        talk.add("2026-01-01T10:00:05Z", "token_usage_record", {"response_id": "resp_2", "usage": usage(2000, 600, 100, write=400)})
        talk.model("2026-01-03T10:00:00Z", "model-b")
        talk.answer("2026-01-03T10:00:01Z", "resp_3", usage(10, 0, 5))
        # What a user typed is not a record, whatever it says.
        talk.add("2026-01-03T10:00:02Z", "response_item", {"type": "message", "content": [{"text": '"token_usage_record" "turn_context"'}]})
        self.write(self.home, talk)
        archived = Conversation(TWO)
        archived.model("2026-01-01T11:00:00Z", "model-a")
        archived.answer("2026-01-01T11:00:01Z", "resp_9", usage(100, 100, 1))
        self.write(self.home, archived, folder="archived_sessions", day="")
        first, third = self.local("2026-01-01T10:00:02Z"), self.local("2026-01-03T10:00:01Z")
        self.assertEqual(self.days(self.home), {
            # 700 + 1000 fresh input (the 400 written to the cache were inside the input), and the archived log.
            (first, "model-a"): (700 + 1000, 50 + 100 + 1, 300 + 600 + 100, 400, 3),
            (third, "model-b"): (10, 5, 0, 0, 1),
        })
        # Counted logs are kept and read again only when they change.
        cache = json.loads(server.cache_file().read_text())
        self.assertEqual(len(cache["homes"][str(self.home)]), 2)
        original = server.count_log
        self.addCleanup(setattr, server, "count_log", original)
        server.count_log = lambda *a: self.fail("a counted log was read again")
        self.assertEqual(len(self.days(self.home)), 2)
        server.count_log = original
        talk.answer("2026-01-03T12:00:00Z", "resp_4", usage(1, 0, 1))
        self.write(self.home, talk)
        self.assertEqual(self.days(self.home)[(third, "model-b")], (11, 6, 0, 0, 2))

    def test_older_logs_count_the_events_whose_total_grew(self):
        talk = Conversation(ONE)
        talk.model("2026-01-01T10:00:01Z", "model-a")
        total = usage(0, 0, 0)
        for stamp, used in (("2026-01-01T10:00:02Z", usage(1000, 300, 50)), ("2026-01-01T10:00:09Z", usage(500, 0, 20))):
            for key in used:
                total[key] += used[key]
            info = {"total_token_usage": dict(total), "last_token_usage": used}
            talk.add(stamp, "event_msg", {"type": "token_count", "info": info, "rate_limits": None})
            talk.add(stamp, "event_msg", {"type": "token_count", "info": info, "rate_limits": {"primary": None}})
        talk.add("2026-01-01T10:00:10Z", "event_msg", {"type": "token_count", "info": None, "rate_limits": None})
        self.write(self.home, talk)
        self.assertEqual(self.days(self.home), {(self.local("2026-01-01T10:00:02Z"), "model-a"): (1200, 70, 300, 0, 2)})

    def test_cleared_statistics_leave_earlier_answers_out(self):
        old, new = Conversation(ONE), Conversation(TWO)
        old.answer("2026-01-01T10:00:02Z", "resp_1", usage(10, 0, 1))
        new.answer("2026-01-05T10:00:00Z", "resp_2", usage(20, 0, 2))
        new.answer("2026-01-06T10:00:00Z", "resp_3", usage(30, 0, 3))
        cleared = server.unix_time("2026-01-05T12:00:00Z")
        self.write(self.home, old, mtime=server.unix_time("2026-01-01T10:00:02Z"))
        self.write(self.home, new, mtime=server.unix_time("2026-01-06T10:00:00Z"))
        self.assertEqual(self.days(self.home, cleared), {(self.local("2026-01-06T10:00:00Z"), "unknown"): (30, 3, 0, 0, 1)})
        self.assertEqual(len(self.days(self.home)), 3)
        self.assertEqual(self.days(self.home, True), self.days(self.home))  # Not a moment.

    def test_a_long_history_is_counted_over_several_calls(self):
        for index, ident in enumerate((ONE, TWO)):
            talk = Conversation(ident)
            talk.answer("2026-01-01T10:00:02Z", "resp_%d" % index, usage(10, 0, 1))
            self.write(self.home, talk)
        self.addCleanup(setattr, server, "STATS_SECONDS", server.STATS_SECONDS)
        server.STATS_SECONDS = -1
        with self.assertRaises(server.Refused):
            server.token_stats(self.home, 0)
        server.STATS_SECONDS = 20
        self.assertEqual(list(self.days(self.home).values()), [(20, 2, 0, 0, 2)])

    def test_the_conversation_to_move_is_the_folders_latest(self):
        def log(ident, when, **meta):
            talk = Conversation(ident, **meta)
            return self.write(self.home, talk, mtime=when)
        ids = ["0000000%d-0000-7000-8000-000000000000" % n for n in range(6)]
        log(ids[0], 100, cwd="/project")
        log(ids[1], 200, cwd="/project/sub")
        log(ids[2], 300, cwd="/elsewhere")
        log(ids[3], 400, cwd="/project", source="exec")
        log(ids[4], 500, cwd="/project", thread_source="subagent")
        log(ids[5], 600, cwd="/project", source={"subagent": {"thread_spawn": {}}})
        prepare = lambda folder: server.handoff_prepare(self.home, folder)["conversation"]
        self.assertEqual(prepare("/project"), ids[0])        # Not the run without a user, nor Codex's own sub-tasks.
        self.assertEqual(prepare("/project/"), ids[0])
        self.assertEqual(prepare("/project/sub"), ids[1])
        self.assertEqual(prepare("/elsewhere"), ids[2])
        self.assertEqual(prepare(""), ids[2])                # No folder: the latest the user had.
        self.assertEqual(prepare("/nowhere"), "")
        self.assertEqual(server.handoff_prepare(self.other, "/project"), {"conversation": "", "title": ""})
        folder = self.home / ".codex/sessions/2026/01/01"
        (folder / ("rollout-2026-01-01T10-00-00-%s.jsonl" % ids[0])).unlink()
        self.assertEqual(prepare("/project"), ids[1])        # Under the folder, before a run without a user.
        (folder / ("rollout-2026-01-01T10-00-00-%s.jsonl" % ids[1])).unlink()
        self.assertEqual(prepare("/project"), ids[3])

    def test_prepare_selected_desktop_conversation_does_not_pick_the_last_one(self):
        self.write(self.home, Conversation(ONE, source="vscode", originator="Codex Desktop"), mtime=100)
        self.write(self.home, Conversation(TWO), mtime=200)
        self.assertEqual(server.handoff_prepare(self.home, "/project")["conversation"], TWO)
        self.assertEqual(server.handoff_prepare(self.home, "/elsewhere", ONE)["conversation"], "")
        self.assertEqual(server.handoff_prepare(self.other, "/project", ONE)["conversation"], "")
        with self.assertRaises(server.Refused):
            server.handoff_prepare(self.home, "/project", "")
        request = call(2, "account_handoff_prepare", self.home)
        request["params"]["arguments"].update(workspace="/project", conversation=ONE)
        tools, prepared = stdio([{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, request])
        prepare = next(tool for tool in tools["result"]["tools"] if tool["name"] == "account_handoff_prepare")
        self.assertEqual(prepare["inputSchema"]["properties"]["conversation"]["type"], "string")
        self.assertEqual(prepared["result"]["structuredContent"]["conversation"], ONE)
        self.assertEqual(server.handoff_apply(self.other, self.home, ONE), {"resume": ["resume", ONE]})
        self.assertIsNotNone(server.find_log(self.other, ONE))
        self.assertIsNone(server.find_log(self.other, TWO))

    def test_selecting_an_archived_or_subagent_conversation_never_falls_back(self):
        self.write(self.home, Conversation(ONE), folder="archived_sessions")
        self.write(self.home, Conversation(TWO, thread_source="subagent"))
        for ident in (ONE, TWO):
            self.assertEqual(server.handoff_prepare(self.home, "/project", ident)["conversation"], "")

    def test_a_conversation_moves_with_what_it_was_forked_from(self):
        parent, talk = Conversation(ONE), Conversation(TWO, forked_from_id=ONE)
        for conversation, answer in ((parent, "resp_1"), (talk, "resp_2")):
            conversation.model("2026-01-01T10:00:01Z", "model-a")
            conversation.answer("2026-01-01T10:00:02Z", answer, usage(1000, 0, 50))
        self.write(self.home, parent)
        source = self.write(self.home, talk)
        before = self.days(self.home)
        self.assertEqual(server.handoff_apply(self.other, self.home, TWO), {"resume": ["resume", TWO]})
        copy = self.other / ".codex/sessions/2026/01/01" / talk.name()
        self.assertEqual(copy.read_bytes(), source.read_bytes())
        self.assertEqual(oct(copy.stat().st_mode & 0o777), "0o600")
        self.assertTrue((self.other / ".codex/sessions/2026/01/01" / parent.name()).is_file())
        # What another account spent is not this account's.
        self.assertEqual(self.days(self.other), {})
        self.assertEqual(self.days(self.home), before)
        # The account continues it; only that is counted for it.
        talk.answer("2026-01-02T10:00:00Z", "resp_3", usage(7, 0, 3))
        with open(copy, "a") as stream:
            stream.write("".join(json.dumps(line) + "\n" for line in talk.lines[-2:]))
        self.assertEqual(self.days(self.other), {(self.local("2026-01-02T10:00:00Z"), "model-a"): (7, 3, 0, 0, 1)})
        # Moving it again changes nothing: the account already has all of it.
        server.handoff_apply(self.other, self.home, TWO)
        self.assertEqual(len(copy.read_bytes().splitlines()), len(talk.lines))
        # Back to the first account: it gets what the other added, as the other's.
        server.handoff_apply(self.home, self.other, TWO)
        self.assertEqual(source.read_bytes(), copy.read_bytes())
        self.assertEqual(self.days(self.home), before)
        # A line Codex is still writing is left behind.
        with open(source, "a") as stream:
            stream.write('{"timestamp": "2026-01-02T11:00:00Z", "type": "token_usage_rec')
        whole = copy.read_bytes()
        server.handoff_apply(self.other, self.home, TWO)
        self.assertEqual(copy.read_bytes(), whole)

    def test_a_packed_log_moves_whole_and_stays_the_other_accounts(self):
        if not server.shutil.which("zstd"):
            self.skipTest("zstd is not installed")
        talk = Conversation(ONE)
        talk.model("2026-01-01T10:00:01Z", "model-a")
        talk.answer("2026-01-01T10:00:02Z", "resp_1", usage(1000, 300, 50))
        plain = self.write(self.home, talk, folder="archived_sessions", day="")
        subprocess.run(["zstd", "-q", "--rm", str(plain)], check=True)
        self.assertEqual(list(self.days(self.home).values()), [(700, 50, 300, 0, 1)])
        self.assertEqual(server.handoff_apply(self.other, self.home, ONE), {"resume": ["resume", ONE]})
        self.assertTrue((self.other / ".codex/archived_sessions" / (talk.name() + ".zst")).is_file())
        self.assertEqual(server.imported_ranges(self.other), {ONE: [[0, server.WHOLE_LOG]]})
        self.assertEqual(self.days(self.other), {})

    def test_a_conversation_both_accounts_continued_is_left_alone(self):
        talk = Conversation(ONE)
        talk.answer("2026-01-01T10:00:02Z", "resp_1", usage(10, 0, 1))
        source = self.write(self.home, talk)
        server.handoff_apply(self.other, self.home, ONE)
        copy = self.other / ".codex/sessions/2026/01/01" / talk.name()
        for path, answer in ((source, "resp_a"), (copy, "resp_b")):
            with open(path, "a") as stream:
                stream.write(json.dumps({"type": "token_usage_record", "payload": {"response_id": answer}}) + "\n")
        kept = copy.read_bytes()
        with self.assertRaises(server.Refused):
            server.handoff_apply(self.other, self.home, ONE)
        self.assertEqual(copy.read_bytes(), kept)

    def test_a_move_is_refused_rather_than_written_elsewhere(self):
        talk = Conversation(ONE)
        self.write(self.home, talk)
        for conversation in ("", "../../etc/passwd", ONE.upper(), TWO, None, 7):
            with self.assertRaises(server.Refused):
                server.handoff_apply(self.other, self.home, conversation)
        with self.assertRaises(server.Refused):
            server.handoff_apply(self.home, self.home, ONE)
        with self.assertRaises(server.Refused):
            server.handoff_apply(self.other, None, ONE)
        with self.assertRaises(server.Refused):
            server.handoff_apply(self.other, self.root / "missing", ONE)
        # A conversation folder that leads out of the account's home is not followed.
        outside = self.root / "outside"
        outside.mkdir()
        (self.other / ".codex" / "sessions").symlink_to(outside)
        with self.assertRaises(server.Refused):
            server.handoff_apply(self.other, self.home, ONE)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.other / server.HANDOFF_NOTE).exists())

    def test_log_tools_over_stdio(self):
        talk = Conversation(ONE)
        talk.model("2026-01-01T10:00:01Z", "model-a")
        talk.answer("2026-01-01T10:00:02Z", "resp_1", usage(1000, 300, 50))
        self.write(self.home, talk)
        account = lambda home: {"id": "a" * 24, "home": str(home), "default": False}
        request = lambda ident, name, **arguments: {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                                                    "params": {"name": name, "arguments": arguments}}
        replies = stdio([
            request(1, "account_token_stats", account=account(self.home), since=0),
            request(2, "account_handoff_prepare", account=account(self.home), workspace="/project"),
            request(3, "account_handoff_apply", account=account(self.other), source=account(self.home), conversation=ONE, workspace="/project"),
            request(4, "account_handoff_apply", account=account(self.other), source=account(self.home), conversation="nope"),
            request(5, "account_handoff_apply", account=account(self.other), conversation=ONE),
            request(6, "account_token_stats", account=account(self.other)),
        ])
        self.assertEqual(replies[0]["result"]["structuredContent"]["days"][0]["input_tokens"], 700)
        self.assertEqual(replies[1]["result"]["structuredContent"], {"conversation": ONE, "title": ""})
        self.assertEqual(replies[2]["result"]["structuredContent"], {"resume": ["resume", ONE]})
        self.assertTrue(replies[3]["result"]["isError"])
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertEqual(replies[5]["result"]["structuredContent"], {"days": []})


if __name__ == "__main__":
    unittest.main()

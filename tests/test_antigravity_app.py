"""Antigravity conversations: list, read and send, over fake homes whose
databases hold steps encoded the way Antigravity 2.35 writes them."""

import http.server
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone


SERVER = Path(__file__).resolve().parents[1] / "plugins" / "antigravity-app" / "server.py"
spec = importlib.util.spec_from_file_location("antigravity_app", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

PROJECT = "/e/Project/demo"
CONVERSATION = "11111111-2222-4333-8444-555555555555"


# ---------------------------------------------------------------- encoding


def varint(value):
    if value < 0:
        value += 1 << 64  # As protocol buffers write a negative int32.
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def record(*fields):
    """A protocol buffer record of (number, value): an int, text, bytes, or
    a list of fields for an inner record."""
    out = bytearray()
    for number, value in fields:
        if isinstance(value, bool) or isinstance(value, int):
            out += varint(number << 3) + varint(int(value))
            continue
        if isinstance(value, list):
            value = record(*value)
        elif isinstance(value, str):
            value = value.encode("utf-8")
        out += varint(number << 3 | 2) + varint(len(value)) + value
    return bytes(out)


def call(call_id, name, arguments):
    return [(1, call_id), (2, name), (3, json.dumps(arguments))]


def step(kind, status=3, metadata=(), **body):
    fields = [(1, kind), (4, status), (5, [(1, [(1, 1796120277)])] + list(metadata))]
    for number, value in body.items():
        fields.append((int(number[1:]), value))
    return kind, status, record(*fields)


def user(words, status=3):
    return step(14, status, f19=[(2, words), (3, [(1, words)])])


def answer(words="", tools=(), thinking="private thoughts", modified=None):
    body = [(3, thinking)]
    if words:
        body.append((1, words))
    if modified:
        body.append((8, modified))
    for item in tools:
        body.append((7, item))
    return step(15, f20=body)


def generic(call_id, name, arguments, status=3):
    return step(132, status, metadata=[(4, call(call_id, name, arguments))], f140=[(1, [(1, "k"), (2, "v")])])


def error(message):
    return step(17, f24=[(3, [(1, message), (2, "short")])])


def system(sender, content, hidden=False, event="", render=None):
    message = [(1, "m-1"), (2, CONVERSATION), (3, sender), (4, content)]
    if hidden:
        message.append((11, 1))
    body = [(1, "[Message] " + content), (4, message)]
    if event:
        body.append((3, event))
    if render is not None:
        body.append((2, render))
    return step(101, f114=body)


def finished_task(task, command=None, code=None, output="SECRET OUTPUT"):
    """A background command's notice, as Antigravity gives it to the
    conversation when the command ends."""
    content = 'Task id "%s/%s" finished with result:\nCommand output: %s' % (CONVERSATION, task, output)
    render = None
    if command is not None:
        terminal = [(1, command), (2, "/e")]
        if code is not None:
            terminal.append((3, code))
        terminal.append((4, output))
        render = [(1, "Run it finished"), (10, [(3, terminal)])]
    return system(CONVERSATION + "/" + task, content, event="task_notification", render=render)


# ---------------------------------------------------------------- fake homes


def make_summaries(home, rows):
    path = home / server.SUMMARIES
    path.parent.mkdir(parents=True, exist_ok=True)
    database = sqlite3.connect(path)
    database.execute("""CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT "",
        `preview` text NOT NULL DEFAULT "",`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,
        `workspace_uris` text NOT NULL,`status` text NOT NULL DEFAULT "",`parent_conversation_id` text NOT NULL DEFAULT "",
        `nesting_depth` integer NOT NULL DEFAULT 0,`last_user_input_time` datetime NOT NULL,`project_id` text NOT NULL DEFAULT "",
        PRIMARY KEY (`conversation_id`))""")
    for row in rows:
        values = {"title": "", "preview": "", "status": "CASCADE_RUN_STATUS_IDLE", "parent": "", "depth": 0, "project": "",
                  "time": "2026-12-11 09:54:17.5451119+00:00", "uris": json.dumps(["file://" + PROJECT])}
        values.update(row)
        database.execute("insert into conversation_summaries values (?,?,?,?,?,?,?,?,?,?,?)",
                         (values["id"], values["title"], values["preview"], 1, values["time"], values["uris"],
                          values["status"], values["parent"], values["depth"], values["time"], values["project"]))
    database.commit()
    database.close()


def make_conversation(home, conversation, steps, step_format=0):
    path = home / server.CONVERSATIONS / (conversation + ".db")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    database = sqlite3.connect(path)
    database.execute("""CREATE TABLE `steps` (`idx` integer,`step_type` integer NOT NULL DEFAULT 0,`status` integer NOT NULL DEFAULT 0,
        `has_subtrajectory` numeric NOT NULL DEFAULT false,`metadata` blob,`error_details` blob,`permissions` blob,
        `task_details` blob,`render_info` blob,`step_payload` blob,`step_format` integer NOT NULL DEFAULT 0,PRIMARY KEY (`idx`))""")
    for index, (kind, status, payload) in enumerate(steps):
        database.execute("insert into steps (idx, step_type, status, step_payload, step_format) values (?,?,?,?,?)",
                         (index, kind, status, payload, step_format))
    database.commit()
    database.close()
    # Tokens follow the file's time; make every write a new one.
    os.utime(path, ns=(os.stat(path).st_atime_ns, os.stat(path).st_mtime_ns + 1000 * len(steps) + 7))


TOKEN = "csrf-secret-token"


def write_hub(home, version="2.35.2", pid=None, name="hub_1.json", http=41001, https=41002, token=TOKEN):
    folder = home / server.DATA / "daemon"
    folder.mkdir(parents=True, exist_ok=True)
    data = {"pid": pid if pid is not None else os.getpid(), "httpPort": http, "httpsPort": https, "csrfToken": token,
            "lsVersion": version}
    (folder / name).write_text(json.dumps(data))


AGENTAPI = """#!/bin/sh
printf '%s\\n' "$HOME" "$PWD" "$@" > "$HOME/agentapi-call.txt"
printf '%s\\n' "$ANTIGRAVITY_LS_ADDRESS" "$ANTIGRAVITY_CSRF_TOKEN" >> "$HOME/agentapi-env.txt"
if [ -z "$ANTIGRAVITY_LS_ADDRESS" ]; then
  printf '{\\n  "error": "ANTIGRAVITY_LS_ADDRESS is not set"\\n}\\n'; exit 1
fi
if [ -n "$FAKE_HTTPS_ONLY" ] && [ "$ANTIGRAVITY_LS_ADDRESS" != "127.0.0.1:41002" ]; then
  printf '{\\n  "error": "rpc failed: Post \\"http://%s\\": dial tcp: connect: connection refused (token %s)"\\n}\\n' "$ANTIGRAVITY_LS_ADDRESS" "$ANTIGRAVITY_CSRF_TOKEN"; exit 1
fi
if [ -n "$FAKE_JSON_FAIL" ]; then
  printf '{\\n  "error": "conversation not found (token %s)"\\n}\\n' "$ANTIGRAVITY_CSRF_TOKEN"; exit 1
fi
if [ "$1" = "new-conversation" ]; then
  if [ -n "$FAKE_SILENT" ]; then
    : > "$HOME/.gemini/antigravity/conversations/99999999-8888-4777-8666-555555555555.db"
  else
    echo "Started conversation 99999999-8888-4777-8666-555555555555"
  fi
fi
if [ -n "$FAKE_FAIL" ]; then echo "hub refused" >&2; exit 3; fi
"""


def write_agentapi(home):
    path = home / server.AGENTAPI
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(AGENTAPI)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


class Base(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.home = Path(self.folder.name) / "home"
        self.home.mkdir()
        # The program's own home, which it also looks in for agentapi.
        self.saved_home = os.environ.get("HOME")
        os.environ["HOME"] = str(Path(self.folder.name) / "self")
        # The program's own cache, never the real one.
        self.saved_cache = os.environ.get("XDG_CACHE_HOME")
        os.environ["XDG_CACHE_HOME"] = str(Path(self.folder.name) / "cache")
        server.SUMMARY_CACHE.clear()
        server.PARSED.clear()

    def tearDown(self):
        if self.saved_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self.saved_home
        if self.saved_cache is None:
            os.environ.pop("XDG_CACHE_HOME", None)
        else:
            os.environ["XDG_CACHE_HOME"] = self.saved_cache
        os.environ.pop("FAKE_SILENT", None)
        for name in ("FAKE_FAIL", "FAKE_HTTPS_ONLY", "FAKE_JSON_FAIL"):
            os.environ.pop(name, None)
        self.folder.cleanup()

    def read(self, conversation=CONVERSATION, known=None):
        return server.read_conversation(self.home, conversation, known)


# ---------------------------------------------------------------- list


class ListTest(Base):
    def test_lists_project_conversations_newest_first(self):
        make_summaries(self.home, [
            {"id": "a-old", "title": "Old one", "time": "2026-12-01 08:00:00+00:00", "uris": json.dumps(["file://" + PROJECT + "/sub"])},
            {"id": "b-new", "title": "", "preview": "  from   preview ", "time": "2026-12-11 09:54:17.5451119+00:00"},
            {"id": "c-other", "title": "Elsewhere", "uris": json.dumps(["file:///e/Project/demo2"])},
            {"id": "d-none", "title": "No project", "uris": ""},
            {"id": "e-child", "title": "Subagent", "parent": "b-new", "depth": 1},
            {"id": "f-escaped", "title": "Spaces", "uris": json.dumps(["file:///e/Project/demo/with%20space"])},
        ])
        found = server.list_conversations(self.home, [PROJECT])["conversations"]
        self.assertEqual([c["id"] for c in found], ["b-new", "f-escaped", "a-old"])
        self.assertEqual(found[0]["title"], "from preview")
        self.assertEqual(found[0]["source"], "desktop")
        self.assertEqual(found[1]["workspace"], PROJECT + "/with space")
        stamp = datetime(2026, 12, 11, 9, 54, 17, tzinfo=timezone.utc).timestamp() + 0.5451119
        self.assertAlmostEqual(found[0]["updated_at"], stamp, places=4)
        self.assertEqual(found[2]["workspace"], PROJECT + "/sub")
        self.assertFalse(any(c["running"] or c["archived"] for c in found))
        self.assertEqual(server.list_conversations(self.home, ["/e/Project/dem"])["conversations"], [])

    def test_running_only_while_the_app_runs(self):
        make_summaries(self.home, [{"id": "r", "status": "CASCADE_RUN_STATUS_RUNNING"}])
        self.assertFalse(server.list_conversations(self.home, [PROJECT])["conversations"][0]["running"])
        write_hub(self.home, pid=2 ** 22 + 12345)  # A process that is gone.
        self.assertFalse(server.list_conversations(self.home, [PROJECT])["conversations"][0]["running"])
        write_hub(self.home)
        self.assertTrue(server.list_conversations(self.home, [PROJECT])["conversations"][0]["running"])

    def test_no_list_no_conversations(self):
        self.assertEqual(server.list_conversations(self.home, [PROJECT]), {"conversations": []})

    def test_list_follows_changes(self):
        make_summaries(self.home, [{"id": "one"}])
        self.assertEqual(len(server.list_conversations(self.home, [PROJECT])["conversations"]), 1)
        (self.home / server.SUMMARIES).unlink()
        make_summaries(self.home, [{"id": "one"}, {"id": "two"}])
        path = self.home / server.SUMMARIES
        os.utime(path, ns=(0, os.stat(path).st_mtime_ns + 10 ** 9))
        self.assertEqual(len(server.list_conversations(self.home, [PROJECT])["conversations"]), 2)


# ---------------------------------------------------------------- read


class ReadTest(Base):
    def setUp(self):
        super().setUp()
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo"}])
        write_hub(self.home, pid=2 ** 22 + 12345)  # 2.35.2, not running.

    def test_turns(self):
        make_conversation(self.home, CONVERSATION, [
            user("first question"),
            answer(tools=[call("c1", "run_command", {"CommandLine": "ls -la", "toolSummary": "list"}),
                          call("c2", "write_file", {"Path": "/e/a.txt", "Content": "SECRET CONTENT"})]),
            generic("c1", "run_command", {"CommandLine": "ls -la"}),
            generic("c2", "write_file", {"Path": "/e/a.txt", "Content": "SECRET CONTENT"}, status=7),
            generic("c3", "call_mcp_tool", {"ServerName": "unity", "ToolName": "compile", "Arguments": "{}"}),
            answer("raw answer", modified="the answer"),
            system("system", "[Notice] hidden", hidden=True),
            system("cli", "sent from the phone"),
            answer("second answer"),
            system(CONVERSATION + "/task-4", "check build", event="task_notification"),
            error("quota exhausted"),
        ])
        view = self.read()
        self.assertEqual(view["title"], "Demo")
        self.assertEqual(view["workspace"], PROJECT)
        self.assertFalse(view["running"])
        turns = view["turns"]
        self.assertEqual([t["prompt"] for t in turns], ["first question", "sent from the phone"])
        self.assertEqual(turns[0]["text"], "the answer")
        self.assertEqual([(t["id"], t["name"], t["detail"], t["status"]) for t in turns[0]["tools"]], [
            ("c1", "run_command", "ls -la", "completed"),
            ("c2", "write_file", "/e/a.txt", "failed"),
            ("c3", "call_mcp_tool", "unity / compile", "completed"),
        ])
        self.assertEqual(turns[1]["text"], "second answer")
        self.assertEqual([(t["name"], t["detail"], t["status"]) for t in turns[1]["tools"]],
                         [(server.TASK_NAME, "task-4 触发", "completed")])
        self.assertEqual(turns[1]["status"], "failed")
        self.assertEqual(turns[1]["error"], "quota exhausted")
        whole = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("SECRET CONTENT", whole)
        self.assertNotIn("private thoughts", whole)
        self.assertNotIn("[Notice]", whole)

    def test_items_and_images(self):
        make_conversation(self.home, CONVERSATION, [
            step(14, f19=[(3, [(1, "from ")]), (3, [(1, "items")])]),
            step(14, f19=[(9, [(1, "image/png"), (6, b"\x89PNG")])]),
        ])
        self.assertEqual([t["prompt"] for t in self.read()["turns"]], ["from items", "（图片）"])

    def test_retried_error_is_not_shown(self):
        # Antigravity retries a failed request; the answer after it means it
        # recovered, as its window shows. An error the turn ends on stays.
        make_conversation(self.home, CONVERSATION, [
            user("question"),
            error('API error (attempt 2): request failed: Post "https://example.googleapis.com": EOF'),
            answer("the answer"),
            user("again"),
            answer(tools=[call("c1", "run_command", {"CommandLine": "ls"})]),
            error("quota exhausted"),
        ])
        first, second = self.read()["turns"]
        self.assertEqual((first["error"], first["status"], first["text"]), ("", "completed", "the answer"))
        self.assertEqual((second["error"], second["status"]), ("quota exhausted", "failed"))

    def test_answer_before_any_message(self):
        make_conversation(self.home, CONVERSATION, [answer("hello")])
        turns = self.read()["turns"]
        self.assertEqual((turns[0]["prompt"], turns[0]["text"]), ("", "hello"))

    def test_stopped_turn(self):
        make_conversation(self.home, CONVERSATION, [user("go"), generic("c1", "read_file", {"Path": "/x"}, status=6)])
        turn = self.read()["turns"][0]
        self.assertEqual(turn["status"], "stopped")
        self.assertEqual(turn["tools"][0]["status"], "stopped")

    def test_running_and_waiting(self):
        (self.home / server.SUMMARIES).unlink()
        make_summaries(self.home, [{"id": CONVERSATION, "status": "CASCADE_RUN_STATUS_RUNNING"}])
        write_hub(self.home)
        make_conversation(self.home, CONVERSATION, [user("go"), answer("done"), user("again"),
                                                     generic("c1", "run_command", {"CommandLine": "rm -rf x"}, status=9)])
        view = self.read()
        self.assertTrue(view["running"])
        self.assertEqual(view["turns"][0]["status"], "completed")
        self.assertEqual(view["turns"][1]["status"], "running")
        self.assertEqual(view["turns"][1]["error"], server.WAITING_NOTE)
        self.assertEqual(view["turns"][1]["tools"][0]["status"], "pending")
        self.assertNotIn("approval", view["turns"][1])

    def test_token(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("there")])
        first = self.read()
        self.assertRegex(first["token"], r"^[A-Za-z0-9_.:-]{1,256}$")
        same = self.read(known=first["token"])
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["token"], first["token"])
        self.assertNotIn("turns", same)
        self.assertNotIn("unchanged", self.read(known="other"))
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("there"), user("more")])
        changed = self.read(known=first["token"])
        self.assertNotEqual(changed["token"], first["token"])
        self.assertEqual(len(changed["turns"]), 2)

    def test_limits(self):
        big = "字" * 50000  # 150000 bytes, over a reply's 128 KiB.
        make_conversation(self.home, CONVERSATION, [user("q" * 40000), answer(big)] + [user("x"), answer("y" * 100000)] * 6)
        view = self.read()
        self.assertTrue(view["truncated"])
        self.assertLessEqual(len(json.dumps(view["turns"], ensure_ascii=False).encode()), server.HISTORY_BYTES)
        self.assertEqual(view["turns"][-1]["text"], "y" * 100000)
        many = [user("go"), answer(tools=[call("c%d" % i, "read_file", {"Path": "/p%d" % i}) for i in range(260)])]
        make_conversation(self.home, CONVERSATION, many)
        turn = self.read()["turns"][0]
        self.assertEqual(len(turn["tools"]), server.TOOLS_PER_TURN)
        self.assertTrue(turn["truncated"])
        make_conversation(self.home, CONVERSATION, [user("q" * 40000), answer(big)])
        turn = self.read()["turns"][0]
        self.assertLessEqual(len(turn["prompt"].encode()), server.PROMPT_BYTES)
        self.assertLessEqual(len(turn["text"].encode()), server.REPLY_BYTES)
        self.assertTrue(turn["truncated"])

    def test_unknown_conversation(self):
        with self.assertRaises(server.Refused):
            self.read("nope")
        with self.assertRaises(server.Refused):
            self.read("../etc")

    def test_listed_without_database(self):
        view = self.read()
        self.assertEqual(view["turns"], [])


class TaskNoticeTest(Base):
    """A background task's notice is an activity of the turn, never a
    message, and never carries what the command printed."""

    def setUp(self):
        super().setUp()
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo"}])

    def tasks(self, steps):
        make_conversation(self.home, CONVERSATION, steps)
        turns = self.read()["turns"]
        self.assertNotIn("SECRET OUTPUT", json.dumps(turns, ensure_ascii=False))
        return turns

    def test_exit_zero(self):
        turns = self.tasks([user("go"), answer("started"), finished_task("task-817", "ls -la  /e", 0), answer("all good")])
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["prompt"], "go")
        self.assertEqual(turns[0]["text"], "started\n\nall good")
        self.assertEqual([(t["name"], t["detail"], t["status"]) for t in turns[0]["tools"]],
                         [(server.TASK_NAME, "task-817 完成 · 退出码 0 · ls -la /e", "completed")])

    def test_exit_not_zero(self):
        long = "make " + "x" * 200
        turns = self.tasks([user("go"), finished_task("task-5", long, 2), finished_task("task-6", "false", -1)])
        self.assertEqual([(t["detail"], t["status"]) for t in turns[0]["tools"]], [
            ("task-5 完成 · 退出码 2 · " + long[:80] + "…", "failed"),
            ("task-6 完成 · 退出码 -1 · false", "failed"),
        ])

    def test_exit_code_from_the_text(self):
        notice = system(CONVERSATION + "/task-7", 'Task id "%s/task-7" finished with result: Command exited with code 3. '
                        "Command output: SECRET OUTPUT" % CONVERSATION, event="task_notification")
        turns = self.tasks([user("go"), notice])
        self.assertEqual([(t["detail"], t["status"]) for t in turns[0]["tools"]], [("task-7 完成 · 退出码 3", "failed")])

    def test_nothing_to_tell_the_outcome(self):
        notice = system("", 'Task id "%s/task-9" finished with result: SECRET OUTPUT' % CONVERSATION, event="task_notification")
        turns = self.tasks([user("go"), notice, finished_task("task-10")])
        self.assertEqual([(t["detail"], t["status"]) for t in turns[0]["tools"]],
                         [("task-9 完成", "completed"), ("task-10 完成", "completed")])

    def test_timer(self):
        timer = system(CONVERSATION + "/task-84", "check the build", event="task_notification",
                       render=[(1, "15s timer: Timer has expired"), (10, [(1, "> check the build")])])
        turns = self.tasks([user("go"), timer])
        self.assertEqual([(t["detail"], t["status"]) for t in turns[0]["tools"]],
                         [("task-84 触发 · 15s timer: Timer has expired", "completed")])

    def test_before_the_first_turn(self):
        turns = self.tasks([finished_task("task-1", "make", 0), user("go"), answer("ok")])
        self.assertEqual([t["prompt"] for t in turns], ["", "go"])
        self.assertEqual(turns[0]["text"], "")
        self.assertEqual([(t["name"], t["detail"]) for t in turns[0]["tools"]], [(server.TASK_NAME, "task-1 完成 · 退出码 0 · make")])
        self.assertEqual(turns[1]["tools"], [])


class VersionGuardTest(Base):
    """Any version is read, each step checked; records this reader does not
    know give a note, never their bytes."""

    def setUp(self):
        super().setUp()
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo"}])

    def assertUnsupported(self, view, reason=""):
        self.assertEqual(len(view["turns"]), 1)
        note = view["turns"][0]["text"]
        self.assertTrue(note.startswith(server.UNSUPPORTED_TEXT + "（") and note.endswith("）"), note)
        self.assertIn(reason, note)
        self.assertEqual(view["turns"][0]["prompt"], "")
        self.assertEqual(view["title"], "Demo")

    def test_newer_versions_read(self):
        for version in ("2.36.0", "3.0.0"):
            write_hub(self.home, version=version, pid=2 ** 22 + 12345)
            make_conversation(self.home, CONVERSATION, [user("hi " + version), answer("there")])
            self.assertEqual(server.app_version(self.home), version)
            turn = self.read()["turns"][0]
            self.assertEqual((turn["prompt"], turn["text"]), ("hi " + version, "there"))

    def test_newer_version_with_changed_records_falls_back(self):
        write_hub(self.home, version="3.0.0", pid=2 ** 22 + 12345)
        make_conversation(self.home, CONVERSATION, [user("hi"), step(15, f21=[(1, "moved")])])
        self.assertUnsupported(self.read(), "Antigravity 3.0.0，1/2 步无法解析，第 1 步：回复缺少字段 20")

    def test_version_from_agentapi(self):
        path = self.home / server.AGENTAPI
        path.parent.mkdir(parents=True)
        path.write_text('#!/bin/sh\nexec "/opt/x/releases/3.0.1/resources/bin/language_server" agentapi "$@"\n')
        self.assertEqual(server.app_version(self.home), "3.0.1")
        make_conversation(self.home, CONVERSATION, [user("hi")])
        self.assertEqual(self.read()["turns"][0]["prompt"], "hi")

    def test_unknown_version_reads_checked_steps(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("there")])
        self.assertEqual(server.app_version(self.home), "")
        self.assertEqual(self.read()["turns"][0]["text"], "there")

    def test_a_few_bad_steps_leave_notes(self):
        garbage = (15, 3, b"\xff\xfe\x00garbage\x9c")
        make_conversation(self.home, CONVERSATION, [
            user("one"), answer("first"), garbage, garbage, answer("after"),
            (14, 3, b"\xff\x00broken input"), answer("reply to it"),
            user("three"), answer("a"), answer("b"), answer("c"), answer("d"),
        ])
        turns = self.read()["turns"]
        self.assertEqual([t["prompt"] for t in turns], ["one", server.STEP_NOTE, "three"])
        # Two bad steps in a row leave one note, where they were.
        self.assertEqual(turns[0]["text"], "first\n\n" + server.STEP_NOTE + "\n\nafter")
        self.assertEqual(turns[1]["text"], "reply to it")
        self.assertNotIn("garbage", json.dumps(turns))
        self.assertNotIn("broken", json.dumps(turns))

    def test_bad_step_before_any_message(self):
        make_conversation(self.home, CONVERSATION, [(15, 3, b"\xff"), user("q"), answer("a"), user("q2"), answer("b")])
        turns = self.read()["turns"]
        self.assertEqual((turns[0]["prompt"], turns[0]["text"]), ("", server.STEP_NOTE))
        self.assertEqual(turns[2]["text"], "b")

    def test_too_many_bad_steps_fall_back(self):
        bad = (15, 3, b"\xff\xfe")
        make_conversation(self.home, CONVERSATION, [user("q"), answer("a"), bad, user("q2"), bad, answer("b"), bad])
        self.assertUnsupported(self.read())

    def test_garbage_payload(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), (15, 3, b"\xff\xfe\x00garbage\x9c")])
        view = self.read()
        self.assertUnsupported(view, "（1/2 步无法解析，第 1 步：无法解码）")
        self.assertNotIn("garbage", json.dumps(view))

    def test_type_differs(self):
        kind, status, payload = answer("there")
        make_conversation(self.home, CONVERSATION, [user("hi"), (14, status, payload)])
        self.assertUnsupported(self.read())

    def test_text_that_is_not_text(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), step(15, f20=[(1, b"\xc3\x28 broken")])])
        self.assertUnsupported(self.read())

    def test_moved_field(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), step(15, f21=[(1, "moved")])])
        self.assertUnsupported(self.read())

    def test_new_step_format(self):
        make_conversation(self.home, CONVERSATION, [user("hi")], step_format=2)
        self.assertUnsupported(self.read())

    def test_changed_table(self):
        path = self.home / server.CONVERSATIONS / (CONVERSATION + ".db")
        path.parent.mkdir(parents=True)
        database = sqlite3.connect(path)
        database.execute("create table steps (idx integer, kind integer)")
        database.commit()
        database.close()
        self.assertUnsupported(self.read())

    def test_control_characters_dropped(self):
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("\x1b[31mred\x1b[0m")])
        self.assertEqual(self.read()["turns"][0]["text"], "[31mred[0m")


# ---------------------------------------------------------------- send


class SendTest(Base):
    def setUp(self):
        super().setUp()
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo"}])
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("there")])
        write_agentapi(self.home)
        write_hub(self.home)
        self.saved_wait, server.NEW_CONVERSATION_WAIT = server.NEW_CONVERSATION_WAIT, 0.5

    def tearDown(self):
        server.NEW_CONVERSATION_WAIT = self.saved_wait
        super().tearDown()

    def called(self):
        return (self.home / "agentapi-call.txt").read_text().split("\n")[:-1]

    def test_send_message(self):
        view = server.send(self.home, {"id": CONVERSATION, "text": "keep going", "source": "desktop", "request_id": "r1"})
        self.assertEqual(self.called(), [str(self.home), os.getcwd(), "send-message", CONVERSATION, "keep going"])
        self.assertEqual(view["id"], CONVERSATION)
        self.assertEqual(view["turns"][0]["text"], "there")

    def test_leading_dash_is_not_an_option(self):
        server.send(self.home, {"id": CONVERSATION, "text": "--help me"})
        self.assertEqual(self.called()[2:], ["send-message", CONVERSATION, " --help me"])

    def test_new_conversation_named_in_output(self):
        project = Path(self.folder.name) / "project"
        project.mkdir()
        view = server.send(self.home, {"id": "", "workspace": str(project), "source": "desktop", "text": "start"})
        self.assertEqual(self.called(), [str(self.home), str(project), "new-conversation", "start"])
        self.assertEqual(view["id"], "99999999-8888-4777-8666-555555555555")
        self.assertEqual((view["turns"][0]["prompt"], view["turns"][0]["status"]), ("start", "queued"))

    def test_new_conversation_found_on_disk(self):
        os.environ["FAKE_SILENT"] = "1"
        view = server.send(self.home, {"id": "", "workspace": "/no/such/folder", "text": "start"})
        self.assertEqual(self.called()[1], os.getcwd())
        self.assertEqual(view["id"], "99999999-8888-4777-8666-555555555555")
        self.assertEqual(view["turns"], [])  # Created, not written to yet: no note to update.

    def test_not_running(self):
        write_hub(self.home, pid=2 ** 22 + 12345)
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(str(caught.exception), server.NOT_RUNNING)
        self.assertFalse((self.home / "agentapi-call.txt").exists())

    def test_refusals(self):
        for arguments in ({"id": CONVERSATION, "text": "  "}, {"id": CONVERSATION, "text": "x" * ((32 << 10) + 1)},
                          {"id": "unknown-id", "text": "hi"}, {"id": CONVERSATION, "text": "hi", "source": "cli"}):
            with self.assertRaises(server.Refused):
                server.send(self.home, arguments)

    def test_agentapi_fails(self):
        os.environ["FAKE_FAIL"] = "1"
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertIn("hub refused", str(caught.exception))

    def test_agentapi_of_own_home(self):
        (self.home / server.AGENTAPI).unlink()
        own = Path(os.environ["HOME"])
        write_agentapi(own)
        server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(self.called()[0], str(self.home))

    def addresses(self):
        lines = (self.home / "agentapi-env.txt").read_text().split("\n")[:-1]
        return [tuple(lines[i:i + 2]) for i in range(0, len(lines), 2)]

    def test_address_and_token_of_the_running_app(self):
        server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(self.addresses(), [("127.0.0.1:41001", TOKEN)])

    def test_newest_running_hub(self):
        dead = 2 ** 22 + 12345
        write_hub(self.home, name="hub_9.json", pid=dead, http=49001)
        older = self.home / server.DATA / "daemon" / "hub_1.json"
        os.utime(older, (1, 1))
        write_hub(self.home, name="hub_2.json", http=42001, token="newer-token")
        server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(self.addresses(), [("127.0.0.1:42001", "newer-token")])

    def test_only_dead_hubs(self):
        write_hub(self.home, pid=2 ** 22 + 12345)
        write_hub(self.home, name="hub_3.json", pid=2 ** 22 + 12346)
        with self.assertRaises(server.Refused) as caught:
            server.run_agentapi(self.home, ["send-message", CONVERSATION, "hi"])
        self.assertEqual(str(caught.exception), server.NOT_RUNNING)

    def test_hub_without_token(self):
        write_hub(self.home, token="")
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(str(caught.exception), server.NOT_RUNNING)

    def test_tls_port_after_a_failed_connection(self):
        os.environ["FAKE_HTTPS_ONLY"] = "1"
        server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(self.addresses(), [("127.0.0.1:41001", TOKEN), ("127.0.0.1:41002", TOKEN)])

    def test_both_ports_fail(self):
        os.environ["FAKE_HTTPS_ONLY"] = "1"
        write_hub(self.home, https=41003)
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertIn("connection refused", str(caught.exception))
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(len(self.addresses()), 2)

    def test_error_of_printed_json(self):
        os.environ["FAKE_JSON_FAIL"] = "1"
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertEqual(str(caught.exception), "Antigravity 没有接受这条消息：conversation not found (token ***)")
        self.assertEqual(len(self.addresses()), 1)  # Not a failure to connect: no second try.

    def test_failure_reasons(self):
        self.assertEqual(server.failure_reason('{\n  "error": "ANTIGRAVITY_LS_ADDRESS is not set"\n}\n', "", TOKEN),
                         "ANTIGRAVITY_LS_ADDRESS is not set")
        self.assertEqual(server.failure_reason("", '{"message": "bad %s"' % TOKEN + '}', TOKEN), "bad ***")
        self.assertEqual(server.failure_reason("{\n  \"partial\": 1,\n}\n", "", TOKEN), "\"partial\": 1,")
        self.assertEqual(server.failure_reason("{\n}\n", "boom\n}\n", TOKEN), "boom")
        self.assertEqual(server.failure_reason("", "", TOKEN), "")

    def test_stop_and_respond(self):
        for name, text in (("conversation_stop", server.NO_STOP), ("conversation_respond", server.NO_RESPOND)):
            result = server.handle_call({"name": name, "arguments": {"account": {"home": str(self.home)}, "id": CONVERSATION}})
            self.assertTrue(result["isError"])
            self.assertEqual(result["content"][0]["text"], text)


# ---------------------------------------------------------------- the running app's language server


class FakeLanguageServer(http.server.BaseHTTPRequestHandler):
    """Answers as Antigravity's language server does over Connect (JSON):
    routes maps a path to (status, answer) or to a function of the body."""
    routes = {}
    calls = []
    delay = 0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        FakeLanguageServer.calls.append((self.path, dict(self.headers), body))
        if FakeLanguageServer.delay:
            time.sleep(FakeLanguageServer.delay)
        if self.headers.get("x-codeium-csrf-token") != TOKEN or self.headers.get("x-antigravity-csrf-token") != TOKEN:
            status, answer = 403, {"code": "permission_denied"}
        else:
            route = FakeLanguageServer.routes.get(self.path, (404, {"code": "unimplemented"}))
            status, answer = route(body) if callable(route) else route
        data = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except OSError:
            pass  # The caller stopped waiting.

    def log_message(self, *args):
        pass


LS = "/exa.language_server_pb.LanguageServerService/"


def live_user(words, status="CORTEX_STEP_STATUS_DONE"):
    return {"type": "CORTEX_STEP_TYPE_USER_INPUT", "status": status,
            "metadata": {"createdAt": "2026-12-12T01:02:03Z"}, "userInput": {"userResponse": words, "items": [{"text": words}]}}


def live_answer(words="", calls=(), status="CORTEX_STEP_STATUS_DONE"):
    response = {"thinking": "private thoughts", "toolCalls": [{"id": i, "name": n, "argumentsJson": json.dumps(a)} for i, n, a in calls]}
    if words:
        response["response"] = words
    return {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "status": status, "plannerResponse": response}


def live_tool(call_id, name, arguments, status):
    return {"type": "CORTEX_STEP_TYPE_GENERIC", "status": status,
            "metadata": {"toolCall": {"id": call_id, "name": name, "argumentsJson": json.dumps(arguments)}},
            "generic": {"result": {"output": "SECRET OUTPUT"}}}


class LiveBase(Base):
    def setUp(self):
        super().setUp()
        FakeLanguageServer.routes, FakeLanguageServer.calls, FakeLanguageServer.delay = {}, [], 0
        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeLanguageServer)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.port = self.http.server_address[1]
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo", "project": "proj-1"}])
        make_conversation(self.home, CONVERSATION, [user("from the database"), answer("old answer")])
        write_hub(self.home, http=self.port, https=self.port + 1 if self.port < 65535 else 1)
        write_agentapi(self.home)
        self.saved_send, self.saved_wait = server.SEND_SECONDS, server.NEW_CONVERSATION_WAIT
        server.NEW_CONVERSATION_WAIT = 0.5

    def tearDown(self):
        server.SEND_SECONDS, server.NEW_CONVERSATION_WAIT = self.saved_send, self.saved_wait
        self.http.shutdown()
        self.http.server_close()
        super().tearDown()

    def trajectory(self, steps, status="CASCADE_RUN_STATUS_IDLE", total=None):
        answer = {"trajectory": {"cascadeId": CONVERSATION, "steps": steps}, "status": status}
        if total is not None:
            answer["numTotalSteps"] = total
        FakeLanguageServer.routes[LS + "GetCascadeTrajectory"] = (200, answer)

    def paths(self):
        return [path for path, _, _ in FakeLanguageServer.calls]

    def agentapi_called(self):
        return (self.home / "agentapi-call.txt").exists()


class LiveReadTest(LiveBase):
    def test_answer_in_progress(self):
        self.trajectory([
            live_user("live question"),
            live_answer("partial answer", calls=[("c1", "run_command", {"CommandLine": "make test"})]),
            live_tool("c1", "run_command", {"CommandLine": "make test"}, "CORTEX_STEP_STATUS_RUNNING"),
        ], status="CASCADE_RUN_STATUS_RUNNING")
        view = self.read()
        self.assertTrue(view["running"])
        turn = view["turns"][-1]
        self.assertEqual((turn["prompt"], turn["text"], turn["status"]), ("live question", "partial answer", "running"))
        self.assertEqual([(t["id"], t["detail"], t["status"]) for t in turn["tools"]], [("c1", "make test", "running")])
        whole = json.dumps(view, ensure_ascii=False)
        for hidden in ("SECRET OUTPUT", "private thoughts", TOKEN, "from the database"):
            self.assertNotIn(hidden, whole)
        path, headers, body = FakeLanguageServer.calls[0]
        self.assertEqual(path, LS + "GetCascadeTrajectory")
        self.assertEqual(body, {"cascadeId": CONVERSATION, "verbosity": "CLIENT_TRAJECTORY_VERBOSITY_PROD_UI"})
        self.assertEqual(headers.get("Connect-Protocol-Version"), "1")

    def test_token_follows_live_content(self):
        self.trajectory([live_user("q"), live_answer("a")], status="CASCADE_RUN_STATUS_RUNNING")
        first = self.read()
        self.assertTrue(self.read(known=first["token"])["unchanged"])
        self.trajectory([live_user("q"), live_answer("a, and more")], status="CASCADE_RUN_STATUS_RUNNING")
        changed = self.read(known=first["token"])
        self.assertNotIn("unchanged", changed)
        self.assertEqual(changed["turns"][0]["text"], "a, and more")

    def test_numbers_for_enums_and_snake_case(self):
        self.trajectory([{"type": 14, "status": 3, "user_input": {"user_response": "numbers"}},
                         {"type": "15", "status": 3, "planner_response": {"modified_response": "fine"}}])
        turn = self.read()["turns"][0]
        self.assertEqual((turn["prompt"], turn["text"]), ("numbers", "fine"))

    def test_more_pages(self):
        self.trajectory([live_user("q"), live_answer("one")], total=3)
        FakeLanguageServer.routes[LS + "GetCascadeTrajectorySteps"] = lambda body: (
            200, {"steps": [live_answer("two")]} if body.get("stepOffset") == 2 else {"steps": []})
        self.assertEqual(self.read()["turns"][0]["text"], "one\n\ntwo")

    def test_task_notice_and_error(self):
        self.trajectory([live_user("q"), {"type": "CORTEX_STEP_TYPE_SYSTEM_MESSAGE", "status": "CORTEX_STEP_STATUS_DONE",
                                          "systemMessage": {"eventType": "task_notification",
                                                            "agentMessage": {"sender": CONVERSATION + "/task-3", "content": "done"},
                                                            "renderInfo": {"contentBlocks": [{"terminal": {"command": "make", "exitCode": 2}}]}}},
                         {"type": "CORTEX_STEP_TYPE_ERROR_MESSAGE", "errorMessage": {"error": {"userErrorMessage": "quota"}}}])
        turn = self.read()["turns"][0]
        self.assertEqual([(t["detail"], t["status"]) for t in turn["tools"]], [("task-3 完成 · 退出码 2 · make", "failed")])
        self.assertEqual((turn["status"], turn["error"]), ("failed", "quota"))

    def test_database_when_the_server_cannot_say(self):
        for route in ((404, {"code": "unimplemented"}), (200, {"trajectory": {"steps": [{"status": 3}]}}), (200, ["not", "an object"]),
                      (200, {"trajectory": {"steps": [{"type": 14, "userInput": {"userResponse": 5}}]}})):
            FakeLanguageServer.routes[LS + "GetCascadeTrajectory"] = route
            server.PARSED.clear()
            self.assertEqual(self.read()["turns"][0]["prompt"], "from the database", route)

    def test_live_conversation_not_yet_on_disk(self):
        self.trajectory([live_user("brand new")], status="CASCADE_RUN_STATUS_RUNNING")
        view = self.read("77777777-6666-4555-8444-333333333333")
        self.assertEqual(view["turns"][0]["prompt"], "brand new")

    def test_app_not_running_reads_the_database(self):
        write_hub(self.home, pid=2 ** 22 + 12345, http=self.port)
        self.assertEqual(self.read()["turns"][0]["prompt"], "from the database")
        self.assertEqual(FakeLanguageServer.calls, [])


class LiveSendTest(LiveBase):
    def test_message_as_the_users(self):
        FakeLanguageServer.routes[LS + "SendUserCascadeMessage"] = (200, {"cascadeId": CONVERSATION})
        self.trajectory([live_user("hello from the phone")], status="CASCADE_RUN_STATUS_RUNNING")
        request = "3F2504E0-4F89-41D3-9A0C-0305E82C3301"
        view = server.send(self.home, {"id": CONVERSATION, "text": "-v hello from the phone", "request_id": request})
        path, headers, body = FakeLanguageServer.calls[0]
        self.assertEqual(path, LS + "SendUserCascadeMessage")
        self.assertEqual(body, {"cascadeId": CONVERSATION, "items": [{"text": "-v hello from the phone"}],
                                "clientMessageId": request.lower()})
        self.assertFalse(self.agentapi_called())
        self.assertEqual((view["turns"][0]["prompt"], view["turns"][0]["status"]), ("hello from the phone", "running"))
        self.assertNotIn(TOKEN, json.dumps(view))

    def test_request_id_only_when_it_is_one(self):
        FakeLanguageServer.routes[LS + "SendUserCascadeMessage"] = (200, {})
        server.send(self.home, {"id": CONVERSATION, "text": "hi", "request_id": "not-a-uuid"})
        self.assertNotIn("clientMessageId", FakeLanguageServer.calls[0][2])

    def test_command_line_when_the_server_will_not(self):
        FakeLanguageServer.routes[LS + "SendUserCascadeMessage"] = (404, {"code": "unimplemented", "message": "no " + TOKEN})
        server.send(self.home, {"id": CONVERSATION, "text": "via the command line"})
        self.assertEqual(self.called()[2:], ["send-message", CONVERSATION, "via the command line"])
        # Antigravity keeps it as a message from outside, hidden or not, from
        # whatever sender: the phone shows it as the user's.
        make_conversation(self.home, CONVERSATION, [user("first"), answer("a"),
                                                    system("", "via the command line", hidden=True), answer("b")])
        FakeLanguageServer.routes[LS + "GetCascadeTrajectory"] = (404, {})
        turns = self.read()["turns"]
        self.assertEqual([(t["prompt"], t["text"]) for t in turns], [("first", "a"), ("via the command line", "b")])

    def test_sent_text_found_in_the_message_body(self):
        server.remember_sent(self.home, CONVERSATION, "only in the body")
        whole = step(101, f114=[(1, "[Message] timestamp=2026-12-12T00:00:00Z sender=cli\nonly in the body"), (4, [(3, "system")])])
        make_conversation(self.home, CONVERSATION, [user("first"), answer("a"), whole, answer("b")])
        FakeLanguageServer.routes[LS + "GetCascadeTrajectory"] = (404, {})
        self.assertEqual([t["prompt"] for t in self.read()["turns"]], ["first", "only in the body"])

    def test_no_answer_in_time_is_not_sent_again(self):
        server.SEND_SECONDS = 0.3
        FakeLanguageServer.delay = 1
        FakeLanguageServer.routes[LS + "SendUserCascadeMessage"] = (200, {})
        with self.assertRaises(server.Refused) as caught:
            server.send(self.home, {"id": CONVERSATION, "text": "hi"})
        self.assertIn("没有及时回应", str(caught.exception))
        self.assertFalse(self.agentapi_called())

    def test_new_conversation_in_the_project(self):
        new = "88888888-7777-4666-8555-444444444444"
        FakeLanguageServer.routes["/jetski.product.v1.ConversationService/CreateConversation"] = (200, {"conversation": {"id": new}})
        self.trajectory([live_user("start it")], status="CASCADE_RUN_STATUS_RUNNING")
        view = server.send(self.home, {"id": "", "workspace": PROJECT + "/sub", "text": "start it"})
        self.assertEqual(self.paths()[:2], ["/product.v1.ConversationService/CreateConversation",
                                            "/jetski.product.v1.ConversationService/CreateConversation"])
        self.assertEqual(FakeLanguageServer.calls[1][2], {"projectId": "proj-1", "prompt": [{"text": "start it"}]})
        self.assertEqual((view["id"], view["turns"][0]["prompt"]), (new, "start it"))
        self.assertFalse(self.agentapi_called())

    def test_new_conversation_outside_a_project(self):
        new = "99999999-1111-4222-8333-444444444444"
        FakeLanguageServer.routes[LS + "StartCascade"] = (200, {"cascadeId": new})
        FakeLanguageServer.routes[LS + "SendUserCascadeMessage"] = (200, {})
        self.trajectory([live_user("elsewhere")])
        view = server.send(self.home, {"id": "", "workspace": "/e/Other Project", "text": "elsewhere"})
        self.assertEqual(self.paths()[:2], [LS + "StartCascade", LS + "SendUserCascadeMessage"])
        self.assertEqual(FakeLanguageServer.calls[0][2], {"workspaceUris": ["file:///e/Other%20Project"]})
        self.assertEqual(FakeLanguageServer.calls[1][2]["cascadeId"], new)
        self.assertEqual(view["id"], new)

    def test_new_conversation_by_the_command_line(self):
        view = server.send(self.home, {"id": "", "workspace": PROJECT, "text": "fallback"})
        self.assertEqual(self.called()[2:], ["new-conversation", "fallback"])
        self.assertEqual(view["id"], "99999999-8888-4777-8666-555555555555")

    def test_new_conversation_with_model_rpc_and_cli(self):
        new = "88888888-7777-4666-8555-444444444444"
        FakeLanguageServer.routes["/jetski.product.v1.ConversationService/CreateConversation"] = (200, {"conversation": {"id": new}})
        self.trajectory([live_user("with model")], status="CASCADE_RUN_STATUS_RUNNING")
        view = server.send(self.home, {"id": "", "workspace": PROJECT + "/sub", "text": "with model", "model": "pro"})
        self.assertEqual(FakeLanguageServer.calls[1][2],
                         {"projectId": "proj-1", "prompt": [{"text": "with model"}], "model": "pro"})
        self.assertEqual(view["id"], new)

        # CLI fallback passes --model=... safely.
        FakeLanguageServer.routes.clear()
        FakeLanguageServer.calls.clear()
        view2 = server.send(self.home, {"id": "", "workspace": PROJECT, "text": "cli model", "model": "gemini-3.8-flash-high"})
        self.assertEqual(self.called()[2:], ["new-conversation", "--model=gemini-3.8-flash-high", "cli model"])
        self.assertEqual(view2["id"], "99999999-8888-4777-8666-555555555555")

        # Continuing existing conversation with model or bad model token is refused.
        with self.assertRaisesRegex(server.Refused, "新建对话"):
            server.send(self.home, {"id": CONVERSATION, "text": "follow up", "model": "pro"})
        with self.assertRaisesRegex(server.Refused, "模型"):
            server.send(self.home, {"id": "", "workspace": PROJECT, "text": "bad", "model": "--inject"})

    def called(self):
        return (self.home / "agentapi-call.txt").read_text().split("\n")[:-1]


# ---------------------------------------------------------------- the program


class ProgramTest(Base):
    def test_json_rpc(self):
        make_summaries(self.home, [{"id": CONVERSATION, "title": "Demo"}])
        make_conversation(self.home, CONVERSATION, [user("hi"), answer("there")])
        account = {"id": "default", "home": str(self.home), "default": True}
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "conversations_list",
                                                                            "arguments": {"account": account, "workspaces": [PROJECT]}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "conversation_read",
                                                                            "arguments": {"account": account, "id": CONVERSATION}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "conversation_send",
                                                                            "arguments": {"account": account, "id": CONVERSATION, "text": "hi"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "conversations_list", "arguments": {}}},
        ]
        done = subprocess.run([sys.executable, str(SERVER)], input="\n".join(json.dumps(m) for m in messages) + "\n",
                              capture_output=True, text=True, timeout=30, env=dict(os.environ))
        replies = [json.loads(line) for line in done.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6])
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                         {"conversations_list", "conversation_read", "conversation_send", "conversation_stop", "conversation_respond"})
        self.assertEqual(replies[2]["result"]["structuredContent"]["conversations"][0]["id"], CONVERSATION)
        self.assertEqual(replies[3]["result"]["structuredContent"]["turns"][0]["text"], "there")
        self.assertEqual(replies[4]["result"]["content"][0]["text"], server.NOT_RUNNING)
        self.assertTrue(replies[5]["result"]["isError"])

    def test_manifest(self):
        manifest = json.loads((SERVER.parent / "plugin.json").read_text())
        self.assertEqual(manifest["engines"]["cage"], ">=0.2.13")
        self.assertIn("conversations", manifest["roles"])
        self.assertEqual(manifest["contributes"]["mcpServers"], [{"id": "adapter", "command": ["python3", "server.py"]}])
        source = manifest["contributes"]["conversations"][0]["sources"][0]
        self.assertEqual((manifest["contributes"]["conversations"][0]["app"], source["id"], source["kind"]),
                         ("antigravity", server.SOURCE, "desktop"))
        self.assertEqual(source["continue"], {"send": True, "desktop": True})
        self.assertIn('"version": "%s"' % manifest["version"], SERVER.read_text())


if __name__ == "__main__":
    unittest.main()

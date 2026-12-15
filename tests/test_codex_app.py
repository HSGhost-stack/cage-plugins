"""Codex conversations for the phone: logs and Codex's list made up in a
temporary home, and a stand-in for `codex app-server` that speaks its
JSON-RPC over stdio."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


SERVER = Path(__file__).resolve().parents[1] / "plugins" / "codex-app" / "server.py"
spec = importlib.util.spec_from_file_location("codex_app", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

ONE = "01a2682d-ab92-77a2-ab1a-8178d5741a26"
TWO = "019a0000-0000-7000-8000-000000000002"
THREE = "019a0000-0000-7000-8000-000000000003"
FOUR = "019a0000-0000-7000-8000-000000000004"
FIVE = "019a0000-0000-7000-8000-000000000005"
SIX = "019a0000-0000-7000-8000-000000000006"
NEW = "019a0000-0000-7000-8000-0000000000ff"
STAMP = "2026-12-11T10:00:00.000Z"

# A stand-in for `codex app-server`: answers what this adapter asks, writes
# the rollout lines Codex would, asks for one approval per turn and notes
# every message it got in fake-server.jsonl under CODEX_HOME.
FAKE_APP_SERVER = r'''
import glob, json, os, sys
home = os.environ["CODEX_HOME"]
note = open(os.path.join(home, "fake-server.jsonl"), "a")
NEW = "%s"

def out(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()

def log_of(thread):
    found = glob.glob(os.path.join(home, "sessions", "**", "rollout-*-%%s.jsonl" %% thread), recursive=True)
    return found[0]

def append(thread, *lines):
    with open(log_of(thread), "a") as stream:
        for kind, payload in lines:
            stream.write(json.dumps({"timestamp": "2026-12-11T10:00:00Z", "type": kind, "payload": payload}) + "\n")

turns = {}
for raw in sys.stdin:
    message = json.loads(raw)
    note.write(json.dumps(message) + "\n"); note.flush()
    method, params, ident = message.get("method"), message.get("params") or {}, message.get("id")
    if method is None:
        thread, turn = turns.pop(ident)
        accepted = message["result"]["decision"] == "accept"
        append(thread,
               ("event_msg", {"type": "item_completed", "item": {"type": "CommandExecution", "id": "cmd-1",
                              "command": "rm -rf build", "status": "completed" if accepted else "declined"}}),
               ("event_msg", {"type": "item_completed", "item": {"type": "AgentMessage", "id": "msg-1",
                              "content": [{"type": "Text", "text": "done"}]}}),
               ("event_msg", {"type": "task_complete", "turn_id": turn}))
        out({"method": "serverRequest/resolved", "params": {"threadId": thread, "requestId": ident}})
        out({"method": "turn/completed", "params": {"threadId": thread, "turn": {"id": turn, "status": "completed", "items": []}}})
    elif method == "initialize":
        out({"id": ident, "result": {"userAgent": "fake"}})
    elif method == "thread/start":
        folder = os.path.join(home, "sessions", "2026", "12", "11")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "rollout-2026-12-11T10-00-00-%%s.jsonl" %% NEW), "w") as stream:
            stream.write(json.dumps({"type": "session_meta", "payload": {"id": NEW, "cwd": params["cwd"], "source": "vscode",
                                                                          "originator": "cage_mobile", "thread_source": "user"}}) + "\n")
        out({"id": ident, "result": {"thread": {"id": NEW}}})
    elif method == "thread/resume":
        out({"id": ident, "result": {"thread": {"id": params["threadId"]}}})
    elif method == "turn/start":
        thread = params["threadId"]
        turn = "turn-%%d" %% (len(turns) + 100)
        out({"id": ident, "result": {"turn": {"id": turn, "status": "inProgress", "items": []}}})
        out({"method": "turn/started", "params": {"threadId": thread, "turn": {"id": turn, "status": "inProgress", "items": []}}})
        append(thread, ("event_msg", {"type": "task_started", "turn_id": turn}),
               ("event_msg", {"type": "item_completed", "item": {"type": "UserMessage", "id": "u",
                              "content": [{"type": "text", "text": params["input"][0]["text"]}]}}))
        turns[900 + len(turns)] = (thread, turn)
        out({"id": 900 + len(turns) - 1, "method": "item/commandExecution/requestApproval",
             "params": {"threadId": thread, "turnId": turn, "itemId": "cmd-1", "command": "rm -rf build",
                        "cwd": "/work", "reason": "clean up", "startedAtMs": 1}})
    elif method == "turn/interrupt":
        out({"id": ident, "result": {}})
        append(params["threadId"], ("event_msg", {"type": "turn_aborted", "reason": "interrupted", "turn_id": params["turnId"]}))
        out({"method": "turn/completed", "params": {"threadId": params["threadId"],
                                                    "turn": {"id": params["turnId"], "status": "interrupted", "items": []}}})
    elif ident is not None:
        out({"id": ident, "error": {"code": -32601, "message": "unknown"}})
note.write(json.dumps({"exited": True}) + "\n"); note.flush()
''' % NEW


def account(home):
    return {"id": "", "home": str(home), "default": True}


def meta(ident, cwd, source="cli", originator="codex_cli_rs", **extra):
    payload = {"id": ident, "cwd": cwd, "source": source, "originator": originator, "base_instructions": {"text": "x" * 100}}
    payload.update(extra)
    return {"timestamp": STAMP, "type": "session_meta", "payload": payload}


def event(kind, **payload):
    payload["type"] = kind
    return {"timestamp": STAMP, "type": "event_msg", "payload": payload}


def item(kind, **payload):
    payload["type"] = kind
    return {"timestamp": STAMP, "type": "response_item", "payload": payload}


def wait_for(check, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux desktop launcher")
class DesktopSocketTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.directory = self.home / ".codex"
        self.directory.mkdir()
        self.directory.chmod(0o775)
        spec = importlib.util.spec_from_file_location("desktop_cli", SERVER.with_name("desktop-cli.py"))
        self.cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.cli)
        env = mock.patch.dict(os.environ, HOME=str(self.home))
        env.start()
        self.addCleanup(env.stop)

    def test_only_remove_external_writes_on_the_socket_parent(self):
        child = self.directory / "sessions"
        child.mkdir()
        child.chmod(0o775)
        for before, after in [(0o775, 0o755), (0o770, 0o750), (0o707, 0o705),
                              (0o755, 0o755), (0o700, 0o700)]:
            with self.subTest(mode=oct(before)):
                self.directory.chmod(before)
                self.cli.prepare_socket_dir(self.directory)
                self.assertEqual(self.directory.stat().st_mode & 0o777, after)
                with mock.patch.object(os, "fchmod") as change:
                    self.cli.prepare_socket_dir(self.directory)
                    change.assert_not_called()
                self.assertEqual(child.stat().st_mode & 0o777, 0o775)

    def test_no_changes_to_shared_custom_symlink_or_foreign_directory(self):
        with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(PermissionError):
                self.cli.prepare_socket_dir(self.directory)
        other = self.home / "shared"
        self.directory.rename(other)
        self.directory.symlink_to(other, target_is_directory=True)
        for path in (other, self.directory):
            with self.assertRaises(OSError):
                self.cli.prepare_socket_dir(path)
            self.assertEqual(other.stat().st_mode & 0o777, 0o775)

    def test_probes_and_explicit_transports_leave_permissions_alone(self):
        for args in (["--version"], ["app-server", "--help"], ["app-server", "--listen", "off"]):
            self.cli.desktop(args, self.directory / "mobile.sock")
        self.assertEqual(self.directory.stat().st_mode & 0o777, 0o775)


class CodexAppTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        (self.home / ".codex").mkdir()
        self.work = self.home / "work"
        (self.work / "sub").mkdir(parents=True)
        server.SENT_REQUESTS.clear()
        server.SUMMARIES.clear()
        server.TRANSCRIPTS.clear()
        self.addCleanup(server.stop_all)

    def write_log(self, ident, lines, folder="sessions", mtime=None, packed=False):
        place = self.home / ".codex" / folder / "2026" / "12" / "11"
        place.mkdir(parents=True, exist_ok=True)
        path = place / ("rollout-2026-12-11T10-00-00-%s.jsonl" % ident)
        path.write_text("".join(json.dumps(line) + "\n" for line in lines))
        if packed:
            subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
            path = path.with_name(path.name + ".zst")
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def write_threads(self, rows):
        database = sqlite3.connect(self.home / ".codex" / "state_5.sqlite")
        database.execute("create table threads (id text primary key, rollout_path text, source text, thread_source text, "
                         "originator text, cwd text, title text, name text, archived integer, updated_at integer, "
                         "updated_at_ms integer)")
        for row in rows:
            database.execute("insert into threads values (?,?,?,?,?,?,?,?,?,?,?)", row)
        database.commit()
        database.close()

    def listed(self, *folders):
        return {c["id"]: c for c in server.list_conversations(self.home, list(folders))["conversations"]}

    # -- listing

    def test_list_filters_by_folder_and_tells_sources_apart(self):
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, work + "/sub"), event("user_message", message="<environment_context>x</environment_context>"),
                             event("user_message", message="fix the build\nplease")])
        self.write_log(TWO, [meta(TWO, work, source="vscode", originator="Codex Desktop"), event("user_message", message="desk")])
        self.write_log(THREE, [meta(THREE, work + "-other"), event("user_message", message="elsewhere")])
        self.write_log(FOUR, [meta(FOUR, work, source={"subagent": {"thread_spawn": {"depth": 1}}}), event("user_message", message="sub")])
        self.write_log(FIVE, [meta(FIVE, work, source="exec", thread_source="user"), event("user_message", message="exec run")],
                       folder="archived_sessions")
        self.write_log(SIX, [meta(SIX, work, thread_source="review"), event("user_message", message="review")])
        found = self.listed(work)
        self.assertEqual(set(found), {ONE, TWO, FIVE})
        self.assertEqual((found[ONE]["source"], found[ONE]["title"], found[ONE]["workspace"]), ("cli", "fix the build please", work + "/sub"))
        self.assertEqual(found[TWO]["source"], "desktop")
        self.assertEqual((found[FIVE]["source"], found[FIVE]["archived"]), ("cli", True))
        self.assertEqual(self.listed(work + "/sub").keys(), {ONE})
        self.assertEqual(self.listed("relative/path"), {})

    def test_list_prefers_codex_threads_table(self):
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, "/somewhere/else"), event("user_message", message="first words")])
        self.write_log(TWO, [meta(TWO, work), event("user_message", message="kept")])
        self.write_log(THREE, [meta(THREE, work), event("user_message", message="archived")])
        self.write_threads([
            (ONE, "", "vscode", "user", "Codex Desktop", work, "first words", "Renamed", 0, 100, 2000000000000),
            (TWO, "", "cli", "user", "codex_cli_rs", work, "kept", "", 0, 100, None),
            (THREE, "", "cli", "user", "codex_cli_rs", work, "archived", None, 1, 100, None),
        ])
        found = self.listed(work)
        self.assertEqual((found[ONE]["title"], found[ONE]["source"], found[ONE]["updated_at"]), ("Renamed", "desktop", 2000000000.0))
        self.assertEqual(found[TWO]["title"], "kept")
        self.assertTrue(found[THREE]["archived"])
        self.assertEqual(list(found)[0], ONE)  # Newest first.

    def test_list_marks_running_and_other_source(self):
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, work), event("task_started", turn_id="t1"), event("user_message", message="go")])
        self.write_log(TWO, [meta(TWO, work), event("task_started", turn_id="t1")], mtime=time.time() - 3600)
        self.write_log(THREE, [meta(THREE, work, source="vscode", originator="Codex Desktop"), event("user_message", message="hi"),
                               meta(THREE, work, source="cli", originator="codex_cli_rs")])
        found = self.listed(work)
        self.assertTrue(found[ONE]["running"])
        self.assertFalse(found[TWO]["running"])
        self.assertEqual((found[THREE]["source"], found[THREE]["also"]), ("desktop", "cli"))
        self.assertEqual(found[ONE]["also"], "")

    def test_list_reads_only_what_was_appended(self):
        work = str(self.work)
        path = self.write_log(ONE, [meta(ONE, work), event("task_complete")])
        self.assertFalse(self.listed(work)[ONE]["running"])
        summary = server.SUMMARIES[str(path)]
        offset = summary.offset
        with open(path, "a") as stream:
            stream.write(json.dumps(event("task_started", turn_id="t2")) + "\n")
        self.assertTrue(self.listed(work)[ONE]["running"])
        self.assertIs(server.SUMMARIES[str(path)], summary)
        self.assertGreater(summary.offset, offset)

    @unittest.skipUnless(shutil.which("zstd"), "zstd is not installed")
    def test_packed_logs_are_read(self):
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, work), event("user_message", message="packed"), event("agent_message", message="yes")], packed=True)
        self.assertEqual(self.listed(work)[ONE]["title"], "packed")
        turns = server.read_conversation(self.home, ONE)["turns"]
        self.assertEqual((turns[0]["prompt"], turns[0]["text"]), ("packed", "yes"))

    # -- reading

    def test_read_older_log_format(self):
        work = str(self.work)
        patch = "*** Begin Patch\n*** Update File: a.py\n@@\n-x\n+y\n*** Add File: b.py\n+z\n*** End Patch"
        self.write_log(ONE, [
            meta(ONE, work),
            event("task_started", turn_id="t1"),
            item("message", role="user", content=[{"type": "input_text", "text": "<environment_context>cwd</environment_context>"}]),
            event("user_message", message="build it"),
            item("reasoning", summary=[{"type": "summary_text", "text": "secret thoughts"}]),
            item("function_call", name="shell", call_id="c1", arguments=json.dumps({"command": ["bash", "-lc", "make all\nmake test"]})),
            item("function_call_output", call_id="c1", output=json.dumps({"output": "boom", "metadata": {"exit_code": 2}})),
            item("custom_tool_call", name="apply_patch", call_id="c2", input=patch),
            item("custom_tool_call_output", call_id="c2", output="Success. Updated the following files:\nM a.py"),
            item("web_search_call", id="w1", status="completed", action={"type": "search", "query": "codex docs"}),
            item("function_call", name="mcp__docs__lookup", call_id="c3", arguments=json.dumps({"q": "x"})),
            event("agent_message", message="Built, but tests fail."),
            item("message", role="assistant", content=[{"type": "output_text", "text": "Built, but tests fail."}]),
            event("task_complete", turn_id="t1", last_agent_message="Built, but tests fail."),
            {"timestamp": STAMP, "type": "compacted", "payload": {"message": "summary"}},
            event("context_compacted"),
            event("task_started", turn_id="t2"),
            event("user_message", message="again"),
            item("function_call", name="exec_command", call_id="c4", arguments=json.dumps({"cmd": "sleep 100"})),
            event("turn_aborted", reason="interrupted", turn_id="t2"),
        ])
        answer = server.read_conversation(self.home, ONE)
        self.assertEqual((answer["source"], answer["workspace"], answer["running"], answer["truncated"]), ("cli", work, False, False))
        first, compaction, second = answer["turns"]
        self.assertEqual((first["id"], first["prompt"], first["text"], first["status"]), ("t1", "build it", "Built, but tests fail.", "completed"))
        self.assertEqual([(t["name"], t["detail"], t["status"]) for t in first["tools"]], [
            ("shell", "make all …（另 1 行）", "failed"),
            ("apply_patch", "修改 2 个文件：a.py、b.py", "completed"),
            ("web_search", "codex docs", "completed"),
            ("mcp__docs__lookup", '{"q":"x"}', "called"),
        ])
        self.assertEqual([t["name"] for t in compaction["tools"]], ["compaction"])
        self.assertEqual((second["prompt"], second["status"], second["tools"][0]["detail"]), ("again", "stopped", "sleep 100"))
        self.assertNotIn("secret thoughts", json.dumps(answer))
        self.assertNotIn("boom", json.dumps(answer))

    def test_read_newer_log_format_prefers_items(self):
        work = str(self.work)
        self.write_log(ONE, [
            meta(ONE, work, source="vscode", originator="Codex Desktop", history_mode="paginated"),
            event("task_started", turn_id="t1"),
            item("message", role="user", content=[{"type": "input_text", "text": "# AGENTS.md instructions\n..."}]),
            event("item_completed", item={"type": "UserMessage", "id": "u1", "content": [{"type": "text", "text": "测试\n"}]}),
            item("function_call", name="shell", call_id="c1", arguments=json.dumps({"command": ["ls"]})),
            event("item_completed", item={"type": "CommandExecution", "id": "x1", "command": "ls -la", "status": "completed", "exit_code": 0}),
            event("item_completed", item={"type": "FileChange", "id": "x2", "status": "declined",
                                          "changes": [{"path": "/w/a.txt", "kind": "add", "diff": "+secret"}]}),
            event("item_completed", item={"type": "Reasoning", "id": "r", "summary": ["hidden"]}),
            event("item_completed", item={"type": "AgentMessage", "id": "a1", "content": [{"type": "Text", "text": "好的"}]}),
            event("task_complete", turn_id="t1", error={"message": "model not supported"}),
        ])
        answer = server.read_conversation(self.home, ONE)
        self.assertEqual(answer["source"], "desktop")
        turn, = answer["turns"]
        self.assertEqual((turn["prompt"], turn["text"], turn["status"], turn["error"]), ("测试", "好的", "failed", "model not supported"))
        self.assertEqual([(t["name"], t["detail"], t["status"]) for t in turn["tools"]],
                         [("shell", "ls -la", "completed"), ("apply_patch", "修改 1 个文件：/w/a.txt", "failed")])
        self.assertNotIn("secret", json.dumps(answer))
        self.assertNotIn("hidden", json.dumps(answer))

    def test_read_bounds_and_tokens(self):
        work = str(self.work)
        lines = [meta(ONE, work)]
        for index in range(8):
            lines += [event("task_started", turn_id="t%d" % index), event("user_message", message="q%d" % index),
                      event("agent_message", message=("%d" % index) * (100 << 10)), event("task_complete")]
        lines += [event("task_started", turn_id="big"), event("user_message", message="big"),
                  event("agent_message", message="é" * (100 << 10)), event("task_complete")]
        path = self.write_log(ONE, lines)
        answer = server.read_conversation(self.home, ONE)
        self.assertTrue(answer["truncated"])
        self.assertNotEqual(answer["turns"][0]["id"], "t0")
        self.assertLessEqual(len(json.dumps(answer["turns"], ensure_ascii=False).encode()), server.HISTORY_LIMIT)
        last = answer["turns"][-1]
        self.assertTrue(last["truncated"])
        self.assertLessEqual(len(last["text"].encode()), server.REPLY_LIMIT)
        self.assertTrue(set(answer["token"]) <= set("0123456789abcdefABCDEF._:-") and len(answer["token"]) <= 256)
        self.assertEqual(server.read_conversation(self.home, ONE, answer["token"]), {"unchanged": True, "token": answer["token"]})
        with open(path, "a") as stream:
            stream.write(json.dumps(event("task_started", turn_id="more")) + "\n")
            stream.write(json.dumps(event("user_message", message="more")) + "\n")
        again = server.read_conversation(self.home, ONE, answer["token"])
        self.assertFalse(again["unchanged"])
        self.assertNotEqual(again["token"], answer["token"])
        self.assertEqual((again["turns"][-1]["prompt"], again["turns"][-1]["status"], again["running"]), ("more", "running", True))

    def test_an_abandoned_turn_is_interrupted(self):
        self.write_log(ONE, [meta(ONE, str(self.work)), event("task_started", turn_id="t1"), event("user_message", message="hi")],
                       mtime=time.time() - 3600)
        answer = server.read_conversation(self.home, ONE)
        self.assertEqual((answer["turns"][0]["status"], answer["running"]), ("interrupted", False))

    def test_read_refuses_unknown_ids(self):
        with self.assertRaises(server.Refused):
            server.read_conversation(self.home, "../../etc")
        with self.assertRaises(server.Refused):
            server.read_conversation(self.home, ONE)
        self.assertEqual(server.SERVERS, {})  # Reading never starts Codex.

    # -- continuing

    def use_fake(self, idle=None):
        fake = self.home / "fake_app_server.py"
        fake.write_text(FAKE_APP_SERVER)
        original = server.codex_command
        server.codex_command = lambda: [sys.executable, "-I", str(fake)]
        self.addCleanup(setattr, server, "codex_command", original)

    def fake_messages(self):
        path = self.home / ".codex" / "fake-server.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_send_resumes_asks_approval_and_answers(self):
        self.use_fake()
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, work), event("task_started", turn_id="t1"), event("user_message", message="hi"),
                             event("task_complete")])
        answer = server.send(self.home, {"id": ONE, "text": "clean up", "request_id": "r1"})
        self.assertEqual(answer["id"], ONE)
        self.assertEqual(answer["turns"][-1]["prompt"], "clean up")
        self.assertTrue(answer["running"])
        methods = [m.get("method") for m in self.fake_messages()]
        self.assertEqual(methods[:4], ["initialize", "initialized", "thread/resume", "turn/start"])
        start = self.fake_messages()[3]["params"]
        self.assertEqual(start["input"], [{"type": "text", "text": "clean up", "text_elements": []}])

        def asked():
            turn = server.read_conversation(self.home, ONE)["turns"][-1]
            return turn["approval"]
        approval = wait_for(asked)
        self.assertEqual((approval["tool"], approval["input"]), ("shell", {"command": "rm -rf build", "cwd": "/work", "reason": "clean up"}))
        # The same request again starts nothing new.
        server.send(self.home, {"id": ONE, "text": "clean up", "request_id": "r1"})
        self.assertEqual([m.get("method") for m in self.fake_messages()].count("turn/start"), 1)

        answer = server.respond(self.home, {"id": ONE, "approval": approval["id"], "allow": True})
        self.assertIsNone(answer["turns"][-1]["approval"])
        with self.assertRaises(server.Refused):
            server.respond(self.home, {"id": ONE, "approval": approval["id"], "allow": True})
        decision = wait_for(lambda: [m for m in self.fake_messages() if m.get("id") == 900 and "result" in m])
        self.assertEqual(decision[0]["result"], {"decision": "accept"})

        def finished():
            answer = server.read_conversation(self.home, ONE)
            return answer if not answer["running"] else None
        answer = wait_for(finished)
        turn = answer["turns"][-1]
        self.assertEqual((turn["prompt"], turn["text"], turn["status"]), ("clean up", "done", "completed"))
        self.assertEqual([(t["name"], t["status"]) for t in turn["tools"]], [("shell", "completed")])

    def test_new_conversation_refusal_stop_and_idle_stop(self):
        self.use_fake()
        work = str(self.work)
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": "", "workspace": work, "source": "desktop", "text": "hi"})
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": "", "workspace": work + "/missing", "text": "hi"})
        answer = server.send(self.home, {"id": "", "workspace": work, "source": "cli", "text": "start", "request_id": "r2"})
        self.assertEqual((answer["id"], answer["source"], answer["workspace"]), (NEW, "cli", work))
        self.assertEqual(self.listed(work)[NEW]["source"], "cli")
        wait_for(lambda: server.read_conversation(self.home, NEW)["turns"][-1]["approval"])
        # Waiting for an approval keeps Codex running, however idle.
        live = server.SERVERS[str(self.home)]
        server.sweep(time.monotonic() + server.IDLE_SECONDS + 1)
        self.assertIs(server.SERVERS.get(str(self.home)), live)

        answer = server.stop(self.home, {"id": NEW, "request_id": "s1"})
        interrupt = [m for m in self.fake_messages() if m.get("method") == "turn/interrupt"]
        self.assertEqual(interrupt[0]["params"]["threadId"], NEW)
        answer = wait_for(lambda: (lambda a: a if not a["running"] else None)(server.read_conversation(self.home, NEW)))
        self.assertEqual(answer["turns"][-1]["status"], "stopped")

        server.sweep(time.monotonic() + server.IDLE_SECONDS + 1)
        self.assertNotIn(str(self.home), server.SERVERS)
        wait_for(lambda: any(m.get("exited") for m in self.fake_messages()))

    def test_desktop_permission_diagnostic_does_not_change_files(self):
        directory = self.home / ".codex"
        self.write_log(ONE, [meta(ONE, str(self.work), source="vscode", originator="Codex Desktop")])
        for mode, notice in ((0o775, server.SOCKET_PERMISSIONS), (0o755, server.OFFLINE)):
            directory.chmod(mode)
            self.assertEqual(server.read_conversation(self.home, ONE)["notice"], notice)
            with self.assertRaises(server.Refused) as refused:
                server.send(self.home, {"id": ONE, "text": "more"})
            self.assertEqual(str(refused.exception), notice)
            self.assertEqual(directory.stat().st_mode & 0o777, mode)

    def test_offline_desktop_and_busy_conversations_are_not_sent_to(self):
        self.use_fake()
        work = str(self.work)
        self.write_log(ONE, [meta(ONE, work, source="vscode", originator="Codex Desktop"), event("user_message", message="hi")])
        self.write_log(TWO, [meta(TWO, work), event("task_started", turn_id="t"), event("user_message", message="busy")])
        for ident in (ONE, TWO):
            with self.assertRaises(server.Refused):
                server.send(self.home, {"id": ident, "text": "more"})
        with self.assertRaises(server.Refused):
            server.stop(self.home, {"id": TWO})
        self.assertEqual(server.SERVERS, {})

    def test_progress_and_answers_do_not_mix(self):
        self.write_log(ONE, [
            meta(ONE, str(self.work), source="vscode", originator="Codex Desktop"),
            event("task_started", turn_id="old"), event("user_message", message="build"),
            event("agent_message", message="checking"),
            item("message", role="assistant", phase="commentary", content=[{"type": "output_text", "text": "checking"}]),
            event("task_complete", last_agent_message="done"),
            event("task_started", turn_id="new"),
            event("item_completed", item={"type": "AgentMessage", "phase": "commentary", "text": "progress"}),
            event("item_completed", item={"type": "AgentMessage", "phase": "partial_answer", "text": "A"}),
            event("item_completed", item={"type": "AgentMessage", "phase": "final_answer", "text": "B"}),
            event("task_complete", last_agent_message="B"),
        ])
        answer = server.read_conversation(self.home, ONE)
        self.assertTrue(answer["notice"])
        self.assertFalse(answer["can_stop"])
        self.assertEqual([(t["progress"], t["text"]) for t in answer["turns"]], [("checking", "done"), ("progress", "A\n\nB")])
        self.assertEqual(server.SERVERS, {})

    def desktop(self):
        # Use the actual JSON-RPC adapter, replacing only the desktop socket.
        fake = self.home / "desktop.py"
        script = FAKE_APP_SERVER.replace('originator": "cage_mobile"', 'originator": "Codex Desktop"')
        script = script.replace('"userAgent": "fake"', '"userAgent": "fake", "codexHome": home')
        script = script.replace('    elif method == "thread/resume":', '''
    elif method == "thread/read":
        out({"id": ident, "result": {"thread": {"id": params["threadId"], "status": {"type": "idle"}}}})
    elif method == "thread/resume":''')
        fake.write_text(script)
        original = server.__file__
        self.addCleanup(setattr, server, "__file__", original)
        server.__file__ = str(self.home / "server.py")
        fake.rename(self.home / "desktop-cli.py")
        client = server.AppServer(self.home, desktop=True)
        client.start()
        server.SERVERS[server.server_key(self.home, "desktop")] = client
        return client

    def test_desktop_live_progress_approval_and_reconnect(self):
        self.write_log(ONE, [meta(ONE, str(self.work), source="vscode", originator="Codex Desktop"),
                             event("user_message", message="hi"), event("task_complete")])
        offline = server.read_conversation(self.home, ONE)
        desktop = self.desktop()
        online = server.read_conversation(self.home, ONE, offline["token"])
        self.assertFalse(online["notice"])
        answer = server.send(self.home, {"id": ONE, "text": "check", "request_id": "retry"})
        self.assertTrue(answer["can_stop"])
        turn = wait_for(lambda: desktop.active_turn(ONE))
        info = {"threadId": ONE, "turnId": turn}
        desktop.notification("item/started", dict(info, item={"id": "p", "type": "agentMessage", "phase": "commentary"}))
        desktop.notification("item/agentMessage/delta", dict(info, itemId="p", delta="准备"))
        desktop.notification("item/agentMessage/delta", dict(info, itemId="p", delta="好了"))
        desktop.notification("item/started", dict(info, item={"id": "a", "type": "agentMessage", "phase": "final_answer"}))
        desktop.notification("item/agentMessage/delta", dict(info, itemId="a", delta="re"))
        desktop.notification("item/completed", dict(info, item={"id": "a", "type": "agentMessage", "text": "reply"}))
        desktop.notification("item/completed", dict(info, item={"id": "r", "type": "reasoning", "text": "hidden"}))
        desktop.notification("item/agentMessage/delta", dict(info, itemId="missing", delta="bad suffix"))
        live = server.read_conversation(self.home, ONE, answer["token"])
        self.assertEqual((live["turns"][-1]["progress"], live["turns"][-1]["text"]), ("准备好了", "reply"))
        self.assertTrue(live["running"])
        self.assertNotIn("hidden", json.dumps(live))
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": ONE, "text": "new"})
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": ONE, "text": "different", "request_id": "retry"})
        approval = wait_for(lambda: server.read_conversation(self.home, ONE)["turns"][-1]["approval"])
        server.respond(self.home, {"id": ONE, "approval": approval["id"], "allow": True})
        wait_for(lambda: not server.read_conversation(self.home, ONE)["running"])
        desktop.stop()
        self.assertTrue(server.read_conversation(self.home, ONE)["notice"])
        self.assertNotIn(str(self.home), server.SERVERS)

    def test_desktop_start_retry_stop(self):
        desktop = self.desktop()
        params = {"id": "", "source": "desktop", "text": "one", "request_id": "create", "workspace": str(self.work)}
        answer = server.send(self.home, params)
        self.assertEqual((answer["id"], answer["source"]), (NEW, "desktop"))
        self.assertEqual(server.send(self.home, params)["id"], NEW)
        self.assertEqual(sum(m.get("method") == "turn/start" for m in self.fake_messages()), 1)
        wait_for(lambda: desktop.live(NEW)["approval"])
        server.stop(self.home, {"id": NEW})
        wait_for(lambda: not server.read_conversation(self.home, NEW)["running"])
        self.assertEqual(server.read_conversation(self.home, NEW)["turns"][-1]["status"], "stopped")
        self.assertTrue(desktop.alive())

    def test_desktop_active_elsewhere_and_archived_are_not_resumed(self):
        self.write_log(ONE, [meta(ONE, str(self.work), source="vscode", originator="Codex Desktop")])
        self.write_log(TWO, [meta(TWO, str(self.work))], folder="archived_sessions")
        desktop = self.desktop()
        calls = []
        def busy(method, params, **kwargs):
            calls.append(method)
            return {"thread": {"status": {"type": "active"}}}
        desktop.request = busy
        for thread in (ONE, TWO):
            with self.assertRaises(server.Refused):
                server.send(self.home, {"id": thread, "text": "more"})
        self.assertEqual(calls, ["thread/read"])

    def test_account_switch_preserves_incremental_cache_and_prunes_only_local_logs(self):
        first = self.write_log(ONE, [meta(ONE, str(self.work)), event("user_message", message="first")])
        self.listed(str(self.work))
        cached = server.SUMMARIES[str(first)]
        original, self.home = self.home, self.home / "other #1?"
        second = self.write_log(ONE, [meta(ONE, str(self.work)), event("user_message", message="second")])
        self.write_threads([(ONE, "", "vscode", "user", "Codex Desktop", str(self.work), "second", "Other", 0, 100, None)])
        self.assertEqual(self.listed(str(self.work))[ONE]["title"], "Other")
        self.assertIs(server.SUMMARIES[str(first)], cached)
        second.unlink()
        self.assertFalse(self.listed(str(self.work)))
        self.assertNotIn(str(second), server.SUMMARIES)
        self.home = original
        self.assertEqual(self.listed(str(self.work))[ONE]["title"], "first")
        self.assertIs(server.SUMMARIES[str(first)], cached)

    def test_desktop_retry_after_disconnect_never_creates_a_second_thread(self):
        desktop = self.desktop()
        args = {"id": "", "text": "go", "request_id": "repeat", "source": "desktop", "workspace": str(self.work)}
        server.send(self.home, args)
        wait_for(lambda: desktop.live(NEW)["approval"])
        desktop.stop()
        self.assertEqual(server.send(self.home, args)["id"], NEW)
        with self.assertRaises(server.Refused):
            server.send(self.home, dict(args, source="cli"))
        self.assertEqual(sum(m.get("method") == "turn/start" for m in self.fake_messages()), 1)
        self.assertNotIn(str(self.home), server.SERVERS)

    def test_new_conversation_needs_an_explicit_source(self):
        self.use_fake()
        with self.assertRaisesRegex(server.Refused, "会话来源"):
            server.send(self.home, {"workspace": str(self.work), "text": "go"})
        self.assertEqual(self.fake_messages(), [])

    def test_send_passthrough_model_effort_and_policies(self):
        desktop = self.desktop()
        answer = server.send(self.home, {
            "id": "", "source": "desktop", "workspace": str(self.work), "text": "check",
            "model": "gpt-6.3-astra", "effort": "high",
            "approval_policy": "on-request", "sandbox": "read-only",
        })
        self.assertEqual(answer["id"], NEW)
        msgs = self.fake_messages()
        th = next(m["params"] for m in msgs if m.get("method") == "thread/start")
        tn = next(m["params"] for m in msgs if m.get("method") == "turn/start")
        self.assertEqual(th["model"], "gpt-6.3-astra")
        self.assertEqual(th["approvalPolicy"], "on-request")
        self.assertEqual(th["sandbox"], "read-only")
        self.assertEqual(tn["model"], "gpt-6.3-astra")
        self.assertEqual(tn["effort"], "high")
        self.assertEqual(tn["approvalPolicy"], "on-request")
        self.assertEqual(tn["sandboxPolicy"], {"type": "readOnly"})
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": "", "source": "desktop", "workspace": str(self.work), "text": "x", "sandbox": "bad"})
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": "", "source": "desktop", "workspace": str(self.work), "text": "x", "approval_policy": "bad"})
        with self.assertRaises(server.Refused):
            server.send(self.home, {"id": "", "source": "desktop", "workspace": str(self.work), "text": "x", "model": "-flag"})
        desktop.stop()

    def test_history_byte_limit_keeps_latest_and_counts_multibyte_text(self):
        turns = [{"text": "中文" * 100}, {"text": "reply"}, {"text": "检查进度"}]
        self.addCleanup(setattr, server, "HISTORY_LIMIT", server.HISTORY_LIMIT)
        server.HISTORY_LIMIT = len(json.dumps(turns[1:], ensure_ascii=False).encode())
        self.assertEqual(server.bounded(turns), (turns[1:], True))
        server.HISTORY_LIMIT -= 1
        self.assertEqual(server.bounded(turns), (turns[2:], True))
        server.HISTORY_LIMIT = 1
        self.assertEqual(server.bounded(turns[2:]), (turns[2:], False))
        self.assertEqual(server.bounded([]), ([], False))

    def test_stdio_protocol(self):
        self.write_log(ONE, [meta(ONE, str(self.work)), event("user_message", message="hello")])
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "conversations_list",
                                                                           "arguments": {"account": account(self.home), "workspaces": [str(self.work)]}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "conversation_read",
                                                                           "arguments": {"account": account(self.home), "id": ONE}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "conversation_read",
                                                                           "arguments": {"account": account(self.home), "id": "nope"}}},
        ]
        run = subprocess.run([sys.executable, "-I", "-B", str(SERVER)], input="".join(json.dumps(r) + "\n" for r in requests).encode(),
                             capture_output=True, check=True, timeout=60)
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]],
                         ["conversations_list", "conversation_read", "conversation_send", "conversation_stop", "conversation_respond"])
        self.assertEqual(replies[2]["result"]["structuredContent"]["conversations"][0]["id"], ONE)
        self.assertEqual(replies[3]["result"]["structuredContent"]["turns"][0]["prompt"], "hello")
        self.assertTrue(replies[4]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Codex conversations for the desktop workbench and phone (the conversations role).

For one account's home at a time, it lists the Codex conversations of a
project, shows one as a chat, and continues a terminal or desktop conversation:

  ~/.codex/sessions/**/rollout-*.jsonl(.zst)   the conversation logs Codex
  ~/.codex/archived_sessions/...               writes, live and archived
  ~/.codex/state_*.sqlite (threads)            Codex's own list of them: the
                                               name, folder and origin

  conversations_list      the conversations of some project folders
  conversation_read       one conversation as turns: what was asked, the
                          answer, the tools used (a one-line summary each,
                          never their output) and how the turn ended
  conversation_send,      continue a conversation, or start one, through
  conversation_stop,      Codex's own app-server (JSON-RPC over stdio):
  conversation_respond    thread/start, thread/resume, turn/start,
                          turn/interrupt, and the approvals it asks for

Desktop conversations use a separate client of the window's own server
over a per-home Unix socket. Reading never starts a Codex server. When
the window is offline history is still readable. Terminal conversations
use a private stdio server launched on demand.

Called by Cage only, one JSON-RPC message per line on stdin and stdout.
"""

import hashlib
import io
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from pathlib import Path

VERSION = "0.2.3"
DESKTOP_NAME = "cage_mobile_desktop"
OFFLINE = "未连接到这个账号的 Codex 桌面版。请打开该账号的窗口，若已打开请完全退出后重新启动。"
SOCKET_PERMISSIONS = ("Codex 桌面通信未启动：.codex 目录允许同组或其他用户写入。请完全退出并重新启动桌面版。"
                      "若仍未恢复，请检查该账号的目录所有权和写权限。")
# Codex's program: the one the Codex app installs, else one on the PATH.
CODEX_PROGRAMS = ("/usr/lib/chatgpt/resources/codex",)
# How this adapter introduces itself to the app-server; Codex records it as
# the originator of the conversations it starts.
CLIENT_NAME = "cage_mobile"
CLIENT_TITLE = "Cage"

LOG_FOLDERS = ("sessions", "archived_sessions")
CONVERSATION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# What Cage accepts as an id or a token.
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

# Bounds of what the phone gets (Cage bounds it again).
PROMPT_LIMIT = 32 << 10
REPLY_LIMIT = 128 << 10
DETAIL_LIMIT = 2000
TOOLS_PER_TURN = 200
HISTORY_LIMIT = 440 << 10
TITLE_LIMIT = 120
LIST_LIMIT = 500
# A turn whose log has not been written for this long has stopped, even
# though its end was never written (Codex was closed while it answered).
RUNNING_STALE = 15 * 60
# The app-server stops after this long without a turn or a call, and after
# this long without a call even when a turn waits for an approval.
IDLE_SECONDS = 300
UNUSED_SECONDS = 3600
JANITOR_SECONDS = 15
REQUEST_SECONDS = 25
# Transcripts kept parsed in memory, the ones read last.
TRANSCRIPTS_KEPT = 8
# Bytes compared to tell that a log was rewritten rather than appended to.
SIGNATURE_BYTES = 256

ACCOUNT_PROPERTY = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "home": {"type": "string"}, "default": {"type": "boolean"}},
}
TOOLS = [
    {"name": "conversations_list",
     "description": "Lists the Codex conversations of one account whose folder is one of the given project folders or inside one, newest first.",
     "inputSchema": {"type": "object", "required": ["account", "workspaces"],
                     "properties": {"account": ACCOUNT_PROPERTY, "workspaces": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "conversation_read",
     "description": "Reads one Codex conversation as turns: the request, the answer, a one-line summary of each tool used and how the turn ended.",
     "inputSchema": {"type": "object", "required": ["account", "id"],
                     "properties": {"account": ACCOUNT_PROPERTY, "id": {"type": "string"}, "known": {"type": "string"}}}},
    {"name": "conversation_send",
     "description": "Gives a message to a Codex desktop or terminal conversation, or starts one in a project folder, and answers the conversation as it is now.",
     "inputSchema": {"type": "object", "required": ["account", "id", "text"],
                     "properties": {"account": ACCOUNT_PROPERTY, "id": {"type": "string"}, "workspace": {"type": "string"},
                                    "source": {"type": "string"}, "text": {"type": "string"}, "request_id": {"type": "string"},
                                    "model": {"type": "string", "minLength": 1, "maxLength": 128},
                                    "effort": {"type": "string", "minLength": 1, "maxLength": 64},
                                    "approval_policy": {"type": "string", "enum": ["untrusted", "on-request", "never"]},
                                    "sandbox": {"type": "string", "enum": ["read-only", "workspace-write", "danger-full-access"]}}}},
    {"name": "conversation_stop",
     "description": "Stops the current turn of a connected desktop or terminal conversation.",
     "inputSchema": {"type": "object", "required": ["account", "id"],
                     "properties": {"account": ACCOUNT_PROPERTY, "id": {"type": "string"}, "request_id": {"type": "string"}}}},
    {"name": "conversation_respond",
     "description": "Allows or refuses what a Codex conversation asked permission for.",
     "inputSchema": {"type": "object", "required": ["account", "id", "approval", "allow"],
                     "properties": {"account": ACCOUNT_PROPERTY, "id": {"type": "string"}, "approval": {"type": "string"},
                                    "allow": {"type": "boolean"}}}},
]


class Refused(Exception):
    """A call that cannot be answered, with the reason for the user."""


# ---------------------------------------------------------------------------
# Small helpers


def codex_dir(home):
    return home / ".codex"


def folder_of(value):
    return os.path.normpath(value) if isinstance(value, str) and value.startswith("/") else ""


def within(folder, folders):
    return any(folder == f or folder.startswith(f.rstrip("/") + "/") for f in folders)


def clip(value, limit):
    """value cut to at most limit bytes of UTF-8, and whether it was cut."""
    if not isinstance(value, str):
        return "", False
    data = value.encode("utf-8", "replace")
    if len(data) <= limit:
        return value, False
    return data[:limit].decode("utf-8", "ignore"), True


def one_line(value, limit=400):
    """A text as one line: its first line, and how many more there are."""
    if not isinstance(value, str):
        return ""
    lines = [line for line in value.strip().splitlines() if line.strip()]
    if not lines:
        return ""
    first = " ".join(lines[0].split())
    if len(lines) > 1:
        first += " …（另 %d 行）" % (len(lines) - 1)
    return first if len(first) <= limit else first[:limit - 1] + "…"


def title_of(value):
    if not isinstance(value, str):
        return ""
    title = " ".join(value.split())
    title = "".join(ch for ch in title if ch.isprintable())
    return title if len(title) <= TITLE_LIMIT else title[:TITLE_LIMIT - 1] + "…"


def get(item, *names):
    """The first of the fields present: Codex writes snake_case in its logs
    and camelCase in the app-server's messages."""
    for name in names:
        if isinstance(item, dict) and item.get(name) is not None:
            return item[name]
    return None


# ---------------------------------------------------------------------------
# Logs


def all_logs(home):
    """Every conversation log of the account, newest first:
    (path, size, mtime_ns, archived)."""
    found = []
    for folder in LOG_FOLDERS:
        try:
            for dirpath, dirnames, filenames in os.walk(codex_dir(home) / folder):
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]
                for name in filenames:
                    if name.startswith("rollout-") and name.endswith((".jsonl", ".jsonl.zst")):
                        path = Path(dirpath) / name
                        try:
                            status = path.stat()
                        except OSError:
                            continue
                        found.append((path, status.st_size, status.st_mtime_ns, folder == "archived_sessions"))
        except OSError:
            continue
    found.sort(key=lambda item: item[2], reverse=True)
    return found


def log_conversation(path):
    """The conversation a log's name says it holds: rollout-<time>-<id>.jsonl."""
    name = path.name[:-len(".zst")] if path.name.endswith(".zst") else path.name
    ident = name[:-len(".jsonl")][-36:]
    return ident if CONVERSATION_ID.match(ident) else ""


def open_log(path):
    """The log's bytes as a stream, unpacked when Codex packed it; None when
    it cannot be read. The caller closes it."""
    if not path.name.endswith(".zst"):
        try:
            return open(path, "rb")
        except OSError:
            return None
    program = shutil.which("zstd")
    if not program:
        return None
    try:
        run = subprocess.run([program, "-dcq", "--", str(path)], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return io.BytesIO(run.stdout) if run.returncode == 0 else None


def signature(path):
    if path.name.endswith(".zst"):
        return ""
    try:
        with open(path, "rb") as stream:
            return stream.read(SIGNATURE_BYTES).hex()
    except OSError:
        return ""


def read_lines(path, offset, handle):
    """Calls handle(line) for each whole line after offset; answers the
    offset after the last whole line, None when the log cannot be read."""
    stream = open_log(path)
    if stream is None:
        return None
    position, pending = offset, b""
    try:
        stream.seek(offset)
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            pending += chunk
            *whole, pending = pending.split(b"\n")
            for raw in whole:
                position += len(raw) + 1
                if raw.strip():
                    handle(raw)
    except OSError:
        return None
    finally:
        stream.close()
    if pending.strip() and path.name.endswith(".zst"):
        handle(pending)  # A packed log is whole; its last line may lack the newline.
        position += len(pending)
    return position


def parse(raw):
    try:
        line = json.loads(raw)
    except ValueError:
        return None
    return line if isinstance(line, dict) else None


class Incremental:
    """A log read once, then again only from where it grew."""

    def __init__(self):
        self.offset, self.size, self.mtime, self.sign = 0, -1, -1, ""

    def refresh(self, path, size, mtime):
        if size == self.size and mtime == self.mtime:
            return True
        packed = path.name.endswith(".zst")
        if packed or size < self.offset or (self.offset and signature(path) != self.sign):
            self.reset()
        end = read_lines(path, self.offset, self.take)
        if end is None:
            return False
        if not self.offset:
            self.sign = signature(path)
        self.offset, self.size, self.mtime = end, size, mtime
        return True

    def reset(self):
        self.__init__()

    def take(self, raw):
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Where a conversation comes from


def source_value(value):
    """Codex's SessionSource, from a log (a string or an object) or the
    threads table (a string, an object written as JSON)."""
    if isinstance(value, str) and value.startswith("{"):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def is_subtask(source, thread_source):
    """A conversation Codex started by itself: a sub-agent, a review, a
    compaction; never the user's."""
    if isinstance(source, dict) and any(key in source for key in ("subagent", "subAgent", "sub_agent")):
        return True
    return thread_source not in (None, "", "user")


def source_kind(source, originator):
    """cli or desktop.

    The desktop app records source "vscode" (its app-server's) and
    originator "Codex Desktop"; the terminal program records "cli", and
    `codex exec` "exec". Conversations this adapter starts are the
    terminal's: their originator is CLIENT_NAME."""
    origin = originator.lower() if isinstance(originator, str) else ""
    if origin == CLIENT_NAME:
        return "cli"
    if "desktop" in origin:
        return "desktop"
    if source == "vscode" and not origin:
        return "desktop"
    return "cli"


def thread_rows(home, ident=None):
    """Codex's own list of conversations: {id: row}."""
    rows = {}
    for path in sorted(codex_dir(home).glob("state_*.sqlite"), reverse=True):
        try:
            database = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                database.row_factory = sqlite3.Row
                # Project lists poll across accounts. Skip large columns such
                # as instructions and keep only metadata this adapter reads.
                available = {r["name"] for r in database.execute("pragma table_info(threads)")}
                fields = ("id", "source", "thread_source", "originator", "cwd", "name", "title", "first_user_message",
                          "preview", "archived", "updated_at", "updated_at_ms")
                if "id" not in available:
                    continue
                query = "select " + ",".join(k for k in fields if k in available) + " from threads"
                if ident:
                    query += " where id = ?"
                for row in database.execute(query, (ident,) if ident else ()):
                    row = dict(row)
                    if isinstance(row.get("id"), str) and row["id"] not in rows:
                        rows[row["id"]] = row
            finally:
                database.close()
        except sqlite3.Error:
            continue
        if rows:
            break
    return rows


def thread_row(home, conversation):
    return thread_rows(home, conversation).get(conversation) or {}


def row_title(row):
    for key in ("name", "title", "first_user_message", "preview"):
        title = title_of(row.get(key))
        if title:
            return title
    return ""


# ---------------------------------------------------------------------------
# What a user wrote, as opposed to what Codex put in front of it

INJECTED = ("<environment_context>", "<user_instructions>", "# AGENTS.md instructions", "<INSTRUCTIONS>",
            "<user_shell_command>", "<turn_aborted>", "<subagent_notification>")


def user_text(content):
    """The words of a user message: a string, or a list of parts."""
    if isinstance(content, str):
        return content.strip()
    parts = []
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("type", "")).lower()
        if kind in ("text", "input_text") and isinstance(part.get("text"), str):
            parts.append(part["text"])
        elif "image" in kind:
            parts.append("[图片]")
        elif kind in ("skill", "mention") and isinstance(part.get("name"), str):
            parts.append("$" + part["name"])
    return "\n".join(p for p in parts if p).strip()


def injected(text):
    return text.lstrip().startswith(INJECTED)


def agent_text(item):
    text = get(item, "text")
    if isinstance(text, str):
        return text
    parts = []
    for part in get(item, "content") or []:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            parts.append(part["text"])
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Tools, as one line each

SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+)$", re.M)
EXIT_CODE = re.compile(r"(?:Exit code|exited with code|exit_code)[:=]?\s*(-?\d+)", re.I)


def command_text(command):
    if isinstance(command, list):
        words = [str(part) for part in command]
        if len(words) >= 3 and os.path.basename(words[0]) in SHELLS and words[1] in ("-lc", "-c", "-l", "-ic"):
            return words[2]
        return shlex.join(words)
    return command if isinstance(command, str) else ""


def patch_detail(files):
    files = [f for f in files if isinstance(f, str) and f]
    detail = "修改 %d 个文件" % len(files)
    if files:
        detail += "：" + "、".join(files[:20]) + ("…" if len(files) > 20 else "")
    return detail


def patch_files(patch):
    return [match.group(2).strip() for match in PATCH_FILE.finditer(patch if isinstance(patch, str) else "")]


def arguments_of(value):
    if isinstance(value, str):
        try:
            data = json.loads(value)
        except ValueError:
            return value
        return data
    return value


def compact(value, limit=300):
    if value in (None, "", {}, []):
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return one_line(text, limit)


def describe_call(name, arguments):
    """(name, detail) of a function call the model made."""
    args = arguments_of(arguments)
    args_dict = args if isinstance(args, dict) else {}
    if name in ("shell", "container.exec", "local_shell", "shell_command", "exec_command", "unified_exec"):
        command = get(args_dict, "command", "cmd")
        words = command if isinstance(command, list) else None
        if words and words[0] == "apply_patch":
            return "apply_patch", patch_detail(patch_files(words[1] if len(words) > 1 else ""))
        text = command_text(command)
        if text.lstrip().startswith("apply_patch"):
            return "apply_patch", patch_detail(patch_files(text))
        return "shell", one_line(text)
    if name == "apply_patch":
        patch = get(args_dict, "input", "patch") if args_dict else args
        return "apply_patch", patch_detail(patch_files(patch))
    if name == "write_stdin":
        return "write_stdin", "向终端输入"
    if name == "update_plan":
        steps = args_dict.get("plan")
        return "update_plan", "更新计划（%d 步）" % len(steps) if isinstance(steps, list) else "更新计划"
    if name == "view_image":
        return "view_image", one_line(str(args_dict.get("path", "")))
    if name in ("web_search", "search"):
        return "web_search", one_line(str(args_dict.get("query", "")))
    return name or "tool", compact(args)


def output_failed(output):
    """Whether a tool's output says it failed. The output itself is never
    passed on."""
    if isinstance(output, dict):
        if output.get("success") is False:
            return True
        output = output.get("content") if isinstance(output.get("content"), str) else ""
    if not isinstance(output, str):
        return False
    head = output[:4096]
    data = arguments_of(head) if head.lstrip().startswith("{") else None
    if isinstance(data, dict):
        meta = data.get("metadata")
        code = meta.get("exit_code") if isinstance(meta, dict) else None
        if isinstance(code, int):
            return code != 0
    match = EXIT_CODE.search(head[:400])
    if match:
        return int(match.group(1)) != 0
    lowered = head[:400].lower()
    return lowered.startswith(("apply_patch verification failed", "failed to apply patch", "error:")) or \
        "rejected by user" in lowered or "aborted by user" in lowered


def item_status(item):
    status = str(get(item, "status") or "").lower()
    code = get(item, "exit_code", "exitCode")
    if status in ("failed", "declined", "error") or (isinstance(code, int) and code != 0) or get(item, "success") is False:
        return "failed"
    if status in ("inprogress", "in_progress", "pending", "running"):
        return "called"
    return "completed"


def describe_item(item):
    """(name, detail) of a tool item of the newer logs, None for an item
    that is not a tool."""
    kind = str(item.get("type", ""))
    kind = kind[:1].lower() + kind[1:]
    if kind in ("commandExecution", "command_execution"):
        text = command_text(get(item, "command"))
        return "shell", one_line(text)
    if kind in ("fileChange", "file_change"):
        changes = get(item, "changes")
        if isinstance(changes, dict):
            files = list(changes)
        else:
            files = [get(c, "path") for c in changes or [] if isinstance(c, dict)]
        return "apply_patch", patch_detail(files)
    if kind in ("mcpToolCall", "mcp_tool_call"):
        server, tool = get(item, "server") or "", get(item, "tool") or ""
        return "%s.%s" % (server, tool) if server else tool or "mcp", compact(get(item, "arguments"))
    if kind in ("dynamicToolCall", "dynamic_tool_call"):
        return get(item, "tool") or "tool", compact(get(item, "arguments"))
    if kind in ("webSearch", "web_search"):
        action = get(item, "action") or {}
        return "web_search", one_line(str(get(item, "query") or get(action, "query", "url") or ""))
    if kind in ("collabAgentToolCall", "collab_agent_tool_call"):
        return "subagent", one_line(str(get(item, "prompt") or get(item, "tool") or ""))
    if kind in ("imageView", "image_view"):
        return "view_image", one_line(str(get(item, "path") or ""))
    if kind in ("imageGeneration", "image_generation"):
        return "image_generation", one_line(str(get(item, "revised_prompt", "revisedPrompt") or ""))
    return None


# ---------------------------------------------------------------------------
# A conversation's turns


class Transcript(Incremental):
    """A log parsed into turns, line by line.

    Codex has written two kinds of log. The older one has event_msg lines
    for what was asked and answered (user_message, agent_message) and
    response_item lines for the tools. The newer one ("paginated") writes
    each finished item as event_msg item_completed (UserMessage,
    AgentMessage, CommandExecution, FileChange, ...). Both are collected,
    and for each turn the newer kind wins when it has any."""

    def __init__(self):
        super().__init__()
        self.turns, self.current, self.calls, self.items = [], None, {}, {}
        self.meta, self.tasks, self.count = {}, False, 0

    def new_turn(self, ident="", status="completed"):
        self.count += 1
        turn = {"id": ident or "turn-%d" % self.count, "prompts": {"event": [], "item": []},
                "texts": {"event": [], "item": [], "response": []}, "entries": [], "status": status, "error": "",
                "last_message": "", "started": False}
        self.turns.append(turn)
        self.current = turn
        return turn

    def ensure_turn(self):
        if self.current is None:
            self.new_turn(status="running" if self.tasks else "completed")
        return self.current

    def has_output(self, turn):
        return bool(turn["entries"] or any(turn["texts"].values()))

    def user_message(self, text, kind):
        if not text or injected(text):
            return
        turn = self.current
        if turn is None or (turn["status"] != "running" and self.tasks) or \
                (turn["prompts"][kind] and self.has_output(turn)):
            if turn is not None and turn["status"] == "running":
                turn["status"] = "completed"  # A message given while it answered starts the next turn.
                base = turn["id"]
                turn = self.new_turn("%s.%d" % (base, self.count), "running")
            else:
                turn = self.new_turn(status="running" if self.tasks else "completed")
        turn["prompts"][kind].append(text)

    def add_tool(self, key, name, detail, status, kind):
        turn = self.ensure_turn()
        if key and key in self.calls:
            entry = self.calls[key]
            entry["tool"].update(name=name, detail=detail)
            if status != "called" or entry["tool"]["status"] == "called":
                entry["tool"]["status"] = status
            return
        entry = {"kind": kind, "tool": {"id": key or "tool-%d" % (len(turn["entries"]) + 1), "name": name,
                                        "detail": detail, "status": status}}
        turn["entries"].append(entry)
        if key:
            self.calls[key] = entry

    def finish_tool(self, key, failed):
        entry = self.calls.get(key)
        if entry:
            entry["tool"]["status"] = "failed" if failed else "completed"

    def note_compaction(self):
        last = self.current["entries"][-1:] if self.current else []
        if last and last[0]["tool"]["name"] == "compaction":
            return  # Codex notes one compaction twice: compacted and context_compacted.
        if self.current is None or (self.tasks and self.current["status"] != "running"):
            self.new_turn()  # /compact between turns: a row of its own.
        turn = self.current
        entries = turn["entries"]
        if entries and entries[-1]["tool"]["name"] == "compaction":
            return
        entries.append({"kind": "both", "tool": {"id": "compaction-%d" % (len(entries) + 1), "name": "compaction",
                                                 "detail": "上下文已压缩：之前的对话由 Codex 概括后继续", "status": "completed"}})

    def take(self, raw):
        line = parse(raw)
        if line is None:
            return
        kind, payload = line.get("type"), line.get("payload")
        if kind == "compacted":
            self.note_compaction()
            return
        if not isinstance(payload, dict):
            return
        if kind == "session_meta":
            if not self.meta:
                self.meta = {k: v for k, v in payload.items() if k not in ("base_instructions", "instructions")}
            return
        if kind == "event_msg":
            self.event(payload)
        elif kind == "response_item":
            self.response(payload)

    def event(self, payload):
        kind = payload.get("type")
        if kind == "task_started":
            self.tasks = True
            ident = str(payload.get("turn_id") or "")
            turn = self.current
            if turn is not None and not turn["started"] and not self.has_output(turn) and \
                    (turn["prompts"]["event"] or turn["prompts"]["item"]):
                # The message was written before the turn's start.
                turn.update(started=True, status="running", id=ident or turn["id"])
                return
            if turn is not None and turn["status"] == "running":
                turn["status"] = "interrupted"
            self.new_turn(ident, "running")["started"] = True
        elif kind == "task_complete":
            turn = self.ensure_turn()
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else error if isinstance(error, str) else ""
            if message:
                turn["error"] = message
            turn["status"] = "failed" if message else "completed"
            if isinstance(payload.get("last_agent_message"), str):
                turn["last_message"] = payload["last_agent_message"]
        elif kind == "turn_aborted":
            turn = self.ensure_turn()
            turn["status"] = "stopped" if payload.get("reason") == "interrupted" else "interrupted"
        elif kind == "error":
            turn = self.ensure_turn()
            if isinstance(payload.get("message"), str):
                turn["error"] = payload["message"]
            turn["status"] = "failed"
        elif kind == "user_message":
            self.user_message(user_text(payload.get("message")), "event")
        elif kind == "agent_message":
            if isinstance(payload.get("message"), str):
                self.ensure_turn()["texts"]["event"].append((payload.get("phase"), payload["message"]))
        elif kind == "context_compacted":
            self.note_compaction()
        elif kind == "exec_command_end":
            code = payload.get("exit_code")
            self.finish_tool(payload.get("call_id"), isinstance(code, int) and code != 0)
        elif kind == "patch_apply_end":
            self.finish_tool(payload.get("call_id"), payload.get("success") is False)
        elif kind == "mcp_tool_call_end":
            result = payload.get("result")
            self.finish_tool(payload.get("call_id"), isinstance(result, dict) and "Err" in result)
        elif kind in ("item_started", "item_completed"):
            item = payload.get("item")
            if isinstance(item, dict):
                self.item(item, kind == "item_completed")

    def item(self, item, done):
        kind = str(item.get("type", ""))
        kind = kind[:1].lower() + kind[1:]
        if kind in ("userMessage", "user_message"):
            if done:
                self.user_message(user_text(get(item, "content")), "item")
            return
        if kind in ("agentMessage", "agent_message"):
            if done:
                self.ensure_turn()["texts"]["item"].append((item.get("phase"), agent_text(item)))
            return
        if kind in ("contextCompaction", "context_compaction"):
            self.note_compaction()
            return
        described = describe_item(item)
        if described is None:
            return
        status = item_status(item) if done else "called"
        key = "item:" + str(item.get("id")) if item.get("id") else ""
        self.add_tool(key, described[0], described[1], status, "item")

    def response(self, payload):
        kind = payload.get("type")
        if kind == "function_call":
            name, detail = describe_call(payload.get("name"), payload.get("arguments"))
            self.add_tool(payload.get("call_id"), name, detail, "called", "response")
        elif kind == "custom_tool_call":
            name, detail = describe_call(payload.get("name"), {"input": payload.get("input")})
            self.add_tool(payload.get("call_id"), name, detail, "called", "response")
        elif kind == "local_shell_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            name, detail = describe_call("local_shell", {"command": action.get("command")})
            self.add_tool(payload.get("call_id") or payload.get("id"), name, detail, "called", "response")
        elif kind == "web_search_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            status = "failed" if payload.get("status") == "failed" else "completed"
            self.add_tool(payload.get("id"), "web_search", one_line(str(action.get("query") or action.get("url") or "")), status,
                          "response")
        elif kind in ("function_call_output", "custom_tool_call_output"):
            self.finish_tool(payload.get("call_id"), output_failed(payload.get("output")))
        elif kind == "message" and payload.get("role") == "assistant":
            text = "\n".join(p.get("text", "") for p in payload.get("content") or []
                             if isinstance(p, dict) and p.get("type") == "output_text")
            if text.strip():
                self.ensure_turn()["texts"]["response"].append((payload.get("phase"), text))

    def view(self):
        """The turns as the phone gets them, before the history bound."""
        turns = []
        for turn in self.turns:
            prompts = turn["prompts"]["item"] or turn["prompts"]["event"]
            texts = turn["texts"]["item"] or turn["texts"]["event"] or turn["texts"]["response"]
            # A legacy agent_message sometimes lacks the phase carried by
            # the matching response_item. Never guess it from punctuation.
            responses = turn["texts"]["response"]
            if responses and [v for _, v in texts] == [v for _, v in responses]:
                texts = [(phase or other, v) for (phase, v), (other, _) in zip(texts, responses)]
            comments = [v for phase, v in texts if phase == "commentary"]
            replies = [v for phase, v in texts if phase != "commentary"]
            if not replies and turn["last_message"] and turn["last_message"] not in comments:
                replies = [turn["last_message"]]
            newer = any(entry["kind"] == "item" for entry in turn["entries"])
            tools = [dict(entry["tool"]) for entry in turn["entries"]
                     if entry["kind"] == "both" or entry["kind"] == ("item" if newer else "response")]
            prompt, cut_prompt = clip("\n\n".join(prompts), PROMPT_LIMIT)
            text, cut_text = clip("\n\n".join(t.strip() for t in replies if t.strip()), REPLY_LIMIT)
            progress, cut_progress = clip("\n\n".join(t.strip() for t in comments if t.strip()), PROMPT_LIMIT)
            for tool in tools:
                tool["detail"] = clip(tool["detail"], DETAIL_LIMIT)[0]
            if not (prompt or progress or text or tools or turn["error"]):
                continue
            turns.append({"id": turn["id"], "prompt": prompt, "progress": progress, "text": text, "tools": tools[-TOOLS_PER_TURN:],
                          "status": turn["status"], "error": clip(turn["error"], 2000)[0], "approval": None,
                          "truncated": cut_prompt or cut_progress or cut_text or len(tools) > TOOLS_PER_TURN})
        return turns


class Summary(Incremental):
    """What the list needs of a log, without its turns: where it comes
    from, its first message, whether a turn is open, and whether another
    kind of program wrote to it later."""

    MARKS = (b'"session_meta"', b'"task_started"', b'"task_complete"', b'"turn_aborted"')
    PROMPTS = (b'"user_message"', b'"UserMessage"', b'"userMessage"')

    def __init__(self):
        super().__init__()
        self.meta, self.later, self.prompt, self.open = {}, set(), "", False

    def take(self, raw):
        marked = any(mark in raw for mark in self.MARKS)
        wanted = not self.prompt and any(mark in raw for mark in self.PROMPTS)
        if not (marked or wanted):
            return
        line = parse(raw)
        payload = line.get("payload") if line else None
        if not isinstance(payload, dict):
            return
        kind = line.get("type")
        if kind == "session_meta":
            if not self.meta:
                self.meta = {k: v for k, v in payload.items() if k not in ("base_instructions", "instructions")}
            else:
                self.later.add(source_kind(source_value(payload.get("source")), payload.get("originator")))
            return
        if kind != "event_msg":
            return
        event = payload.get("type")
        if event == "task_started":
            self.open = True
        elif event in ("task_complete", "turn_aborted"):
            self.open = False
        elif not self.prompt and event == "user_message":
            text = user_text(payload.get("message"))
            self.prompt = "" if injected(text) else title_of(text)
        elif not self.prompt and event == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict) and str(item.get("type", "")).lower() == "usermessage":
                text = user_text(get(item, "content"))
                self.prompt = "" if injected(text) else title_of(text)


RECENT_LOGS = OrderedDict()
SUMMARIES = {}
TRANSCRIPTS = OrderedDict()
CACHE_LOCK = threading.Lock()


def summary_of(path, size, mtime):
    key = str(path)
    entry = SUMMARIES.get(key)
    if entry is None:
        entry = SUMMARIES[key] = Summary()
    if not entry.refresh(path, size, mtime):
        return None
    return entry


def transcript_of(path, size, mtime):
    key = str(path)
    entry = TRANSCRIPTS.pop(key, None) or Transcript()
    if not entry.refresh(path, size, mtime):
        return None
    TRANSCRIPTS[key] = entry
    while len(TRANSCRIPTS) > TRANSCRIPTS_KEPT:
        TRANSCRIPTS.popitem(last=False)
    return entry


# ---------------------------------------------------------------------------
# Listing


def describe_conversation(home, ident, meta, row, archived):
    """The fields a list entry and a transcript share."""
    source = source_value(row.get("source") if row.get("source") else meta.get("source"))
    thread_source = row.get("thread_source") or meta.get("thread_source")
    originator = row.get("originator") or meta.get("originator") or ""
    return {
        "subtask": is_subtask(source, thread_source),
        "source": source_kind(source, originator),
        "workspace": folder_of(row.get("cwd") or meta.get("cwd")),
        "title": row_title(row),
        "archived": bool(archived or row.get("archived")),
    }


def updated_at(row, mtime_ns):
    stamp = mtime_ns / 1e9
    millis = row.get("updated_at_ms")
    if isinstance(millis, int) and millis > 0:
        stamp = max(stamp, millis / 1000)
    elif isinstance(row.get("updated_at"), int):
        stamp = max(stamp, float(row["updated_at"]))
    return round(stamp, 3)


def list_conversations(home, workspaces):
    folders = [f for f in (folder_of(w) for w in workspaces or []) if f]
    if not folders:
        return {"conversations": []}
    rows = thread_rows(home)
    seen, found, now = set(), [], time.time()
    logs = all_logs(home)
    with CACHE_LOCK:
        live = {str(path) for path, _, _, _ in logs}
        # Another account may have just populated its own cache. Only
        # prune files in the directories actually scanned on this call.
        prefixes = tuple(str(codex_dir(home) / folder) + "/" for folder in LOG_FOLDERS)
        for key in [k for k in SUMMARIES if k.startswith(prefixes) and k not in live]:
            del SUMMARIES[key]
        for path, size, mtime, archived in logs:
            ident = log_conversation(path)
            if not ident or ident in seen:
                continue
            row = rows.get(ident, {})
            where = folder_of(row.get("cwd"))
            if where and not within(where, folders):
                continue  # Not this project's: not even read.
            summary = summary_of(path, size, mtime)
            if summary is None:
                continue
            seen.add(ident)
            facts = describe_conversation(home, ident, summary.meta, row, archived)
            if facts["subtask"] or not facts["workspace"] or not within(facts["workspace"], folders):
                continue
            running = summary.open and now - mtime / 1e9 < RUNNING_STALE
            owner = SERVERS.get(server_key(home, facts["source"]))
            if owner is not None and owner.active_turn(ident):
                running = True
            others = summary.later - {facts["source"]}
            found.append({"id": ident, "source": facts["source"], "also": sorted(others)[0] if others else "",
                          "title": facts["title"] or summary.prompt or "（无标题）", "workspace": facts["workspace"],
                          "updated_at": updated_at(row, mtime), "running": running, "archived": facts["archived"]})
    found.sort(key=lambda item: item["updated_at"], reverse=True)
    return {"conversations": found[:LIST_LIMIT]}


# ---------------------------------------------------------------------------
# Reading


def find_log(home, conversation):
    """(path, size, mtime_ns, archived) of a conversation's log, the one
    written last; None when it has none."""
    cached = RECENT_LOGS.get((str(home), conversation))
    if cached:
        try:
            stat = cached[0].stat()
            return cached[0], stat.st_size, stat.st_mtime_ns, cached[1]
        except OSError:
            RECENT_LOGS.pop((str(home), conversation), None)
    for entry in all_logs(home):
        if log_conversation(entry[0]) == conversation:
            RECENT_LOGS[(str(home), conversation)] = (entry[0], entry[3])
            while len(RECENT_LOGS) > TRANSCRIPTS_KEPT:
                RECENT_LOGS.popitem(last=False)
            return entry
    return None


def read_conversation(home, conversation, known=None):
    if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
        raise Refused("对话编号无效")
    entry = find_log(home, conversation)
    row = thread_row(home, conversation)
    if entry is not None:
        with CACHE_LOCK:
            summary = summary_of(*entry[:3])
        facts = describe_conversation(home, conversation, summary.meta if summary else {}, row, entry[3])
        source = facts["source"]
    else:
        # A newly started thread has no rollout until the first message.
        source = "desktop" if known_thread(home, "desktop", conversation) else "cli"
        facts = describe_conversation(home, conversation, {}, row, False)
        facts["source"] = source
    server = SERVERS.get(server_key(home, source))
    notice = ""
    if source == "desktop" and not facts["archived"] and not facts["subtask"]:
        try:
            server = server_for(home, source)
            if entry:
                server.watch(conversation)
        except Refused as failure:
            notice = str(failure)
            server = None
    live = server.live(conversation) if server and server.alive() else None
    if entry is None and live is None:
        raise Refused("这个账号里没有这段对话")
    if facts["archived"] or facts["subtask"]:
        notice = "已归档或子任务对话仅供查看"
    if entry is not None:
        path, size, mtime, archived = entry
        token = "%x.%x" % (size, mtime)
    else:
        path, size, mtime, archived = None, 0, time.time_ns(), False
        token = "new"
    if live is not None:
        token += ".%s.%d" % (server.instance, live["generation"])
    if notice:
        token += ".archived" if facts["archived"] else ".readonly"
    stale = time.time() - mtime / 1e9 >= RUNNING_STALE
    if stale:
        token += ".s"  # A turn left open reads as interrupted from now on.
    if known and known == token:
        return {"unchanged": True, "token": token}
    with CACHE_LOCK:
        transcript = transcript_of(path, size, mtime) if path is not None else Transcript()
        if transcript is None:
            raise Refused("读不了这段对话的记录")
        turns = transcript.view()
    if live is not None:
        turns = overlay(turns, live)
    if turns and turns[-1]["status"] == "running" and stale and not (live and live["active"]):
        turns[-1]["status"] = "interrupted"
    running = bool(turns) and turns[-1]["status"] in ("running", "queued") or bool(live and live["active"])
    turns, truncated = bounded(turns)
    title = facts["title"] or (title_of(turns[0]["prompt"]) if turns else "") or "（无标题）"
    return {"id": conversation, "token": token, "unchanged": False, "notice": notice,
            "can_stop": bool(live and live["active"]), "title": title, "source": facts["source"],
            "workspace": facts["workspace"] or (live or {}).get("workspace", ""), "updated_at": updated_at(row, mtime),
            "running": running, "truncated": truncated, "turns": turns}


def overlay(turns, live):
    """What the app-server knows and the log does not show yet: a message
    just sent, and an approval it waits for."""
    sent = live.get("sent")
    if sent and sent["turn"] not in [t["id"] for t in turns]:
        shown = turns and turns[-1]["prompt"].strip() == sent["prompt"].strip() and turns[-1]["status"] == "running"
        if not shown and (live["active"] == sent["turn"] or time.time() - sent["at"] < 60):
            turns.append({"id": sent["turn"] or "sending", "prompt": clip(sent["prompt"], PROMPT_LIMIT)[0], "text": "",
                          "tools": [], "status": "running", "error": "", "approval": None, "truncated": False})
    if live["active"] and turns and turns[-1]["status"] not in ("running", "queued"):
        if turns[-1]["id"] == live["active"]:
            turns[-1]["status"] = "running"
    stream = live.get("stream")
    if stream:
        target = next((t for t in reversed(turns) if t["id"] == stream["id"]), None)
        if target is None and live["active"] == stream["id"]:
            target = dict(stream)
            turns.append(target)
        if target is not None and target["status"] == "running":
            for field in ("prompt", "progress", "text", "error"):
                if stream.get(field) and len(stream[field]) >= len(target.get(field, "")):
                    target[field] = stream[field]
            tools = {t["id"]: t for t in target["tools"]}
            tools.update((t["id"], t) for t in stream["tools"])
            target["tools"] = list(tools.values())[-TOOLS_PER_TURN:]
            target["status"] = stream["status"]
            target["truncated"] |= stream["truncated"]
    if live.get("approval"):
        if not turns:
            turns.append({"id": live["active"] or "approval", "prompt": "", "text": "", "tools": [], "status": "running",
                          "error": "", "approval": None, "truncated": False})
        turns[-1]["approval"] = live["approval"]
        turns[-1]["status"] = "running"
    return turns


def bounded(turns):
    """Drops the earliest turns until the history fits what one answer carries."""
    # Count JSON bytes from the newest turn backwards. Re-encoding
    # every suffix made long transcripts slow on both polling clients.
    size = 2  # []
    for index in range(len(turns) - 1, -1, -1):
        size += len(json.dumps(turns[index], ensure_ascii=False).encode())
        if size > HISTORY_LIMIT:
            first = min(index + 1, len(turns) - 1)
            return turns[first:], first > 0
        size += 2  # comma and space before the next turn
    return turns, False


# ---------------------------------------------------------------------------
# Codex's app-server, one per account home


def codex_command():
    for path in CODEX_PROGRAMS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return [path]
    program = shutil.which("codex")
    return [program] if program else None


class AppServer:
    """`codex app-server` for one account's home, spoken to over stdio."""

    def __init__(self, home, desktop=False):
        self.home = home
        self.desktop = desktop
        self.instance = secrets.token_hex(6)
        self.streams = OrderedDict()
        self.watched = {}
        self.completed = {}
        self.lock = threading.RLock()
        self.child = None
        self.next_id = 0
        self.waiting = {}
        self.active = {}       # thread -> turn in progress
        self.pending = {}      # approval id -> request the server waits on
        self.sent = {}         # thread -> {turn, prompt, at}: the last message sent
        self.workspaces = {}   # thread -> folder, for threads started here
        self.changes = OrderedDict()  # file-change item -> its changes, for approvals
        self.generation = {}   # thread -> counter of changes the log does not show
        self.loaded = set()
        self.approvals = 0
        self.last_used = time.monotonic()

    # -- process

    def start(self):
        if self.desktop:
            command = [sys.executable, str(Path(__file__).with_name("desktop-cli.py")), "--phone-client"]
        else:
            program = codex_command()
            command = program + ["app-server"] if program else None
        if not command:
            raise Refused("环境里没有安装 Codex")
        env = dict(os.environ, CODEX_HOME=str(codex_dir(self.home)), HOME=str(self.home))
        try:
            self.child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, cwd=str(self.home), env=env)
        except OSError as failure:
            raise Refused("启动 Codex 失败：%s" % failure)
        threading.Thread(target=self.read, args=(self.child,), daemon=True).start()
        try:
            name = DESKTOP_NAME if self.desktop else CLIENT_NAME
            hello = self.request("initialize", {"clientInfo": {"name": name, "title": CLIENT_TITLE, "version": VERSION}},
                                 timeout=5 if self.desktop else REQUEST_SECONDS)
            if self.desktop and Path(hello.get("codexHome") or "").resolve() != codex_dir(self.home).resolve():
                raise Refused("桌面服务使用了其他账号目录")
            self.notify("initialized")
        except Refused:
            self.stop()
            raise

    def alive(self):
        return self.child is not None and self.child.poll() is None

    def stop(self):
        child, self.child = self.child, None
        if child is not None:
            try:
                child.stdin.close()
            except OSError:
                pass
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        with self.lock:
            for waiter in self.waiting.values():
                waiter["error"] = "Codex 已退出"
                waiter["event"].set()
            self.waiting.clear()
            for thread in set(self.active) | {p["thread"] for p in self.pending.values()}:
                self.bump(thread)
            self.active.clear()
            self.pending.clear()
            self.loaded.clear()

    def busy(self):
        with self.lock:
            return bool(self.active or self.pending)

    def touch(self):
        self.last_used = time.monotonic()

    # -- messages

    def write(self, message):
        data = json.dumps(message, ensure_ascii=False).encode() + b"\n"
        with self.lock:
            child = self.child
            if child is None:
                raise Refused("Codex 没有在运行")
            try:
                child.stdin.write(data)
                child.stdin.flush()
            except (OSError, ValueError):
                raise Refused("Codex 已退出")

    def request(self, method, params, timeout=REQUEST_SECONDS):
        with self.lock:
            self.next_id += 1
            ident = self.next_id
            waiter = self.waiting[ident] = {"event": threading.Event(), "result": None, "error": None}
        try:
            self.write({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
            if not waiter["event"].wait(timeout):
                raise Refused("Codex 没有及时回应（%s）" % method)
        finally:
            with self.lock:
                self.waiting.pop(ident, None)
        if waiter["error"] is not None:
            raise Refused("Codex 拒绝了（%s）：%s" % (method, waiter["error"]))
        return waiter["result"] if isinstance(waiter["result"], dict) else {}

    def notify(self, method, params=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.write(message)

    def reply(self, ident, result=None, error=None):
        message = {"jsonrpc": "2.0", "id": ident}
        if error is not None:
            message["error"] = {"code": -32000, "message": error}
        else:
            message["result"] = result if result is not None else {}
        self.write(message)

    def read(self, child):
        for raw in child.stdout:
            message = parse(raw)
            if message is None:
                continue
            try:
                self.dispatch(message)
            except Exception:  # One odd message must not stop the reader.
                continue
        try:
            child.stdout.close()
        except OSError:
            pass
        with self.lock:
            if self.child is child:
                self.child = None
            for waiter in self.waiting.values():
                waiter["error"] = "Codex 已退出"
                waiter["event"].set()
            for thread in set(self.active) | {p["thread"] for p in self.pending.values()}:
                self.bump(thread)
            self.active.clear()
            self.pending.clear()
            self.loaded.clear()

    def dispatch(self, message):
        method = message.get("method")
        if method is None:
            with self.lock:
                waiter = self.waiting.get(message.get("id"))
                if waiter is not None:
                    if "error" in message:
                        error = message["error"]
                        waiter["error"] = error.get("message") if isinstance(error, dict) else str(error)
                    else:
                        waiter["result"] = message.get("result")
                    waiter["event"].set()
            return
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if "id" in message:
            self.server_request(message["id"], method, params)
        else:
            self.notification(method, params)

    def bump(self, thread):
        if thread:
            self.generation[thread] = self.generation.get(thread, 0) + 1

    def notification(self, method, params):
        thread = params.get("threadId")
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        with self.lock:
            if method == "turn/started" and thread:
                self.begin_stream(thread, turn.get("id"))
                self.active[thread] = turn.get("id") or self.active.get(thread) or "turn"
                self.bump(thread)
            elif method == "turn/completed" and thread:
                self.completed[thread] = turn.get("id")
                stream = self.streams.get(thread)
                if stream and stream.current["id"] == turn.get("id"):
                    stream.current["status"] = {"interrupted": "stopped", "failed": "failed"}.get(turn.get("status"), "completed")
                    stream.current["error"] = get(turn.get("error"), "message") or ""
                if self.active.get(thread) and turn.get("id") and self.active[thread] != turn["id"]:
                    return
                if self.active.get(thread) in (None, turn.get("id")) or not turn.get("id"):
                    self.active.pop(thread, None)
                for key in [k for k, p in self.pending.items() if p["thread"] == thread]:
                    del self.pending[key]
                self.touch()
                self.bump(thread)
            elif method == "serverRequest/resolved":
                for key in [k for k, p in self.pending.items() if p["rpc"] == params.get("requestId")]:
                    self.bump(self.pending.pop(key)["thread"])
            elif thread and method in ("item/started", "item/completed", "item/agentMessage/delta"):
                self.stream_item(thread, method, params)
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                if item.get("type") == "fileChange" and item.get("id"):
                    self.changes[(thread, item["id"])] = item.get("changes") or []
                    while len(self.changes) > 32:
                        self.changes.popitem(last=False)
            elif method == "thread/closed" and thread:
                self.loaded.discard(thread)
                self.watched.pop(thread, None)
                self.active.pop(thread, None)
                self.bump(thread)

    def begin_stream(self, thread, ident):
        if not ident:
            return
        stream = self.streams.get(thread)
        if stream and stream.current["id"] == ident:
            return
        stream = Transcript()
        stream.new_turn(ident, "running")
        stream.messages = OrderedDict()
        self.streams[thread] = stream
        self.streams.move_to_end(thread)
        while len(self.streams) > TRANSCRIPTS_KEPT:
            self.streams.popitem(last=False)

    def stream_item(self, thread, method, params):
        turn = params.get("turnId") or self.active.get(thread)
        if not turn or self.completed.get(thread) == turn or self.active.get(thread, turn) != turn:
            return
        self.begin_stream(thread, turn)
        stream = self.streams[thread]
        item = params.get("item") or {}
        key = params.get("itemId") or item.get("id")
        if key and (method == "item/agentMessage/delta" or item.get("type") == "agentMessage"):
            phase, text = stream.messages.get(key, (None, ""))
            if method == "item/agentMessage/delta":
                # Joined mid-item without its start: the missing prefix and
                # phase arrive with item/completed. Never show a stray suffix.
                if key not in stream.messages:
                    return
                text += params.get("delta") or ""
            else:
                phase, text = item.get("phase") or phase, agent_text(item) or text
            stream.messages[key] = (phase, text[:REPLY_LIMIT + 1])
            stream.current["texts"]["item"] = list(stream.messages.values())
        elif item.get("type") == "userMessage":
            if method == "item/completed":
                stream.current["prompts"]["item"] = [user_text(item.get("content"))]
        elif describe_item(item):
            stream.item(item, method == "item/completed")
        else:
            return
        self.bump(thread)

    def watch(self, thread, sending=False):
        """Only join already-loaded conversations while reading. Recheck the
        desktop before sending, even when our local log still looks idle."""
        if not sending and (thread in self.loaded or time.monotonic() < self.watched.get(thread, 0)):
            return
        status = self.request("thread/read", {"threadId": thread}, timeout=4).get("thread", {}).get("status", {})
        state = status.get("type")
        if sending and state == "active":
            raise Refused("上一条消息还在回答中")
        if state not in ("idle", "active"):
            if sending and state != "notLoaded":
                raise Refused("无法确认桌面会话状态，请在电脑上检查窗口")
            self.watched[thread] = time.monotonic() + 3
            return
        self.resume(thread)
        if state == "active" and not self.active_turn(thread):
            # Joining mid-answer: recover the prefix that preceded our subscription.
            page = self.request("thread/turns/list", {"threadId": thread, "limit": 1, "itemsView": "full"}, timeout=4)
            for turn in page.get("data", []):
                ident = turn.get("id")
                with self.lock:
                    if not ident or turn.get("status") != "inProgress" or self.completed.get(thread) == ident:
                        continue
                    self.active[thread] = ident
                    self.begin_stream(thread, ident)
                    for item in turn.get("items", []):
                        self.stream_item(thread, "item/completed", {"turnId": ident, "item": item})
                    self.bump(thread)

    def server_request(self, ident, method, params):
        approval = self.approval_of(method, params)
        if approval is None:
            if self.desktop:
                # Another client (the desktop) can handle forms and questions.
                return
            refusal = {
                "item/tool/requestUserInput": "当前会话面板不能回答这个问题",
                "mcpServer/elicitation/request": "当前会话面板不能填写这个表单",
            }.get(method, "这个客户端不支持该请求")
            if method == "mcpServer/elicitation/request":
                self.reply(ident, {"action": "decline", "content": None})
            else:
                self.reply(ident, error=refusal)
            return
        thread = params.get("threadId") or params.get("conversationId") or ""
        with self.lock:
            self.approvals += 1
            key = "approval-%s-%d" % (self.instance, self.approvals)
            self.pending[key] = {"rpc": ident, "method": method, "params": params, "thread": thread,
                                 "view": {"id": key, "tool": approval[0], "input": approval[1], "preview": approval[2]}}
            self.bump(thread)

    def approval_of(self, method, params):
        """(tool, input, preview) the phone shows, None for a request it
        cannot answer."""
        def kept(data):
            return {k: v for k, v in data.items() if v not in (None, "", [], {})}
        if method == "item/commandExecution/requestApproval":
            return "shell", kept({"command": command_text(params.get("command")), "cwd": params.get("cwd"),
                                  "reason": params.get("reason")}), False
        if method == "execCommandApproval":
            return "shell", kept({"command": command_text(params.get("command")), "cwd": params.get("cwd"),
                                  "reason": params.get("reason")}), False
        if method == "item/fileChange/requestApproval":
            with self.lock:
                changes = self.changes.get((params.get("threadId"), params.get("itemId"))) or []
            files, diff = [], ""
            for change in changes if isinstance(changes, list) else []:
                if isinstance(change, dict):
                    files.append(change.get("path"))
                    diff += "%s\n" % (change.get("diff") or "")
            shown, cut = clip(diff, 6000)
            return "apply_patch", kept({"files": files, "diff": shown, "reason": params.get("reason"),
                                        "grant_root": params.get("grantRoot")}), cut or not changes
        if method == "applyPatchApproval":
            changes = params.get("fileChanges") if isinstance(params.get("fileChanges"), dict) else {}
            return "apply_patch", kept({"files": list(changes), "reason": params.get("reason")}), True
        if method == "item/permissions/requestApproval":
            return "permissions", kept({"permissions": params.get("permissions"), "cwd": params.get("cwd"),
                                        "reason": params.get("reason")}), False
        if method == "mcpServer/elicitation/request":
            schema = params.get("requestedSchema")
            if params.get("mode") == "form" and isinstance(schema, dict) and not schema.get("required"):
                return params.get("serverName") or "mcp", kept({"message": params.get("message")}), False
        return None

    def respond(self, conversation, key, allow):
        with self.lock:
            pending = self.pending.get(key)
            if pending is None or pending["thread"] != conversation:
                raise Refused("这个审批已经处理过，或已经失效")
            del self.pending[key]
            self.bump(conversation)
        method, params = pending["method"], pending["params"]
        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            result = {"decision": "accept" if allow else "decline"}
        elif method in ("execCommandApproval", "applyPatchApproval"):
            result = {"decision": "approved" if allow else "denied"}
        elif method == "item/permissions/requestApproval":
            granted = params.get("permissions") if allow and isinstance(params.get("permissions"), dict) else {}
            result = {"permissions": granted, "scope": "turn"}
        else:
            result = {"action": "accept", "content": {}} if allow else {"action": "decline", "content": None}
        self.reply(pending["rpc"], result)
        self.touch()

    # -- conversations

    def active_turn(self, thread):
        with self.lock:
            return self.active.get(thread)

    def live(self, thread):
        """What the server knows of a thread that its log may not show yet."""
        with self.lock:
            if thread not in self.generation and thread not in self.sent and thread not in self.active:
                return None
            approval = next((p["view"] for p in self.pending.values() if p["thread"] == thread), None)
            stream = self.streams.get(thread)
            turns = stream.view() if stream else []
            return {"generation": self.generation.get(thread, 0), "active": self.active.get(thread),
                    "stream": turns[-1] if turns else None,
                    "sent": self.sent.get(thread), "approval": approval, "workspace": self.workspaces.get(thread, "")}

    def start_thread(self, workspace, options=None):
        params = {"cwd": workspace}
        if options:
            if options.get("model"):
                params["model"] = options["model"]
            if options.get("approval_policy"):
                params["approvalPolicy"] = options["approval_policy"]
            if options.get("sandbox"):
                params["sandbox"] = options["sandbox"]
        result = self.request("thread/start", params)
        thread = (result.get("thread") or {}).get("id")
        if not isinstance(thread, str) or not SAFE_ID.match(thread):
            raise Refused("Codex 没有给出新对话的编号")
        with self.lock:
            self.loaded.add(thread)
            self.workspaces[thread] = workspace
            self.bump(thread)
        return thread

    def resume(self, thread):
        with self.lock:
            if thread in self.loaded:
                return
        response = self.request("thread/resume", {"threadId": thread, "excludeTurns": True})
        if response.get("thread", {}).get("id") != thread:
            raise Refused("Codex 返回了其他对话")
        with self.lock:
            self.loaded.add(thread)

    def start_turn(self, thread, text, options=None):
        params = {"threadId": thread, "input": [{"type": "text", "text": text, "text_elements": []}]}
        if options:
            if options.get("model"):
                params["model"] = options["model"]
            if options.get("effort"):
                params["effort"] = options["effort"]
            if options.get("approval_policy"):
                params["approvalPolicy"] = options["approval_policy"]
            if options.get("sandbox"):
                params["sandboxPolicy"] = dict(SANDBOX_POLICIES[options["sandbox"]])
        result = self.request("turn/start", params)
        turn = (result.get("turn") or {}).get("id") or ""
        with self.lock:
            if turn and self.completed.get(thread) != turn and (result.get("turn") or {}).get("status") in (None, "inProgress"):
                self.active.setdefault(thread, turn)
            self.sent[thread] = {"turn": turn, "prompt": text, "at": time.time()}
            self.bump(thread)
        self.touch()
        return turn

    def interrupt(self, thread):
        turn = self.active_turn(thread)
        if not turn:
            return False
        self.request("turn/interrupt", {"threadId": thread, "turnId": turn})
        self.touch()
        return True


SERVERS = {}
SERVERS_LOCK = threading.Lock()
JANITOR = None
# MCP calls are served serially. A client can retry a send after its
# desktop connection was replaced. Keep only a fingerprint and thread id.
SENT_REQUESTS = OrderedDict()


def server_key(home, source):
    return (str(home), "desktop") if source == "desktop" else str(home)


def known_thread(home, source, thread):
    server = SERVERS.get(server_key(home, source))
    return server and server.alive() and server.live(thread) is not None


def server_for(home, source="cli"):
    """The account's app-server, started when it is not running."""
    global JANITOR
    key = server_key(home, source)
    with SERVERS_LOCK:
        server = SERVERS.get(key)
        if server is not None and server.alive():
            server.touch()
            return server
        if source == "desktop":
            socket = codex_dir(home) / "mobile.sock"
            # Codex creates a symlink to its private runtime socket. Verify
            # codexHome during initialize before any conversation operation.
            if not socket.is_socket():
                try:
                    writable = socket.parent.stat().st_mode & 0o022
                except OSError:
                    writable = False
                if writable:
                    raise Refused(SOCKET_PERMISSIONS)
                raise Refused(OFFLINE)
        server = AppServer(home, desktop=source == "desktop")
        SERVERS[key] = server
        if JANITOR is None or not JANITOR.is_alive():
            JANITOR = threading.Thread(target=janitor, daemon=True)
            JANITOR.start()
    try:
        server.start()
    except Refused:
        if server.desktop:
            raise Refused(OFFLINE)
        raise
    return server


def sweep(now=None):
    """Stops each app-server that has had nothing to do for a while."""
    now = time.monotonic() if now is None else now
    with SERVERS_LOCK:
        servers = list(SERVERS.items())
    for key, server in servers:
        idle = now - server.last_used
        if server.alive() and (idle < IDLE_SECONDS or (server.busy() and idle < UNUSED_SECONDS)):
            continue
        server.stop()
        with SERVERS_LOCK:
            if SERVERS.get(key) is server:
                del SERVERS[key]


def janitor():
    while True:
        time.sleep(JANITOR_SECONDS)
        try:
            sweep()
        except Exception:
            pass


def stop_all():
    with SERVERS_LOCK:
        servers = list(SERVERS.values())
        SERVERS.clear()
    for server in servers:
        server.stop()


# ---------------------------------------------------------------------------
# Continuing


APPROVAL_POLICIES = ("untrusted", "on-request", "never")
SANDBOX_POLICIES = {
    "read-only": {"type": "readOnly"},
    "workspace-write": {"type": "workspaceWrite"},
    "danger-full-access": {"type": "dangerFullAccess"},
}
OPTION_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")


def send_options_of(arguments):
    options = {}
    for key, limit in (("model", 128), ("effort", 64)):
        raw = arguments.get(key)
        if raw is None or raw == "":
            continue
        if not isinstance(raw, str) or len(raw.strip()) > limit or not OPTION_TOKEN.match(raw.strip()):
            raise Refused("无效的参数：" + key)
        options[key] = raw.strip()
    approval = arguments.get("approval_policy")
    if approval not in (None, ""):
        if approval not in APPROVAL_POLICIES:
            raise Refused("无效的审批策略：" + str(approval))
        options["approval_policy"] = approval
    sandbox = arguments.get("sandbox")
    if sandbox not in (None, ""):
        if sandbox not in SANDBOX_POLICIES:
            raise Refused("无效的沙箱策略：" + str(sandbox))
        options["sandbox"] = sandbox
    return options


def send(home, arguments):
    text = arguments.get("text")
    if not isinstance(text, str) or not text.strip():
        raise Refused("消息不能为空")
    if len(text.encode()) > PROMPT_LIMIT:
        raise Refused("消息超过 32 KiB")
    options = send_options_of(arguments)
    request = arguments.get("request_id") or ""
    if not isinstance(request, str) or len(request) > 128:
        raise Refused("发送编号无效")
    conversation = arguments.get("id") or ""
    if request:
        key = (str(home), request)
        payload = [conversation, arguments.get("source"), arguments.get("workspace"), text]
        if options:
            payload.append(options)
        fingerprint = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).digest()
        done = SENT_REQUESTS.get(key)
        if done:
            if done[0] != fingerprint:
                raise Refused("发送编号已用于其他消息")
            return read_conversation(home, done[1])
    if conversation:
        if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
            raise Refused("对话编号无效")
        source = "desktop" if known_thread(home, "desktop", conversation) else "cli"
        known = known_thread(home, source, conversation)
        entry = find_log(home, conversation)
        if entry is None and not known:
            raise Refused("这个账号里没有这段对话")
        if entry is not None:
            with CACHE_LOCK:
                summary = summary_of(entry[0], entry[1], entry[2])
            meta = summary.meta if summary else {}
            facts = describe_conversation(home, conversation, meta, thread_row(home, conversation), entry[3])
            if facts["archived"] or facts["subtask"]:
                raise Refused("已归档或子任务对话仅供查看")
            source = facts["source"]
            server = SERVERS.get(server_key(home, source))
            fresh = time.time() - entry[2] / 1e9 < RUNNING_STALE
            if summary and summary.open and fresh and not (server and server.active_turn(conversation)):
                raise Refused("这段对话正在别处进行中，请等这一轮结束后再发")
    else:
        source = arguments.get("source")
        if source not in ("cli", "desktop"):
            raise Refused("未知的会话来源")
        workspace = folder_of(arguments.get("workspace"))
        if not workspace or not os.path.isdir(workspace):
            raise Refused("项目文件夹不存在")
    server = server_for(home, source)
    if not conversation:
        conversation = server.start_thread(workspace, options)
    else:
        if server.active_turn(conversation):
            raise Refused("上一条消息还在回答中")
        if server.desktop:
            server.watch(conversation, sending=True)
        server.resume(conversation)
        if server.active_turn(conversation):
            raise Refused("上一条消息还在回答中")
    server.start_turn(conversation, text, options)
    if request:
        SENT_REQUESTS[key] = (fingerprint, conversation)
        while len(SENT_REQUESTS) > 512:
            SENT_REQUESTS.popitem(last=False)
    return read_conversation(home, conversation)


def stop(home, arguments):
    conversation = arguments.get("id")
    if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
        raise Refused("对话编号无效")
    source = read_conversation(home, conversation)["source"]
    server = SERVERS.get(server_key(home, source))
    if server is None or not server.alive() or not server.interrupt(conversation):
        answer = read_conversation(home, conversation)
        if answer.get("running"):
            raise Refused("请在发起这一轮的终端或窗口里停止")
        return answer
    return read_conversation(home, conversation)


def respond(home, arguments):
    conversation, key = arguments.get("id"), arguments.get("approval")
    if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
        raise Refused("对话编号无效")
    if not isinstance(key, str) or not SAFE_ID.match(key) or not isinstance(arguments.get("allow"), bool):
        raise Refused("缺少审批编号或决定")
    source = read_conversation(home, conversation)["source"]
    server = SERVERS.get(server_key(home, source))
    if server is None or not server.alive():
        raise Refused("这个审批已经失效：Codex 已停止")
    server.respond(conversation, key, arguments["allow"])
    return read_conversation(home, conversation)


# ---------------------------------------------------------------------------
# MCP


def account_home(arguments):
    account = (arguments or {}).get("account") if isinstance(arguments, dict) else None
    home = account.get("home") if isinstance(account, dict) else None
    if not isinstance(home, str) or not home.startswith("/"):
        return None
    return Path(os.path.normpath(home))


def handle_call(params):
    name = params.get("name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    home = account_home(arguments)
    if name not in [tool["name"] for tool in TOOLS]:
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool: %s" % name}]}
    if home is None:
        return {"isError": True, "content": [{"type": "text", "text": "account.home must be an absolute path"}]}
    try:
        if name == "conversations_list":
            workspaces = arguments.get("workspaces")
            payload = list_conversations(home, workspaces if isinstance(workspaces, list) else [])
        elif name == "conversation_read":
            known = arguments.get("known")
            payload = read_conversation(home, arguments.get("id"), known if isinstance(known, str) else None)
        elif name == "conversation_send":
            payload = send(home, arguments)
        elif name == "conversation_stop":
            payload = stop(home, arguments)
        else:
            payload = respond(home, arguments)
    except Refused as refusal:
        return {"isError": True, "content": [{"type": "text", "text": str(refusal)}]}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-app", "version": VERSION}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return handle_call(params)
    if method == "ping":
        return {}
    return None


def main():
    try:
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(message, dict) or "id" not in message:
                continue  # A notification needs no answer.
            try:
                result = answer(message)
            except Exception as failure:  # One bad call must not stop the adapter.
                result = {"isError": True, "content": [{"type": "text", "text": "adapter error: %s" % type(failure).__name__}]}
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            if result is None:
                reply["error"] = {"code": -32601, "message": "method not found"}
            else:
                reply["result"] = result
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        stop_all()


if __name__ == "__main__":
    main()

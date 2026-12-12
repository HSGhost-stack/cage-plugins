#!/usr/bin/env python3
"""Antigravity conversations, for the phone.

Answers the conversations role's tools for one Antigravity home at a time
(the real home, or an account's when several are kept). What it reads,
under the home, never writing to it:

  ~/.gemini/antigravity/conversation_summaries.db
        Antigravity's own list of conversations: title, project folders
        (file:// addresses), when each last changed and whether it runs.
  ~/.gemini/antigravity/conversations/<id>.db
        one database per conversation; each row of its steps table is one
        step (a message, an answer, a tool call...) as a protocol buffer
        without a schema. The numbered fields read below were matched
        against the message definitions Antigravity 2.35.2 carries. Any
        version is read, each step held to what those definitions say: a
        step that does not decode as expected is left out with a short
        note in its place, and when too many do (or the table itself
        changed) the conversation is listed but its content is replaced by
        a note to update the plugin, so that nothing undecodable reaches
        the phone. Thinking, command output and file contents are never
        passed on.
  ~/.gemini/antigravity/daemon/hub_<port>.json
        written by a running Antigravity: its version and process.
  ~/.gemini/antigravity/bin/agentapi
        Antigravity's own command line, which talks to the running app at
        the address and with the token its hub file names (given to it in
        its environment, never passed on): send-message continues a
        conversation, new-conversation starts one. Only while the app
        runs; this program never starts it.

Called by the workbench only, one JSON-RPC message per line on stdin and
stdout.
"""

import calendar
import glob
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
from collections import OrderedDict
from pathlib import Path

SOURCE = "desktop"
# Antigravity versions whose conversation records this reader was checked
# against, by major.minor. A record only: every version is read, held to
# the checks of each step.
VERIFIED_VERSIONS = ("2.35", "2.36")
# Changes when the reading below changes, so that tokens of an older
# reading are not taken as current.
PARSER = "3"
UNSUPPORTED_TEXT = "当前 Antigravity 版本暂不支持查看内容，请更新插件"
STEP_NOTE = "（这里有内容暂不支持查看，请更新插件）"
# More than this share of the steps that cannot be read, and the whole
# conversation gives way to UNSUPPORTED_TEXT.
BAD_STEP_SHARE = 0.25
NOT_RUNNING = "Antigravity 没有在运行，请先在电脑上打开它"
NO_STOP = "Antigravity 不支持从手机停止回答，请在电脑上的 Antigravity 窗口中停止"
NO_RESPOND = "Antigravity 不支持从手机批准操作，请在电脑上的 Antigravity 窗口中处理"
WAITING_NOTE = "Antigravity 正在等待批准，请在电脑上的 Antigravity 窗口中处理"

DATA = ".gemini/antigravity"
SUMMARIES = DATA + "/conversation_summaries.db"
CONVERSATIONS = DATA + "/conversations"
HUBS = DATA + "/daemon/hub_*.json"
AGENTAPI = DATA + "/bin/agentapi"
RELEASE = re.compile(r"/releases/(\d+\.\d+\.\d+)/")
VERSION = re.compile(r"^\d+\.\d+(\.\d+)?$")
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# What agentapi says when it cannot reach the app, or reached it with the
# wrong protocol.
CONNECTION_WORDS = ("connection refused", "connection reset", "dial tcp", "connect:", "eof", "tls", "x509", "certificate",
                    "http response", "http2", "protocol", "malformed", "unavailable", "no such host", "timeout")
RUNNING_STATUSES = {"CASCADE_RUN_STATUS_RUNNING", "CASCADE_RUN_STATUS_CANCELING", "CASCADE_RUN_STATUS_BUSY"}

# Limits of one answer, as the workbench bounds them again.
PROMPT_BYTES = 32 << 10
REPLY_BYTES = 128 << 10
DETAIL_CHARS = 2000
TOOLS_PER_TURN = 200
HISTORY_BYTES = 448 << 10
# One call of the workbench waits thirty seconds.
SEND_SECONDS = 25
NEW_CONVERSATION_WAIT = 5

# exa.cortex_pb.CortexStep, as Antigravity 2.35 defines it.
STEP_TYPE, STEP_STATUS, STEP_METADATA = 1, 4, 5
STEP_USER_INPUT, STEP_PLANNER_RESPONSE, STEP_ERROR_MESSAGE, STEP_SYSTEM_MESSAGE = 19, 20, 24, 114
# CortexStepType.
TYPE_USER_INPUT, TYPE_PLANNER_RESPONSE, TYPE_ERROR_MESSAGE, TYPE_SYSTEM_MESSAGE, TYPE_GENERIC = 14, 15, 17, 101, 132
# CortexStepStatus.
STATUS_PENDING, STATUS_RUNNING, STATUS_DONE, STATUS_INVALID, STATUS_CLEARED = 1, 2, 3, 4, 5
STATUS_CANCELED, STATUS_ERROR, STATUS_GENERATING, STATUS_WAITING, STATUS_QUEUED, STATUS_INTERRUPTED = 6, 7, 8, 9, 11, 12
TOOL_STATUS = {STATUS_PENDING: "pending", STATUS_RUNNING: "running", STATUS_DONE: "completed", STATUS_CLEARED: "completed",
               STATUS_CANCELED: "stopped", STATUS_ERROR: "failed", STATUS_GENERATING: "running", STATUS_WAITING: "pending",
               STATUS_QUEUED: "pending", STATUS_INTERRUPTED: "stopped"}
# CortexStepMetadata.tool_call, a ChatToolCall: id, name, arguments_json.
META_TOOL_CALL = 4
CALL_ID, CALL_NAME, CALL_ARGUMENTS = 1, 2, 3
# CortexStepUserInput: query, user_response, items (TextOrScopeItem.text),
# images and media.
INPUT_QUERY, INPUT_RESPONSE, INPUT_ITEMS, INPUT_IMAGES, INPUT_MEDIA, ITEM_TEXT = 1, 2, 3, 5, 9, 1
# CortexStepPlannerResponse: response, modified_response, tool_calls. Its
# thinking (3, 16) is never read.
ANSWER_RESPONSE, ANSWER_MODIFIED, ANSWER_TOOL_CALLS = 1, 8, 7
# CortexStepErrorMessage.error, a CortexErrorDetails.
ERROR_DETAILS, ERROR_USER_MESSAGE, ERROR_SHORT = 3, 1, 2
# CortexStepSystemMessage.agent_message, an AgentMessage: what send-message
# delivers.
SYSTEM_EVENT_TYPE, SYSTEM_AGENT_MESSAGE, MESSAGE_SENDER, MESSAGE_CONTENT, MESSAGE_HIDDEN = 3, 4, 3, 4, 11
SYSTEM_SENDER = "system"
# A background task's notice (a command that finished, a timer that went
# off): its StepRenderInfo (2) holds a title (1) and content_blocks (10), whose terminal
# block (3) names the command (1) and its exit_code (3).
SYSTEM_RENDER, RENDER_TITLE, RENDER_BLOCKS, BLOCK_TERMINAL, TERMINAL_COMMAND, TERMINAL_EXIT = 2, 1, 10, 3, 1, 3
TASK_NAME = "后台任务"
TASK_ID = re.compile(r'^Task id "([^"]{1,200})"')
EXIT_CODE = re.compile(r"\bexited with code (-?\d{1,10})\b")
LABEL = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
# What a tool's arguments say of it, in this order; contents of files and
# replacements are never passed on.
DETAIL_KEYS = ("CommandLine", "Command", "command", "Path", "AbsolutePath", "TargetFile", "File", "DirectoryPath",
               "Directory", "SearchPath", "Url", "URL", "url", "Query", "query", "Pattern", "Prompt", "focus")

ACCOUNT_PROPERTY = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "home": {"type": "string"}, "default": {"type": "boolean"}},
}


def tool(name, description, properties, required=()):
    props = {"account": ACCOUNT_PROPERTY}
    props.update(properties)
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "required": ["account"] + list(required), "properties": props}}


TOOLS = [
    tool("conversations_list", "Lists the Antigravity conversations of the project folders given, newest first.",
         {"workspaces": {"type": "array", "items": {"type": "string"}}}, ["workspaces"]),
    tool("conversation_read", "Reads one Antigravity conversation as turns of messages, answers and tool calls.",
         {"id": {"type": "string"}, "known": {"type": "string"}}, ["id"]),
    tool("conversation_send", "Gives a message to an Antigravity conversation, or starts one, through the running app.",
         {"id": {"type": "string"}, "workspace": {"type": "string"}, "source": {"type": "string"},
          "text": {"type": "string"}, "request_id": {"type": "string"}}, ["id", "text"]),
    tool("conversation_stop", "Stops the answer in progress; Antigravity offers no way to, so it says so.",
         {"id": {"type": "string"}, "request_id": {"type": "string"}}, ["id"]),
    tool("conversation_respond", "Answers an approval; Antigravity offers no way to, so it says so.",
         {"id": {"type": "string"}, "approval": {"type": "string"}, "allow": {"type": "boolean"}}, ["id"]),
]


class Refused(Exception):
    """A call that cannot be answered, with the reason for the user."""


class Unsupported(Exception):
    """Records this reader does not know how to read."""


# ---------------------------------------------------------------- protocol buffers


def varint(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, at
        if shift > 63:
            raise ValueError("varint")


def decode(data):
    """The fields of one record as {number: [values]}: whole numbers, or the
    bytes of a text or an inner record. Raises ValueError for anything that
    is not a whole record."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError("not bytes")
    data = bytes(data)
    found, at, end = {}, 0, len(data)
    try:
        while at < end:
            key, at = varint(data, at)
            number, kind = key >> 3, key & 7
            if number == 0:
                raise ValueError("field 0")
            if kind == 0:
                value, at = varint(data, at)
            elif kind == 2:
                length, at = varint(data, at)
                if at + length > end:
                    raise ValueError("length")
                value = data[at:at + length]
                at += length
            elif kind == 1:
                value, at = data[at:at + 8], at + 8
            elif kind == 5:
                value, at = data[at:at + 4], at + 4
            else:
                raise ValueError("wire type")
            found.setdefault(number, []).append(value)
    except IndexError:
        raise ValueError("truncated")
    if at != end:
        raise ValueError("truncated")
    return found


def first(record, number):
    values = record.get(number)
    return values[0] if values else None


def inner(record, number):
    """An inner record, {} when there is none. Raises Unsupported when the
    field is there but is not a record."""
    value = first(record, number)
    if value is None:
        return {}
    if not isinstance(value, bytes):
        raise Unsupported("字段 %d 不是子记录" % number)
    try:
        return decode(value)
    except ValueError:
        raise Unsupported("字段 %d 不是子记录" % number)


def number(record, field):
    value = first(record, field)
    if value is None:
        return 0
    if not isinstance(value, int):
        raise Unsupported("字段 %d 不是数字" % field)
    return value


def text(record, field):
    """A text field, "" when it is not there. Raises Unsupported for bytes
    that are not text, so that nothing undecodable is passed on."""
    value = first(record, field)
    if value is None:
        return ""
    if not isinstance(value, bytes):
        raise Unsupported("字段 %d 不是文本" % field)
    try:
        decoded = value.decode("utf-8")
    except UnicodeDecodeError:
        raise Unsupported("字段 %d 不是文本" % field)
    # Control characters (as of a terminal's colours) carry nothing to read.
    return CONTROL.sub("", decoded)


# ---------------------------------------------------------------- the app


def read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def hubs(home):
    """What running and past Antigravity processes of the home wrote, newest
    first, as (hub, alive)."""
    paths = glob.glob(str(home / HUBS))
    paths.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    found = []
    for path in paths:
        hub = read_json(path)
        if not hub:
            continue
        pid = hub.get("pid")
        running = isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and alive(pid)
        found.append((hub, running))
    return found


def app_running(home):
    return any(running for _, running in hubs(home))


def agentapi_paths(home):
    paths = [home / AGENTAPI]
    own = Path(os.path.expanduser("~")) / AGENTAPI
    if own not in paths:
        paths.append(own)
    return paths


def app_version(home):
    """The version of Antigravity that keeps this home, "" when nothing
    says: what its running (or last) process wrote, else the release its
    command line starts."""
    for hub, _ in hubs(home):
        version = hub.get("lsVersion")
        if isinstance(version, str) and VERSION.match(version.strip()):
            return version.strip()
    for path in agentapi_paths(home):
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                found = RELEASE.search(stream.read(4096))
        except OSError:
            continue
        if found:
            return found.group(1)
    return ""


# ---------------------------------------------------------------- the list


def file_state(path):
    try:
        status = os.stat(path)
    except OSError:
        return (0, 0)
    return (status.st_size, status.st_mtime_ns)


def database_state(path):
    """What changes when a database (with its write-ahead log) changes. An
    empty log, as opening the database for reading leaves, changes nothing."""
    log = file_state(str(path) + "-wal")
    return file_state(path) + (log if log[0] else (0, 0))


def open_database(path):
    return sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(str(path)), uri=True, timeout=1)


def unix_time(value):
    """Seconds since 1970 of Antigravity's time text, such as
    2026-12-11 09:54:17.5451119+00:00; 0 when it is not one."""
    if not isinstance(value, str):
        return 0.0
    found = re.match(r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", value.strip())
    if not found:
        return 0.0
    year, month, day, hour, minute, second = (int(found.group(i)) for i in range(1, 7))
    try:
        seconds = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))
    except (ValueError, OverflowError):
        return 0.0
    fraction = float("0." + found.group(7)) if found.group(7) else 0.0
    zone = found.group(8)
    if zone and zone != "Z":
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        seconds -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return seconds + fraction


def folder_of(uri):
    """The folder of a file:// address, "" for anything else."""
    if not isinstance(uri, str):
        return ""
    parsed = urllib.parse.urlparse(uri)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return ""
    path = urllib.parse.unquote(parsed.path)
    return os.path.normpath(path) if path.startswith("/") else ""


def inside(path, folder):
    folder = os.path.normpath(folder)
    return path == folder or path.startswith(folder.rstrip("/") + "/")


# The summaries read last, per home: (state, rows).
SUMMARY_CACHE = {}


def summaries(home):
    """Every conversation of the home's list, as dicts; [] when there is no
    list. Read again only when the list changed."""
    path = home / SUMMARIES
    state = database_state(path)
    cached = SUMMARY_CACHE.get(str(home))
    if cached and cached[0] == state:
        return cached[1]
    if state[0] == 0:
        return []
    try:
        database = open_database(path)
    except sqlite3.Error:
        return []
    rows = []
    try:
        database.row_factory = sqlite3.Row
        columns = {row[1] for row in database.execute("pragma table_info(conversation_summaries)")}
        if "conversation_id" not in columns:
            return []
        for row in database.execute("select * from conversation_summaries"):
            item = dict(row)
            conversation = item.get("conversation_id")
            if not isinstance(conversation, str) or not ID.match(conversation):
                continue
            if item.get("parent_conversation_id") or (item.get("nesting_depth") or 0) > 0:
                continue  # A subagent's conversation belongs to the one that started it.
            try:
                uris = json.loads(item.get("workspace_uris") or "[]")
            except ValueError:
                uris = []
            folders = [f for f in (folder_of(u) for u in (uris if isinstance(uris, list) else [])) if f]
            title = item.get("title") if isinstance(item.get("title"), str) else ""
            preview = item.get("preview") if isinstance(item.get("preview"), str) else ""
            rows.append({
                "id": conversation,
                "title": " ".join((title.strip() or preview.strip()).split())[:200],
                "folders": folders,
                "updated_at": max(unix_time(item.get("last_modified_time")), unix_time(item.get("last_user_input_time"))),
                "status": item.get("status") or "",
                "steps": item.get("step_count") or 0,
            })
    except sqlite3.Error:
        return cached[1] if cached else []
    finally:
        database.close()
    SUMMARY_CACHE[str(home)] = (state, rows)
    return rows


def summary_of(home, conversation):
    for row in summaries(home):
        if row["id"] == conversation:
            return row
    return None


def list_conversations(home, workspaces):
    folders = [os.path.normpath(w) for w in (workspaces or []) if isinstance(w, str) and w.startswith("/")]
    running = app_running(home)
    found = []
    for row in summaries(home):
        workspace = next((f for f in row["folders"] if any(inside(f, w) for w in folders)), "")
        if not workspace:
            continue
        found.append({"id": row["id"], "source": SOURCE, "also": "", "title": row["title"], "workspace": workspace,
                      "updated_at": row["updated_at"], "running": running and row["status"] in RUNNING_STATUSES,
                      "archived": False})
    found.sort(key=lambda item: item["updated_at"], reverse=True)
    return {"conversations": found}


# ---------------------------------------------------------------- one conversation


def trim_bytes(value, limit):
    """value cut to at most limit bytes of UTF-8, and whether it was cut."""
    data = value.encode("utf-8")
    if len(data) <= limit:
        return value, False
    return data[:limit].decode("utf-8", errors="ignore"), True


def tool_detail(name, arguments):
    """A line that says what a tool call did, from its arguments; never the
    contents of a file."""
    try:
        values = json.loads(arguments) if arguments else {}
    except ValueError:
        return ""
    if not isinstance(values, dict):
        return ""
    if isinstance(values.get("ServerName"), str) and isinstance(values.get("ToolName"), str):
        detail = values["ServerName"] + " / " + values["ToolName"]
    else:
        detail = next((values[k] for k in DETAIL_KEYS if isinstance(values.get(k), str) and values[k].strip()), "")
    return detail.strip()[:DETAIL_CHARS]


def tool_call(record):
    """(id, name, arguments) of a ChatToolCall record."""
    return text(record, CALL_ID), text(record, CALL_NAME), text(record, CALL_ARGUMENTS)


def new_turn(identifier, prompt):
    prompt, cut = trim_bytes(prompt, PROMPT_BYTES)
    return {"id": identifier, "prompt": prompt, "text": "", "tools": [], "status": "completed", "error": "",
            "truncated": cut, "_parts": [], "_calls": {}, "_last": STATUS_DONE, "_failed": False, "_waiting": False}


def add_tool(turn, call, name, arguments, status):
    if call and call in turn["_calls"]:
        entry = turn["_calls"][call]
        if status:
            entry["status"] = status
        return
    if len(turn["tools"]) >= TOOLS_PER_TURN:
        turn["truncated"] = True
        return
    entry = {"id": call or "tool-%d" % len(turn["tools"]), "name": (name or "tool")[:120],
             "detail": tool_detail(name, arguments), "status": status or "pending"}
    turn["tools"].append(entry)
    if call:
        turn["_calls"][call] = entry


def user_prompt(record):
    prompt = text(record, INPUT_RESPONSE) or text(record, INPUT_QUERY)
    if not prompt:
        items = []
        for value in record.get(INPUT_ITEMS, []):
            try:
                item = decode(value)
            except ValueError:
                raise Unsupported("消息片段无法解码")
            items.append(text(item, ITEM_TEXT))
        prompt = "".join(items)
    if not prompt.strip() and (record.get(INPUT_IMAGES) or record.get(INPUT_MEDIA)):
        prompt = "（图片）"
    return prompt


def read_steps(path):
    """The rows of a conversation's steps table, in order."""
    try:
        database = open_database(path)
    except sqlite3.Error:
        raise Unsupported("无法打开对话记录")
    try:
        if not database.execute("select count(*) from sqlite_master").fetchone()[0]:
            return []  # Just created; Antigravity has not written to it yet.
        columns = {row[1] for row in database.execute("pragma table_info(steps)")}
        if not {"idx", "step_type", "status", "step_payload"} <= columns:
            raise Unsupported("步骤表结构已变化")
        form = "step_format" if "step_format" in columns else "0"
        return database.execute("select idx, step_type, status, step_payload, %s from steps order by idx" % form).fetchall()
    except sqlite3.Error:
        raise Unsupported("无法读取步骤表")
    finally:
        database.close()


def read_step(kind, status, payload, form):
    """What one step says, as an event to apply: ("prompt", text),
    ("answer", text, [calls]), ("error", text) or ("step", None), each with
    the step's status and its own tool call (or None) as the last two
    entries; None for a step with nothing to show. Raises Unsupported for a
    step that is not as Antigravity 2.35 writes it."""
    if form not in (0, None):
        raise Unsupported("记录格式 %s" % form)
    try:
        step = decode(payload)
    except ValueError:
        raise Unsupported("无法解码")
    if number(step, STEP_TYPE) != kind:
        raise Unsupported("类型与记录不一致")
    state = number(step, STEP_STATUS) or status
    metadata = inner(step, STEP_METADATA)
    own = tool_call(inner(metadata, META_TOOL_CALL)) if META_TOOL_CALL in metadata else None
    if kind == TYPE_USER_INPUT:
        if STEP_USER_INPUT not in step:
            raise Unsupported("用户消息缺少字段 %d" % STEP_USER_INPUT)
        return ("prompt", user_prompt(inner(step, STEP_USER_INPUT)), state, None)
    if kind == TYPE_SYSTEM_MESSAGE:
        system = inner(step, STEP_SYSTEM_MESSAGE)
        message = inner(system, SYSTEM_AGENT_MESSAGE)
        sender, content = text(message, MESSAGE_SENDER), text(message, MESSAGE_CONTENT)
        if not message or number(message, MESSAGE_HIDDEN) or sender == SYSTEM_SENDER or not content.strip():
            return None
        if text(system, SYSTEM_EVENT_TYPE):
            # One of its background tasks says what became of it: an
            # activity of the turn, not a message.
            return ("task",) + task_notice(system, sender, content) + (state, None)
        # A message given to the conversation from outside, by agentapi
        # send-message: the phone's own messages come this way.
        return ("prompt", content, state, None)
    if kind == TYPE_PLANNER_RESPONSE:
        if STEP_PLANNER_RESPONSE not in step:
            raise Unsupported("回复缺少字段 %d" % STEP_PLANNER_RESPONSE)
        answer = inner(step, STEP_PLANNER_RESPONSE)
        words = text(answer, ANSWER_MODIFIED) or text(answer, ANSWER_RESPONSE)
        calls = []
        for value in answer.get(ANSWER_TOOL_CALLS, []):
            try:
                calls.append(tool_call(decode(value)))
            except ValueError:
                raise Unsupported("工具调用无法解码")
        return ("answer", words.strip(), calls, state, own)
    if kind == TYPE_ERROR_MESSAGE:
        details = inner(inner(step, STEP_ERROR_MESSAGE), ERROR_DETAILS)
        message = text(details, ERROR_USER_MESSAGE) or text(details, ERROR_SHORT)
        return ("error", message.strip()[:2000], state, own)
    return ("step", None, state, own)


def signed(value):
    """An int32 or int64 field as written: a negative number comes as its
    64-bit two's complement."""
    return value - (1 << 64) if value >= 1 << 63 else value


def task_notice(system, sender, content):
    """(id, detail, status) of a background task's notice: which task, that
    it finished or fired, its exit code and the start of its command. What
    the command printed is never passed on."""
    found = TASK_ID.match(content)
    label = (sender or (found.group(1) if found else "")).rsplit("/", 1)[-1]
    label = label if LABEL.match(label) else ""
    command, code = "", None
    render = inner(system, SYSTEM_RENDER)
    for value in render.get(RENDER_BLOCKS, []):
        try:
            block = decode(value)
        except ValueError:
            raise Unsupported("后台任务通知无法解码")
        if BLOCK_TERMINAL in block:
            terminal = inner(block, BLOCK_TERMINAL)
            command = command or text(terminal, TERMINAL_COMMAND)
            if code is None and TERMINAL_EXIT in terminal:
                code = signed(number(terminal, TERMINAL_EXIT))
    if code is None:
        exited = EXIT_CODE.search(content)
        code = int(exited.group(1)) if exited else None
    finished = code is not None or bool(found) or " finished" in content
    parts = [" ".join(p for p in (label, "完成" if finished else "触发") if p)]
    if code is not None:
        parts.append("退出码 %d" % code)
    head = " ".join(command.split())
    if not head and code is None:
        head = " ".join(text(render, RENDER_TITLE).split())  # As "15s timer: Timer has expired".
    if head:
        parts.append(head[:80] + ("…" if len(head) > 80 else ""))
    status = "failed" if code not in (None, 0) else "completed"
    return (label or TASK_NAME, " · ".join(parts), status)


def add_activity(turn, identifier, name, detail, status):
    """An activity of the turn that is not one of the model's tool calls."""
    if len(turn["tools"]) >= TOOLS_PER_TURN:
        turn["truncated"] = True
        return
    turn["tools"].append({"id": identifier, "name": name, "detail": detail[:DETAIL_CHARS], "status": status})


def parse_conversation(path, running):
    """The turns of one conversation database. A step that cannot be read
    leaves a note where it was; raises Unsupported when the table cannot be
    read or too many steps cannot."""
    turns, turn, read, bad, noted, reason = [], None, 0, 0, False, ""
    for index, kind, status, payload, form in read_steps(path):
        if payload is None:
            continue  # Still being written.
        read += 1
        identifier = "step-%s" % index
        try:
            event = read_step(kind, status, payload, form)
        except Unsupported as problem:
            bad += 1
            reason = reason or "第 %s 步：%s" % (index, problem)
            if kind in (TYPE_USER_INPUT, TYPE_SYSTEM_MESSAGE):
                turn = new_turn(identifier, STEP_NOTE)
                turns.append(turn)
            elif not noted:
                if turn is None:
                    turn = new_turn(identifier, "")
                    turns.append(turn)
                turn["_parts"].append(STEP_NOTE)
            noted = True
            continue
        if event is None:
            continue
        noted = False
        what, state, own = event[0], event[-2], event[-1]
        if what == "prompt":
            turn = new_turn(identifier, event[1])
            turns.append(turn)
            continue
        if turn is None:
            if what == "step" and own is None:
                continue
            turn = new_turn(identifier, "")
            turns.append(turn)
        if what == "task":
            # Before the first turn it gets a turn of its own, with no
            # message, which the phone draws without a bubble.
            add_activity(turn, "task-" + identifier, TASK_NAME, event[2], event[3])
            continue
        if what == "answer":
            if event[1]:
                turn["_parts"].append(event[1])
            if event[1] or event[2]:
                # Antigravity retries a failed request by itself ("API error
                # (attempt 2): ..."); an answer after the error means it
                # recovered, and its window shows no error either.
                turn["_failed"] = False
                turn["error"] = ""
            for call_id, name, arguments in event[2]:
                add_tool(turn, call_id, name, arguments, "")
        elif what == "error" and event[1]:
            turn["error"] = event[1]
            turn["_failed"] = True
        if own is not None:
            add_tool(turn, own[0], own[1], own[2], TOOL_STATUS.get(state, ""))
        turn["_last"] = state
        if state == STATUS_WAITING:
            turn["_waiting"] = True
    if bad and bad > read * BAD_STEP_SHARE:
        raise Unsupported("%d/%d 步无法解析，%s" % (bad, read, reason))
    for position, turn in enumerate(turns):
        reply, cut = trim_bytes("\n\n".join(turn.pop("_parts")), REPLY_BYTES)
        turn["text"] = reply
        turn["truncated"] = turn["truncated"] or cut
        last, failed, waiting = turn.pop("_last"), turn.pop("_failed"), turn.pop("_waiting")
        turn.pop("_calls")
        if running and position == len(turns) - 1:
            turn["status"] = "running"
            if waiting and last == STATUS_WAITING:
                turn["error"] = turn["error"] or WAITING_NOTE
        elif last in (STATUS_CANCELED, STATUS_INTERRUPTED):
            turn["status"] = "stopped"
        elif failed:
            turn["status"] = "failed"
    return turns


def bound_history(turns):
    """Drops the oldest turns until the history fits one answer."""
    truncated = False
    while len(turns) > 1 and len(json.dumps(turns, ensure_ascii=False).encode("utf-8")) > HISTORY_BYTES:
        turns = turns[1:]
        truncated = True
    return turns, truncated


# Conversations parsed last: path -> (token, turns, truncated).
PARSED = OrderedDict()
PARSED_KEEP = 8


def read_conversation(home, conversation, known=None):
    if not isinstance(conversation, str) or not ID.match(conversation) or "/" in conversation or conversation.startswith("."):
        raise Refused("没有这个会话")
    summary = summary_of(home, conversation)
    path = home / CONVERSATIONS / (conversation + ".db")
    if summary is None and not path.exists():
        raise Refused("没有这个会话")
    summary = summary or {"title": "", "folders": [], "updated_at": 0.0, "status": ""}
    running = app_running(home) and summary["status"] in RUNNING_STATUSES
    version = app_version(home)
    seed = json.dumps([PARSER, version, running, database_state(path), summary["title"], summary["updated_at"]])
    token = "p%s-%s" % (PARSER, hashlib.sha256(seed.encode()).hexdigest()[:32])
    answer = {"id": conversation, "token": token, "title": summary["title"] or "Antigravity",
              "source": SOURCE, "workspace": summary["folders"][0] if summary["folders"] else "",
              "updated_at": summary["updated_at"], "running": running, "truncated": False}
    if isinstance(known, str) and known == token:
        answer["unchanged"] = True
        return answer
    cached = PARSED.get(str(path))
    if cached and cached[0] == token:
        turns, truncated = cached[1], cached[2]
    else:
        try:
            turns = parse_conversation(path, running) if path.exists() else []
        except Unsupported as problem:
            # Why, for the user to show: where and which field, never what
            # the conversation says.
            why = "，".join(p for p in ("Antigravity " + version if version else "", str(problem)) if p)
            turns = [{"id": "unsupported", "prompt": "", "text": "%s（%s）" % (UNSUPPORTED_TEXT, why), "tools": [], "status": "completed",
                      "error": "", "truncated": False}]
        turns, truncated = bound_history(turns)
        PARSED[str(path)] = (token, turns, truncated)
        PARSED.move_to_end(str(path))
        while len(PARSED) > PARSED_KEEP:
            PARSED.popitem(last=False)
    answer["turns"] = turns
    answer["truncated"] = truncated
    return answer


# ---------------------------------------------------------------- continuing


def agentapi(home):
    for path in agentapi_paths(home):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return str(path)
    raise Refused("找不到 Antigravity 的命令行程序 agentapi，请先在电脑上打开一次 Antigravity")


def live_hub(home):
    """The newest hub of a running Antigravity of the home that names a
    port and a token, None when it does not run."""
    for hub, running in hubs(home):
        token = hub.get("csrfToken")
        ports = [p for p in (hub.get("httpPort"), hub.get("httpsPort"))
                 if isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536]
        if running and ports and isinstance(token, str) and token:
            return hub
    return None


def failure_reason(output, errors, secret):
    """Why agentapi failed, in one line: the error of the JSON it printed,
    else its last line that is more than a bracket. The token is never
    repeated."""
    reason = ""
    for whole in (output, errors, output + "\n" + errors):
        try:
            data = json.loads(whole)
        except ValueError:
            continue
        if isinstance(data, dict):
            found = data.get("error") or data.get("message")
            if isinstance(found, dict):
                found = found.get("message") or found.get("error")
            if isinstance(found, str) and found.strip():
                reason = found.strip()
                break
    if not reason:
        lines = [line.strip() for line in (errors + "\n" + output).splitlines() if line.strip().strip("{}[](),")]
        reason = lines[-1] if lines else ""
    if secret:
        reason = reason.replace(secret, "***")
    return " ".join(reason.split())[:300]


def connection_failure(reason):
    """Whether agentapi could not reach the app at the address, or spoke
    the wrong protocol to it: worth trying the other port."""
    reason = reason.lower()
    return any(word in reason for word in CONNECTION_WORDS)


def run_agentapi(home, arguments, folder=None):
    """agentapi run for the home's running Antigravity. It does not look
    for the app itself: it takes the language server's address (host:port,
    no scheme) and its CSRF token from the environment. Which of the hub's
    two ports it wants is not known; the plain one is tried first and the
    TLS one after a failure to connect."""
    hub = live_hub(home)
    if hub is None:
        raise Refused(NOT_RUNNING)
    token = hub["csrfToken"]
    ports = []
    for port in (hub.get("httpPort"), hub.get("httpsPort")):
        if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536 and port not in ports:
            ports.append(port)
    program = agentapi(home)
    reason = ""
    for attempt, port in enumerate(ports):
        environment = dict(os.environ)
        environment.update({"HOME": str(home), "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:%d" % port,
                            "ANTIGRAVITY_CSRF_TOKEN": token})
        try:
            done = subprocess.run([program] + arguments, cwd=folder if folder and os.path.isdir(folder) else None,
                                  env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=SEND_SECONDS)
        except subprocess.TimeoutExpired:
            raise Refused("Antigravity 没有及时回应，请在电脑上的 Antigravity 窗口中查看")
        except OSError:
            raise Refused("无法运行 Antigravity 的命令行程序 agentapi")
        output = done.stdout.decode("utf-8", errors="replace")
        if done.returncode == 0:
            return output
        reason = failure_reason(output, done.stderr.decode("utf-8", errors="replace"), token) or "exit %d" % done.returncode
        if attempt + 1 < len(ports) and connection_failure(reason):
            continue
        break
    raise Refused("Antigravity 没有接受这条消息：" + reason)


def message_text(value):
    if not isinstance(value, str) or not value.strip():
        raise Refused("消息是空的")
    if len(value.encode("utf-8")) > PROMPT_BYTES:
        raise Refused("消息超过 32 KiB")
    # Antigravity's command line would take a leading dash for an option.
    return " " + value if value.startswith("-") else value


def known_conversations(home):
    return {Path(p).stem for p in glob.glob(str(home / CONVERSATIONS / "*.db"))} | {row["id"] for row in summaries(home)}


def send(home, arguments):
    content = message_text(arguments.get("text"))
    source = arguments.get("source")
    if source not in (None, "", SOURCE):
        raise Refused("Antigravity 只有桌面版的对话")
    conversation = arguments.get("id") or ""
    if live_hub(home) is None:
        raise Refused(NOT_RUNNING)
    if conversation:
        if not isinstance(conversation, str) or not ID.match(conversation):
            raise Refused("没有这个会话")
        if conversation not in known_conversations(home):
            raise Refused("没有这个会话")
        run_agentapi(home, ["send-message", conversation, content])
        SUMMARY_CACHE.pop(str(home), None)
        return read_conversation(home, conversation)
    workspace = arguments.get("workspace") if isinstance(arguments.get("workspace"), str) else ""
    before = known_conversations(home)
    output = run_agentapi(home, ["new-conversation", content], workspace)
    found = [match for match in UUID.findall(output) if match not in before]
    deadline = time.monotonic() + NEW_CONVERSATION_WAIT
    while not found:
        SUMMARY_CACHE.pop(str(home), None)
        found = sorted(known_conversations(home) - before)
        if found or time.monotonic() > deadline:
            break
        time.sleep(0.3)
    if not found or not ID.match(found[0]):
        raise Refused("Antigravity 没有说明新对话的编号，请在电脑上的 Antigravity 窗口中查看")
    conversation = found[0]
    while conversation not in known_conversations(home) and time.monotonic() < deadline:
        time.sleep(0.3)
        SUMMARY_CACHE.pop(str(home), None)
    if conversation not in known_conversations(home):
        # Started, but not written down yet: the next read shows it.
        return {"id": conversation, "token": "new-" + conversation, "title": "Antigravity", "source": SOURCE,
                "workspace": workspace, "updated_at": time.time(), "running": True, "truncated": False,
                "turns": [{"id": "new", "prompt": trim_bytes(content.lstrip(), PROMPT_BYTES)[0], "text": "", "tools": [],
                           "status": "queued", "error": "", "truncated": False}]}
    SUMMARY_CACHE.pop(str(home), None)
    return read_conversation(home, conversation)


# ---------------------------------------------------------------- JSON-RPC


def account_home(arguments):
    account = arguments.get("account") if isinstance(arguments, dict) else None
    home = account.get("home") if isinstance(account, dict) else None
    if not isinstance(home, str) or not home.startswith("/"):
        return None
    return Path(home)


def handle_call(params):
    name = params.get("name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    if name not in [item["name"] for item in TOOLS]:
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool: %s" % name}]}
    home = account_home(arguments)
    if home is None:
        return {"isError": True, "content": [{"type": "text", "text": "account.home must be an absolute path"}]}
    try:
        if name == "conversations_list":
            payload = list_conversations(home, arguments.get("workspaces"))
        elif name == "conversation_read":
            payload = read_conversation(home, arguments.get("id"), arguments.get("known"))
        elif name == "conversation_send":
            payload = send(home, arguments)
        elif name == "conversation_stop":
            raise Refused(NO_STOP)
        else:
            raise Refused(NO_RESPOND)
    except Refused as refusal:
        return {"isError": True, "content": [{"type": "text", "text": str(refusal)}]}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "antigravity-app", "version": "0.2.3"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return handle_call(params)
    if method == "ping":
        return {}
    return None


def main():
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
        except Exception as failure:  # One bad call must not stop the program.
            result = {"isError": True, "content": [{"type": "text", "text": "adapter error: %s" % type(failure).__name__}]}
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

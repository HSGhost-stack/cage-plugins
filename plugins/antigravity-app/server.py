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
        written by a running Antigravity: its version, process, the port
        of its language server on 127.0.0.1 and the CSRF token that server
        asks for (sent to it only, never passed on).

While the app runs, its language server is asked (Connect, JSON over
HTTP, on 127.0.0.1 only) first:

  LanguageServerService/GetCascadeTrajectory
        the steps of a conversation as they are now, answer in progress
        included; the same steps the database keeps, read the same way.
  LanguageServerService/SendUserCascadeMessage
        a message of the user's, as one typed in the app's own window.
  ConversationService/CreateConversation (or, outside a project,
  LanguageServerService/StartCascade and then a message)
        a new conversation.

When one of these cannot be had, the database is read, and messages go
through Antigravity's own command line (~/.gemini/antigravity/bin/agentapi:
send-message, new-conversation), given the same address and token in its
environment. This program never starts the app.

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
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from pathlib import Path

SOURCE = "desktop"
# Antigravity versions whose conversation records this reader was checked
# against, by major.minor. A record only: every version is read, held to
# the checks of each step.
VERIFIED_VERSIONS = ("2.35", "2.36")
# Changes when the reading below changes, so that tokens of an older
# reading are not taken as current.
PARSER = "4"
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
RUNNING_NUMBERS = {2, 3, 4}

# The running app's language server (Connect, JSON). Method and field names
# are those of the message definitions Antigravity 2.35.2 carries; the
# conversation service is the one its own "conversations" skill documents.
LANGUAGE_SERVER = "/exa.language_server_pb.LanguageServerService/"
CONVERSATION_SERVICES = ("/product.v1.ConversationService/", "/jetski.product.v1.ConversationService/")
CSRF_HEADERS = ("x-codeium-csrf-token", "x-antigravity-csrf-token")
VERBOSITY = "CLIENT_TRAJECTORY_VERBOSITY_PROD_UI"
NO_PROJECT = ("", "outside-of-project")
READ_SECONDS = 8
TRAJECTORY_BYTES = 64 << 20
STEP_PAGES = 20
# Straight to 127.0.0.1, never through a proxy the environment names.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# What the phone sent through the command line, which Antigravity keeps as
# a message from outside the conversation: hashes only, in this program's
# own cache, to show those as the user's again.
SENT_KEEP = 50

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
STATUS_NAMES = {"UNSPECIFIED": 0, "PENDING": 1, "RUNNING": 2, "DONE": 3, "INVALID": 4, "CLEARED": 5, "CANCELED": 6,
                "ERROR": 7, "GENERATING": 8, "WAITING": 9, "QUEUED": 11, "INTERRUPTED": 12}
TYPE_NAMES = {"USER_INPUT": TYPE_USER_INPUT, "PLANNER_RESPONSE": TYPE_PLANNER_RESPONSE, "ERROR_MESSAGE": TYPE_ERROR_MESSAGE,
              "SYSTEM_MESSAGE": TYPE_SYSTEM_MESSAGE, "GENERIC": TYPE_GENERIC}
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
SYSTEM_MESSAGE_TEXT, SYSTEM_EVENT_TYPE, SYSTEM_AGENT_MESSAGE, MESSAGE_SENDER, MESSAGE_CONTENT, MESSAGE_HIDDEN = 1, 3, 4, 3, 4, 11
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
          "text": {"type": "string"}, "request_id": {"type": "string"},
          "model": {"type": "string", "minLength": 1, "maxLength": 128}}, ["id", "text"]),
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
                "project": item.get("project_id") if isinstance(item.get("project_id"), str) else "",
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


def read_step(kind, status, payload, form, mine=frozenset()):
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
        if mine:
            # What the phone sent through the command line, whatever the
            # app made of its sender: the user's message.
            whole = text(system, SYSTEM_MESSAGE_TEXT)
            for candidate in (content, whole.split("\n", 1)[1] if "\n" in whole else ""):
                if candidate.strip() and sent_hash(candidate) in mine:
                    return ("prompt", candidate.strip(), state, None)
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


def parse_conversation(path, running, mine=frozenset()):
    """The turns of one conversation database; see parse_rows."""
    return parse_rows(read_steps(path), running, mine)


def parse_rows(rows, running, mine=frozenset()):
    """The turns of a conversation's steps, as (index, type, status,
    payload, format). A step that cannot be read leaves a note where it
    was; raises Unsupported when too many steps cannot."""
    turns, turn, read, bad, noted, reason = [], None, 0, 0, False, ""
    for index, kind, status, payload, form in rows:
        if payload is None:
            continue  # Still being written.
        read += 1
        identifier = "step-%s" % index
        try:
            event = read_step(kind, status, payload, form, mine)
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


# ---------------------------------------------------------------- the running app


class Unreachable(Exception):
    """The language server did not take the call: it may not have the
    method, or may not answer at all. Worth another way."""


class NoAnswer(Exception):
    """The call went out but no answer came back in time: it may have been
    done, so it is not tried another way."""


def rpc(hub, path, body, timeout=READ_SECONDS):
    """One Connect call (JSON) to the running app's language server, its
    answer as a dict. The token goes in the request headers only."""
    port = hub.get("httpPort")
    if not isinstance(port, int) or isinstance(port, bool) or not 0 < port < 65536:
        raise Unreachable("no port")
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
    for name in CSRF_HEADERS:
        headers[name] = hub["csrfToken"]
    request = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers=headers)
    try:
        with OPENER.open(request, timeout=timeout) as response:
            data = response.read(TRAJECTORY_BYTES + 1)
    except urllib.error.HTTPError as failure:
        reason = ""
        try:
            detail = json.loads(failure.read(1 << 16) or b"{}")
        except (OSError, ValueError):
            detail = {}
        if isinstance(detail, dict):
            reason = detail.get("code") or detail.get("message") or ""
        raise Unreachable(("HTTP %d %s" % (failure.code, reason if isinstance(reason, str) else "")).strip())
    except (socket.timeout, TimeoutError):
        raise NoAnswer()
    except (urllib.error.URLError, OSError) as failure:
        if isinstance(getattr(failure, "reason", None), (socket.timeout, TimeoutError)):
            raise NoAnswer()
        raise Unreachable("unreachable")
    if len(data) > TRAJECTORY_BYTES:
        raise Unreachable("answer too large")
    try:
        answer = json.loads(data or b"{}")
    except ValueError:
        raise Unreachable("not JSON")
    if not isinstance(answer, dict):
        raise Unreachable("not an object")
    return answer


# How a step the language server gives as JSON maps onto the numbered
# fields of the same record in a conversation's database, for the fields
# read_step reads: (number, kind), kind a nested map for an inner record.
CALL_JSON = {"id": (CALL_ID, "text"), "name": (CALL_NAME, "text"), "argumentsJson": (CALL_ARGUMENTS, "text")}
STEP_JSON = {
    "type": (STEP_TYPE, "type"),
    "status": (STEP_STATUS, "status"),
    "metadata": (STEP_METADATA, {"toolCall": (META_TOOL_CALL, CALL_JSON)}),
    "userInput": (STEP_USER_INPUT, {"query": (INPUT_QUERY, "text"), "userResponse": (INPUT_RESPONSE, "text"),
                                    "items": (INPUT_ITEMS, {"text": (ITEM_TEXT, "text")}),
                                    "images": (INPUT_IMAGES, {}), "media": (INPUT_MEDIA, {})}),
    "plannerResponse": (STEP_PLANNER_RESPONSE, {"response": (ANSWER_RESPONSE, "text"), "modifiedResponse": (ANSWER_MODIFIED, "text"),
                                                "toolCalls": (ANSWER_TOOL_CALLS, CALL_JSON)}),
    "errorMessage": (STEP_ERROR_MESSAGE, {"error": (ERROR_DETAILS, {"userErrorMessage": (ERROR_USER_MESSAGE, "text"),
                                                                    "shortError": (ERROR_SHORT, "text")})}),
    "systemMessage": (STEP_SYSTEM_MESSAGE, {
        "message": (SYSTEM_MESSAGE_TEXT, "text"),
        "eventType": (SYSTEM_EVENT_TYPE, "text"),
        "agentMessage": (SYSTEM_AGENT_MESSAGE, {"sender": (MESSAGE_SENDER, "text"), "content": (MESSAGE_CONTENT, "text"),
                                                "hideFromUser": (MESSAGE_HIDDEN, "flag")}),
        "renderInfo": (SYSTEM_RENDER, {"title": (RENDER_TITLE, "text"), "contentBlocks": (RENDER_BLOCKS, {
            "terminal": (BLOCK_TERMINAL, {"command": (TERMINAL_COMMAND, "text"), "exitCode": (TERMINAL_EXIT, "whole")})})}),
    }),
}


def put_varint(value):
    if value < 0:
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if not value:
            out.append(byte)
            return bytes(out)
        out.append(byte | 0x80)


def json_key(name):
    return name.replace("_", "").lower()


def enum_number(value, names, prefix):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.startswith(prefix):
            return names.get(value[len(prefix):], 0)
        if value.isdigit():
            return int(value)
    raise Unreachable("enum")


def encode_json(value, schema):
    """A JSON record as the protocol buffer bytes of its known fields.
    Raises Unreachable for a record not shaped as expected."""
    if not isinstance(value, dict):
        raise Unreachable("not a record")
    keys = {json_key(name): name for name in schema}
    out = bytearray()
    for name, item in value.items():
        known = keys.get(json_key(name)) if isinstance(name, str) else None
        if known is None:
            continue
        field, kind = schema[known]
        for one in (item if isinstance(item, list) else [item]):
            if isinstance(kind, dict):
                inner_bytes = encode_json(one, kind)
                out += put_varint(field << 3 | 2) + put_varint(len(inner_bytes)) + inner_bytes
            elif kind == "text":
                if not isinstance(one, str):
                    raise Unreachable("text")
                data = one.encode("utf-8")
                out += put_varint(field << 3 | 2) + put_varint(len(data)) + data
            elif kind == "flag":
                out += put_varint(field << 3) + put_varint(1 if one is True else 0)
            elif kind == "whole":
                if isinstance(one, str) and re.match(r"^-?\d{1,19}$", one):
                    one = int(one)
                if not isinstance(one, int) or isinstance(one, bool):
                    raise Unreachable("number")
                out += put_varint(field << 3) + put_varint(one)
            elif kind == "type":
                out += put_varint(field << 3) + put_varint(enum_number(one, TYPE_NAMES, "CORTEX_STEP_TYPE_"))
            elif kind == "status":
                out += put_varint(field << 3) + put_varint(enum_number(one, STATUS_NAMES, "CORTEX_STEP_STATUS_"))
    return bytes(out)


def json_rows(steps):
    """The steps the language server gave, as rows of a steps table."""
    rows = []
    for index, step in enumerate(steps):
        if not isinstance(step, dict) or "type" not in step:
            raise Unreachable("step without a type")
        kind = enum_number(step["type"], TYPE_NAMES, "CORTEX_STEP_TYPE_")
        status = enum_number(step.get("status", 0), STATUS_NAMES, "CORTEX_STEP_STATUS_")
        rows.append((index, kind, status, encode_json(step, STEP_JSON), 0))
    return rows


def live_steps(hub, conversation):
    """The steps of a conversation as the running app has them now, and
    whether it runs. Raises Unreachable or NoAnswer when it cannot tell."""
    answer = rpc(hub, LANGUAGE_SERVER + "GetCascadeTrajectory", {"cascadeId": conversation, "verbosity": VERBOSITY})
    trajectory = answer.get("trajectory")
    steps = trajectory.get("steps", []) if isinstance(trajectory, dict) else None
    if not isinstance(steps, list):
        raise Unreachable("no trajectory")
    steps = list(steps)
    total = answer.get("numTotalSteps", 0)
    total = int(total) if isinstance(total, (int, str)) and str(total).isdigit() else 0
    for _ in range(STEP_PAGES):
        if len(steps) >= total:
            break
        more = rpc(hub, LANGUAGE_SERVER + "GetCascadeTrajectorySteps",
                   {"cascadeId": conversation, "stepOffset": len(steps), "verbosity": VERBOSITY}).get("steps")
        if not isinstance(more, list) or not more:
            break
        steps.extend(more)
    status = answer.get("status", "")
    running = status in RUNNING_STATUSES or status in RUNNING_NUMBERS
    return steps, running


# ---------------------------------------------------------------- what the phone sent


def sent_hash(value):
    return hashlib.sha256(" ".join(value.split()).encode("utf-8")).hexdigest()[:32]


def sent_file():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "cage-antigravity-app" / "sent.json"


def sent_by_phone(home, conversation):
    data = read_json(sent_file()) or {}
    found = data.get(str(home) + "\n" + conversation)
    return frozenset(x for x in found if isinstance(x, str)) if isinstance(found, list) else frozenset()


def remember_sent(home, conversation, value):
    """Notes that the phone sent this through the command line; a note that
    cannot be kept only shows the message as Antigravity labels it."""
    path = sent_file()
    data = read_json(path) or {}
    key = str(home) + "\n" + conversation
    kept = [x for x in data.get(key, []) if isinstance(x, str)] if isinstance(data.get(key), list) else []
    data[key] = (kept + [sent_hash(value)])[-SENT_KEEP:]
    if len(data) > 200:
        for old in list(data)[:-200]:
            data.pop(old, None)
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(path.name + ".%d.tmp" % os.getpid())
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        os.replace(temporary, path)
    except OSError:
        pass


# ---------------------------------------------------------------- reading


# Conversations parsed last: key -> (token, turns, truncated).
PARSED = OrderedDict()
PARSED_KEEP = 8


def unsupported_turns(version, problem):
    # Why, for the user to show: where and which field, never what the
    # conversation says.
    why = "，".join(p for p in ("Antigravity " + version if version else "", str(problem)) if p)
    return [{"id": "unsupported", "prompt": "", "text": "%s（%s）" % (UNSUPPORTED_TEXT, why), "tools": [], "status": "completed",
             "error": "", "truncated": False}]


def read_conversation(home, conversation, known=None):
    """A conversation as the phone shows it: from the running app when it
    can say, which includes the answer in progress, else from the database."""
    if not isinstance(conversation, str) or not ID.match(conversation) or "/" in conversation or conversation.startswith("."):
        raise Refused("没有这个会话")
    summary = summary_of(home, conversation)
    path = home / CONVERSATIONS / (conversation + ".db")
    version = app_version(home)
    mine = sent_by_phone(home, conversation)
    hub = live_hub(home)
    live = None
    if hub is not None:
        try:
            steps, running = live_steps(hub, conversation)
            live = (json_rows(steps), running, steps)
        except (Unreachable, NoAnswer):
            live = None
    if summary is None and live is None and not path.exists():
        raise Refused("没有这个会话")
    summary = summary or {"title": "", "folders": [], "updated_at": 0.0, "status": ""}
    if live is not None:
        rows, running, steps = live
        content = hashlib.sha256(json.dumps(steps, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        seed = json.dumps([PARSER, "live", version, running, content, summary["title"], sorted(mine)])
    else:
        running = hub is not None and summary["status"] in RUNNING_STATUSES
        seed = json.dumps([PARSER, version, running, database_state(path), summary["title"], summary["updated_at"], sorted(mine)])
    token = "p%s-%s" % (PARSER, hashlib.sha256(seed.encode()).hexdigest()[:32])
    answer = {"id": conversation, "token": token, "title": summary["title"] or "Antigravity",
              "source": SOURCE, "workspace": summary["folders"][0] if summary["folders"] else "",
              "updated_at": summary["updated_at"], "running": running, "truncated": False}
    if isinstance(known, str) and known == token:
        answer["unchanged"] = True
        return answer
    key = str(path)
    cached = PARSED.get(key)
    if cached and cached[0] == token:
        turns, truncated = cached[1], cached[2]
    else:
        turns = None
        if live is not None:
            try:
                turns = parse_rows(live[0], running, mine)
            except Unsupported:
                turns = None  # What the database keeps may still be read.
        if turns is None:
            try:
                turns = parse_conversation(path, running, mine) if path.exists() else []
            except Unsupported as problem:
                turns = unsupported_turns(version, problem)
        turns, truncated = bound_history(turns)
        PARSED[key] = (token, turns, truncated)
        PARSED.move_to_end(key)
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
    return value


def for_command_line(value):
    # Antigravity's command line would take a leading dash for an option.
    return " " + value if value.startswith("-") else value


def known_conversations(home):
    return {Path(p).stem for p in glob.glob(str(home / CONVERSATIONS / "*.db"))} | {row["id"] for row in summaries(home)}


def user_message(hub, conversation, content, request):
    """Gives the running app a message of the user's for a conversation, as
    its own window does. Raises Unreachable or NoAnswer."""
    body = {"cascadeId": conversation, "items": [{"text": content}]}
    if isinstance(request, str) and UUID.fullmatch(request.lower()):
        body["clientMessageId"] = request.lower()
    rpc(hub, LANGUAGE_SERVER + "SendUserCascadeMessage", body, timeout=SEND_SECONDS)


def project_of(home, workspace):
    """The Antigravity project of a folder: that of its latest conversation."""
    folder = os.path.normpath(workspace) if workspace.startswith("/") else ""
    for row in sorted(summaries(home), key=lambda r: r["updated_at"], reverse=True):
        if folder and row.get("project") not in NO_PROJECT and any(inside(f, folder) or inside(folder, f) for f in row["folders"]):
            return row["project"]
    return ""


MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}$")


def model_of(value):
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not MODEL_ID.match(value.strip()):
        raise Refused("无效的模型名称")
    return value.strip()


def start_conversation(hub, home, workspace, content, request, model=""):
    """A new conversation started by the running app, with its first
    message; its id. Raises Unreachable or NoAnswer."""
    project = project_of(home, workspace)
    if project:
        body = {"projectId": project, "prompt": [{"text": content}]}
        if model:
            body["model"] = model
        for service in CONVERSATION_SERVICES:
            try:
                answer = rpc(hub, service + "CreateConversation", body,
                             timeout=SEND_SECONDS)
            except Unreachable as failure:
                if str(failure).startswith("HTTP 404"):
                    continue  # The service under its other name.
                raise
            created = answer.get("conversation")
            conversation = created.get("id") if isinstance(created, dict) else None
            if not isinstance(conversation, str) or not ID.match(conversation):
                raise Unreachable("no id")
            return conversation
        raise Unreachable("no conversation service")
    if model:
        raise Unreachable("model requires project or agentapi")
    body = {}
    if workspace.startswith("/"):
        body["workspaceUris"] = ["file://" + urllib.parse.quote(os.path.normpath(workspace))]
    answer = rpc(hub, LANGUAGE_SERVER + "StartCascade", body, timeout=SEND_SECONDS)
    conversation = answer.get("cascadeId")
    if not isinstance(conversation, str) or not ID.match(conversation):
        raise Unreachable("no id")
    user_message(hub, conversation, content, request)
    return conversation


def send(home, arguments):
    """Gives the phone's message to a conversation, or starts one with it:
    through the running app's language server, as a message typed in its
    window; through its command line when the server will not take it."""
    content = message_text(arguments.get("text"))
    model = model_of(arguments.get("model"))
    source = arguments.get("source")
    if source not in (None, "", SOURCE):
        raise Refused("Antigravity 只有桌面版的对话")
    conversation = arguments.get("id") or ""
    request = arguments.get("request_id")
    hub = live_hub(home)
    if hub is None:
        raise Refused(NOT_RUNNING)
    if conversation:
        if model:
            raise Refused("Antigravity 仅支持在新建对话时指定模型")
        if not isinstance(conversation, str) or not ID.match(conversation):
            raise Refused("没有这个会话")
        if conversation not in known_conversations(home):
            raise Refused("没有这个会话")
        try:
            user_message(hub, conversation, content, request)
        except NoAnswer:
            raise Refused("Antigravity 没有及时回应，请在电脑上的 Antigravity 窗口中查看")
        except Unreachable:
            run_agentapi(home, ["send-message", conversation, for_command_line(content)])
            remember_sent(home, conversation, content)
        SUMMARY_CACHE.pop(str(home), None)
        return read_conversation(home, conversation)
    workspace = arguments.get("workspace") if isinstance(arguments.get("workspace"), str) else ""
    before = known_conversations(home)
    found = []
    try:
        found = [start_conversation(hub, home, workspace, content, request, model=model)]
    except NoAnswer:
        raise Refused("Antigravity 没有及时回应，请在电脑上的 Antigravity 窗口中查看")
    except Unreachable:
        cmd = ["new-conversation"]
        if model:
            cmd.append("--model=" + model)
        cmd.append(for_command_line(content))
        output = run_agentapi(home, cmd, workspace)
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
    SUMMARY_CACHE.pop(str(home), None)
    try:
        return read_conversation(home, conversation)
    except Refused:
        pass
    while conversation not in known_conversations(home) and time.monotonic() < deadline:
        time.sleep(0.3)
        SUMMARY_CACHE.pop(str(home), None)
    if conversation in known_conversations(home):
        return read_conversation(home, conversation)
    # Started, but not written down yet: the next read shows it.
    return {"id": conversation, "token": "new-" + conversation, "title": "Antigravity", "source": SOURCE,
            "workspace": workspace, "updated_at": time.time(), "running": True, "truncated": False,
            "turns": [{"id": "new", "prompt": trim_bytes(content, PROMPT_BYTES)[0], "text": "", "tools": [],
                       "status": "queued", "error": "", "truncated": False}]}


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
                "serverInfo": {"name": "antigravity-app", "version": "0.2.5"}}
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

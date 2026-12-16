#!/usr/bin/env python3
"""Antigravity account adapter.

Answers, for one Antigravity account, who is signed in and how much quota
each model has left. Antigravity keeps its sign-in in the keyring, which this
adapter never opens; what it reads, under the account's home folder:

  ~/.gemini/antigravity/daemon/hub_<pid>.json
        written by the account's running Antigravity: the local port of its
        language server. While the app runs, the adapter asks that server,
        on 127.0.0.1 only, for the user's status (email, plan, models) and
        for the quota summary: groups of models that share a weekly and a
        five-hour limit, as Antigravity's own settings show them. Nothing is
        changed by asking.
  ~/.config/Antigravity/app_storage.json
        the address of the last sign-in, for when the app is not running.
  ~/.gemini/antigravity/antigravity_state.pbtxt
        the model the account picked last.
  ~/.gemini/antigravity/conversations/<id>.db
        one database per conversation. For account_token_stats (asked by
        workbench 0.2.12 and later) the adapter reads, and never writes,
        what each step of a conversation notes about the answer of the
        model it came from: when, which model, how many tokens. The text
        of a conversation is not read.

It never starts Antigravity or signs in, and it writes nothing but its own
cache of counted conversations. Called by the workbench only, one JSON-RPC
message per line on stdin and stdout.
"""

import glob
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

STATUS_PATH = "exa.language_server_pb.LanguageServerService/GetUserStatus"
SUMMARY_PATH = "exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
GET_SUMMARY_PATH = "exa.language_server_pb.LanguageServerService/GetUserQuotaSummary"
MODELS_IN_GROUP = re.compile(r"models within this group:\s*(.+)$", re.I | re.S)
LAST_LOGIN_KEY = "agy.onboarding.lastLoginUsername"
SELECTED_MODEL = re.compile(r'^\s*last_selected_agent_model:\s*"?([^"\s]+)"?\s*$', re.M)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
REQUEST_TIMEOUT = 6
# Straight to 127.0.0.1, never through a proxy the environment names.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# What the running app last said about each home, while this adapter runs:
# the plan and name, which the files of a stopped app do not hold.
SEEN = {}

CONVERSATIONS = ".gemini/antigravity/conversations"
# One call of the workbench waits thirty seconds; counting stops well before.
STATS_SECONDS = 20
CACHE_VERSION = 1
# Where a conversation database keeps what is counted, as numbered fields of
# Antigravity's own records (protocol buffers). Checked against what the
# running app of 2.35 answers for the same conversations.
STEP_CREATED, STEP_USAGE, STEP_ANSWER = 1, 9, 20       # In the metadata of a step.
ANSWER_NUMBER = 3                                      # In STEP_ANSWER: which answer of the conversation.
USAGE_MODEL, USAGE_INPUT, USAGE_OUTPUT, USAGE_CACHE_READ, USAGE_ID = 1, 2, 3, 5, 7
ANSWER_CHAT, CHAT_MODEL, CHAT_LABEL = 1, 19, 21        # In a row of gen_metadata.

ACCOUNT_PROPERTY = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "home": {"type": "string"}, "default": {"type": "boolean"}},
}
ACCOUNT_SCHEMA = {"type": "object", "required": ["account"], "properties": {"account": ACCOUNT_PROPERTY}}
TOOLS = [
    {"name": "account_identity",
     "description": "Reports who is signed in to one Antigravity account, from its running app or the files in its home folder.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_quota",
     "description": "Reports how much quota each group of models of one Antigravity account has left (its tightest weekly or five-hour limit), asked of its running app.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_token_stats",
     "description": "Reports the tokens one Antigravity account used, by day and model, counted from the conversation databases in its home folder.",
     "inputSchema": {"type": "object", "required": ["account"],
                     "properties": {"account": ACCOUNT_PROPERTY, "since": {"type": "integer"}}}},
]


class Unreachable(Exception):
    """The app runs but did not answer."""


class Refused(Exception):
    """A call that cannot be answered, with the reason for the user."""


def read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def text(value, limit=200):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else ""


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


def live_status(home):
    """The running app's user status, None when it does not run.

    Raises Unreachable when it runs but does not answer."""
    return ask_app(home, STATUS_PATH)


def ask_app(home, method):
    """One answer of the running app's language server, None when it does
    not run. Raises Unreachable when it runs but does not answer."""
    hubs = glob.glob(str(home / ".gemini/antigravity/daemon/hub_*.json"))
    hubs.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)
    running = False
    for path in hubs:
        hub = read_json(path) or {}
        pid, port, token = hub.get("pid"), hub.get("httpPort"), hub.get("csrfToken")
        if (not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0 or not isinstance(port, int)
                or isinstance(port, bool) or not 0 < port < 65536 or not isinstance(token, str) or not token):
            continue
        if not alive(pid):
            continue
        running = True
        request = urllib.request.Request(
            "http://127.0.0.1:%d/%s" % (port, method), data=b"{}", method="POST",
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                     "x-codeium-csrf-token": token, "x-antigravity-csrf-token": token})
        try:
            with OPENER.open(request, timeout=REQUEST_TIMEOUT) as response:
                data = json.loads(response.read(8 << 20))
        except (OSError, ValueError, urllib.error.URLError):
            continue
        if isinstance(data, dict):
            return data
    if running:
        raise Unreachable()
    return None


def user_of(status):
    user = status.get("userStatus") if isinstance(status, dict) else None
    return user if isinstance(user, dict) else {}


def last_login(home):
    storage = read_json(home / ".config/Antigravity/app_storage.json") or {}
    email = text(storage.get(LAST_LOGIN_KEY))
    return email if EMAIL.match(email) else ""


def identity(home):
    signed_out = {"logged_in": False, "email": "", "organization": "", "plan": "", "display": ""}
    try:
        status = live_status(home)
    except Unreachable:
        status = None
    if status is not None:
        user = user_of(status)
        email = text(user.get("email"))
        if not EMAIL.match(email):
            SEEN.pop(str(home), None)
            return signed_out  # The app runs and says nobody is signed in.
        plan = ((user.get("planStatus") or {}).get("planInfo") or {}).get("planName")
        seen = {"email": email, "plan": text(plan, 80), "display": text(user.get("name"), 80)}
        SEEN[str(home)] = seen
        return dict(signed_out, logged_in=True, **seen)
    email = last_login(home)
    if not email:
        return signed_out
    seen = SEEN.get(str(home)) or {}
    if seen.get("email", "").lower() != email.lower():
        seen = {}
    return dict(signed_out, logged_in=True, email=email, plan=seen.get("plan", ""), display=seen.get("display", ""))


def unix_time(value):
    if not isinstance(value, str) or not value:
        return 0
    value = value.replace("Z", "+00:00")
    # Python before 3.11 takes at most six digits of a fraction.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)
    try:
        return max(0, int(datetime.fromisoformat(value).timestamp()))
    except ValueError:
        return 0


def selected_model(home):
    try:
        with open(home / ".gemini/antigravity/antigravity_state.pbtxt", encoding="utf-8", errors="replace") as stream:
            match = SELECTED_MODEL.search(stream.read(1 << 20))
    except OSError:
        return ""
    return match.group(1) if match else ""


def model_windows(status, now):
    """One window per model with a quota, and the default model's key."""
    data = user_of(status).get("cascadeModelConfigData")
    data = data if isinstance(data, dict) else {}
    default = ((data.get("defaultOverrideModelConfig") or {}).get("modelOrAlias") or {}).get("model")
    windows = []
    for config in data.get("clientModelConfigs") or []:
        if not isinstance(config, dict) or config.get("disabled"):
            continue
        info = config.get("quotaInfo")
        if not isinstance(info, dict) or not ("remainingFraction" in info or "resetTime" in info):
            continue  # Not offered to this account: no quota to count.
        key = text(((config.get("modelOrAlias") or {}).get("model")), 80) or text(config.get("label"), 80)
        if not key or any(w["key"] == key for w in windows):
            continue
        # Protobuf JSON leaves out zero: a quota with a reset but no fraction is used up.
        fraction = info.get("remainingFraction", 0)
        if not isinstance(fraction, (int, float)) or isinstance(fraction, bool) or fraction != fraction:
            continue
        windows.append({"key": key, "label": text(config.get("label"), 80) or key, "kind": "model",
                        "remaining_percent": round(min(100.0, max(0.0, float(fraction) * 100)), 2),
                        "resets_at": unix_time(info.get("resetTime")), "observed_at": now})
    return windows, default if isinstance(default, str) else ""


def fraction_of(bucket):
    """What is left of a bucket, 0 to 1; None when it is not counted so."""
    if bucket.get("disabled"):
        return None
    if "remainingFraction" not in bucket:
        # Protobuf JSON leaves out zero: a reset but no fraction is used up;
        # a bucket counted in amounts instead has no fraction to show.
        return 0.0 if "resetTime" in bucket and "remainingAmount" not in bucket else None
    value = bucket.get("remainingFraction")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value != value:
        return None
    return min(1.0, max(0.0, float(value)))


def group_key(group, buckets):
    """A key that stays the same between readings: the bucket ids' common
    stem (gemini-weekly, gemini-5h: gemini), else the group's name."""
    stems = {text(b.get("bucketId"), 80).rsplit("-", 1)[0] for b in buckets}
    if len(stems) == 1 and "" not in stems:
        return stems.pop()
    return re.sub(r"[^a-z0-9]+", "-", text(group.get("displayName"), 80).lower()).strip("-")


def group_windows(summary, now):
    """One window per group of models, with its tightest limit.

    Every model of a group is held by all of its limits at once (a weekly
    and a five-hour one), so what the group has left is the least of them.
    The label names that limit and what the others have left. Also the
    model names of each group, from its description, by key."""
    response = summary.get("response") if isinstance(summary, dict) else None
    groups = response.get("groups") if isinstance(response, dict) else None
    windows, members = [], {}
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        buckets = [b for b in group.get("buckets") or [] if isinstance(b, dict) and fraction_of(b) is not None]
        if not buckets:
            continue
        key = group_key(group, buckets)
        if not key or any(w["key"] == key for w in windows):
            continue
        name = text(group.get("displayName"), 60) or key
        tightest = min(buckets, key=lambda b: (fraction_of(b), -unix_time(b.get("resetTime"))))
        others = ["%s %d%%" % (text(b.get("window"), 20) or text(b.get("bucketId"), 20), round(fraction_of(b) * 100))
                  for b in buckets if b is not tightest]
        label = "%s · %s" % (name, text(tightest.get("window"), 20) or text(tightest.get("displayName"), 40))
        if others:
            label += " (%s)" % ", ".join(others)
        windows.append({"key": key[:80], "label": label[:80], "kind": "model",
                        "remaining_percent": round(fraction_of(tightest) * 100, 2),
                        "resets_at": unix_time(tightest.get("resetTime")), "observed_at": now})
        match = MODELS_IN_GROUP.search(text(group.get("description"), 2000))
        members[key[:80]] = [n.strip() for n in match.group(1).split(",") if n.strip()] if match else []
    return windows, members


def model_label(status, model):
    data = user_of(status).get("cascadeModelConfigData")
    for config in (data or {}).get("clientModelConfigs") or [] if isinstance(data, dict) else []:
        if isinstance(config, dict) and ((config.get("modelOrAlias") or {}).get("model")) == model:
            return text(config.get("label"), 80)
    return ""


def quota(home):
    scope = selected_model(home)
    try:
        status = live_status(home)
    except Unreachable:
        return {"status": "error", "scope": scope, "windows": []}
    if status is None or not EMAIL.match(text(user_of(status).get("email"))):
        # Not running, or nobody signed in: nothing to read now. The last
        # reading stays where the workbench keeps it.
        return {"status": "unavailable", "scope": scope, "windows": []}
    now = int(time.time())
    windows, default = model_windows(status, now)
    keys = [w["key"] for w in windows]
    if scope not in keys:
        scope = default if default in keys else ""
    # The summary is the quota Antigravity shows. The status's per-model
    # figure follows only one of a group's limits, so it is the fallback
    # for an app too old to give a summary.
    # 2.41 adds a backend-aware method which wraps the previous reply
    # in "summary". Older servers only implement RetrieveUserQuotaSummary.
    for method in (GET_SUMMARY_PATH, SUMMARY_PATH):
        try:
            reply = ask_app(home, method)
        except Unreachable:
            continue
        if not reply:
            continue
        groups, members = group_windows(reply.get("summary") if method == GET_SUMMARY_PATH else reply, now)
        if groups:
            break
    else:
        return {"status": "reported" if windows else "unavailable", "scope": scope, "windows": windows}
    # The model in use counts against its group: the one whose models
    # its label starts with. Unknown, every group counts.
    label = model_label(status, scope).lower()
    scope = next((key for key, names in members.items()
                  if label and any(label.startswith(n.lower()) for n in names)), "")
    return {"status": "reported", "scope": scope, "windows": groups}


def fields(data):
    """The fields of one record, {number: value}: a whole number, or the
    bytes of a text or an inner record. {} for anything that is not a
    record; of a repeated field the last value."""
    found, at, end = {}, 0, len(data) if isinstance(data, (bytes, memoryview)) else 0
    try:
        while at < end:
            key = shift = 0
            while True:
                byte = data[at]
                at += 1
                key |= (byte & 0x7F) << shift
                shift += 7
                if byte < 0x80:
                    break
                if shift > 63:
                    return {}
            number, kind = key >> 3, key & 7
            if number == 0:
                return {}
            if kind == 0:
                value = shift = 0
                while True:
                    byte = data[at]
                    at += 1
                    value |= (byte & 0x7F) << shift
                    shift += 7
                    if byte < 0x80:
                        break
                    if shift > 63:
                        return {}
                found[number] = value
            elif kind == 2:
                length = shift = 0
                while True:
                    byte = data[at]
                    at += 1
                    length |= (byte & 0x7F) << shift
                    shift += 7
                    if byte < 0x80:
                        break
                    if shift > 63:
                        return {}
                if at + length > end:
                    return {}
                found[number] = data[at:at + length]
                at += length
            elif kind == 1:
                at += 8
            elif kind == 5:
                at += 4
            else:
                return {}
    except IndexError:
        return {}
    return found if at == end else {}


def count(value):
    """A token count: a whole number that is not negative, else 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 15 else 0


def inner(record, number):
    value = record.get(number)
    return fields(value) if isinstance(value, (bytes, memoryview)) else {}


def words(value, limit=128):
    """A model's name out of a record, "" when it is not plain text."""
    try:
        name = bytes(value).decode("utf-8") if isinstance(value, (bytes, memoryview)) else ""
    except UnicodeDecodeError:
        return ""
    name = " ".join(name.split())
    return name if 0 < len(name) <= limit and name.isprintable() else ""


def open_conversation(path):
    """A conversation database, opened for reading only."""
    return sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(str(path)), uri=True, timeout=1)


def count_conversation(path, since):
    """The tokens one conversation records, as rows [day, model, input,
    output, cache read, cache write, answers]; None when it cannot be read
    now, as while the app writes it.

    Each step of a conversation notes the answer of the model it came from:
    its number, its identifier and what it used. One answer makes several
    steps, so an answer is counted with the first of them, at that step's
    time. The model's name is in the answer's own record."""
    try:
        database = open_conversation(path)
    except sqlite3.Error:
        return None
    try:
        answers, seen, examples = [], set(), {}
        for (metadata,) in database.execute("select metadata from steps order by idx"):
            step = fields(metadata)
            usage = inner(step, STEP_USAGE)
            if not usage:
                continue
            number = count(inner(step, STEP_ANSWER).get(ANSWER_NUMBER))
            ident = usage.get(USAGE_ID)
            key = bytes(ident) if isinstance(ident, (bytes, memoryview)) and len(ident) else number
            if key in seen:
                continue
            seen.add(key)
            counts = (count(usage.get(USAGE_INPUT)), count(usage.get(USAGE_OUTPUT)), count(usage.get(USAGE_CACHE_READ)))
            stamp = count(inner(step, STEP_CREATED).get(1))
            model = count(usage.get(USAGE_MODEL))
            examples.setdefault(model, number)  # Any answer of a model tells its name.
            if not any(counts) or stamp <= 0 or stamp < since:
                continue
            answers.append((stamp, model, counts))
        names = {}
        for model, number in examples.items():
            row = database.execute("select data from gen_metadata where idx = ?", (number,)).fetchone()
            chat = inner(fields(row[0]), ANSWER_CHAT) if row and isinstance(row[0], bytes) else {}
            names[model] = words(chat.get(CHAT_MODEL)) or words(chat.get(CHAT_LABEL)) or ("model-%d" % model if model else "unknown")
    except sqlite3.Error:
        return None
    finally:
        database.close()
    days = {}
    for stamp, model, counts in answers:
        row = days.setdefault((datetime.fromtimestamp(stamp).strftime("%Y-%m-%d"), names[model]), [0, 0, 0, 0, 0])
        for index, value in enumerate(counts):
            row[index] += value
        row[4] += 1
    return [[day, name] + values for (day, name), values in sorted(days.items())]


def cache_file():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "cage-antigravity-accounts" / "token-stats.json"


def read_cache(home):
    data = read_json(cache_file()) or {}
    homes = data.get("homes") if data.get("version") == CACHE_VERSION else None
    counted = homes.get(str(home)) if isinstance(homes, dict) else None
    return counted if isinstance(counted, dict) else {}


def write_cache(home, counted):
    """Keeps what was counted; a cache that cannot be kept only costs time."""
    path = cache_file()
    data = read_json(path) or {}
    homes = data.get("homes") if data.get("version") == CACHE_VERSION and isinstance(data.get("homes"), dict) else {}
    homes[str(home)] = counted
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(path.name + ".%d.tmp" % os.getpid())
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"version": CACHE_VERSION, "homes": homes}, stream, separators=(",", ":"))
        os.replace(temporary, path)
    except OSError:
        pass


def file_state(path):
    """[size, time of last change] of a file, [0, 0] when there is none."""
    try:
        status = os.stat(path)
    except OSError:
        return [0, 0]
    return [status.st_size, status.st_mtime_ns]


def token_stats(home, since):
    """Every day the account's conversations still hold, counted. A
    conversation is counted once and again only when it changed; the first
    time over a long history may take more than one call."""
    since = since if isinstance(since, int) and not isinstance(since, bool) and since > 0 else 0
    cached = read_cache(home)
    kept, days, deadline, late = {}, {}, time.monotonic() + STATS_SECONDS, False
    for path in sorted(glob.glob(str(home / CONVERSATIONS / "*.db"))):
        # What the app wrote last may still be in the file beside the database.
        state = file_state(path) + file_state(path + "-wal")
        if not state[0] or since and max(state[1], state[3]) < since * 10 ** 9:
            continue
        stamp, key = state + [since], os.path.basename(path)
        entry = cached.get(key)
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == stamp and isinstance(entry[1], list):
            rows = entry[1]
        elif late or time.monotonic() > deadline:
            late = True
            continue
        else:
            rows = count_conversation(path, since)
            if rows is None:
                continue
        kept[key] = [stamp, rows]
        for row in rows:
            if isinstance(row, list) and len(row) == 7:
                total = days.setdefault((row[0], row[1]), [0, 0, 0, 0, 0])
                for index in range(5):
                    total[index] += count(row[2 + index])
    if kept != cached:
        write_cache(home, kept)
    if late:
        # Part of the history would read as days with too few tokens.
        raise Refused("still counting this account's conversations; refresh again in a minute")
    return {"days": [{"date": day, "model": model, "input_tokens": v[0], "output_tokens": v[1],
                      "cache_read_input_tokens": v[2], "cache_creation_input_tokens": v[3], "requests": v[4]}
                     for (day, model), v in sorted(days.items())]}


def account_home(arguments):
    account = (arguments or {}).get("account") if isinstance(arguments, dict) else None
    home = account.get("home") if isinstance(account, dict) else None
    if not isinstance(home, str) or not home.startswith("/"):
        return None
    return Path(home)


def handle_call(params):
    name = params.get("name")
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
    home = account_home(arguments)
    if name not in [tool["name"] for tool in TOOLS]:
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool: %s" % name}]}
    if home is None:
        return {"isError": True, "content": [{"type": "text", "text": "account.home must be an absolute path"}]}
    try:
        if name == "account_identity":
            payload = identity(home)
        elif name == "account_quota":
            payload = quota(home)
        else:
            payload = token_stats(home, arguments.get("since"))
    except Refused as refusal:
        return {"isError": True, "content": [{"type": "text", "text": str(refusal)}]}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "antigravity-accounts", "version": "0.2.1"}}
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
        except Exception as failure:  # One bad call must not stop the adapter.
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

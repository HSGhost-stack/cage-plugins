#!/usr/bin/env python3
"""Codex account adapter.

Answers, for one Codex account, who is signed in and how much of its usage
limits is left:

  ~/.codex/auth.json                  the sign-in; only the id_token's claims
                                      (email, plan, workspace) are read
  codex app-server                    Codex's own program, started for the
                                      account's home and asked for the
                                      limits as they are now
                                      (account/rateLimits/read); it asks
                                      nothing else and stops at once
  ~/.codex/sessions/**/rollout-*.jsonl
                                      conversation logs, when the program is
                                      missing or does not answer: the last
                                      token_count event carries the limits

The logs alone left an account without a reading until it had a
conversation, and with an old one when it had none lately.

Two more things come from the same logs (workbench 0.2.12 and later asks):

  account_token_stats       the tokens of every answer the logs record, by
                            day and model
  account_handoff_prepare,  a selected conversation or the latest in a project, and
  account_handoff_apply     its log copied into another account's home, where
                            `codex resume <id>` continues it

It never signs in or reads a token itself, and it never returns one. Codex's
program may renew the account's sign-in as it does whenever it runs. The
only files it writes are a copied conversation log and a note of what was
copied, both in the home of the account a conversation moves to, and its own
cache of counted logs. Called by the workbench only, one JSON-RPC message
per line on stdin and stdout.
"""

import base64
import io
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# Plans of a ChatGPT workspace: the same address can belong to a personal
# account and to a workspace, so the workspace tells them apart.
WORKSPACE_PLANS = {"team", "business", "enterprise", "edu", "education"}
PLAN_NAMES = {"free": "Free", "go": "Go", "plus": "Plus", "pro": "Pro", "team": "Team", "business": "Business",
              "enterprise": "Enterprise", "edu": "Edu", "education": "Edu"}
AUTH_CLAIMS = "https://api.openai.com/auth"
PROFILE_CLAIMS = "https://api.openai.com/profile"
# How far back to look: the newest logs first, a bounded amount of each.
MAX_LOGS = 40
TAIL_BYTES = 4 << 20
# Codex's program: the one the Codex app installs, else one on the PATH.
CODEX_PROGRAMS = ("/usr/lib/chatgpt/resources/codex",)
LIVE_TIMEOUT = 20

# Where Codex keeps conversation logs under ~/.codex: live and archived.
LOG_FOLDERS = ("sessions", "archived_sessions")
CONVERSATION_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
# One call of the workbench waits thirty seconds; counting stops well before.
STATS_SECONDS = 20
# How many of the newest logs are looked at for a folder's last conversation.
HANDOFF_LOGS = 400
# A conversation that was forked needs the logs it was forked from.
HANDOFF_PARENTS = 8
# The first line of a log, which carries Codex's whole base instructions.
HEAD_BYTES = 8 << 20
# In the home of an account: which bytes of which logs came from another
# account, so that their tokens are not counted for this one.
HANDOFF_NOTE = ".local/state/cage-codex-accounts/handoff.json"
# The end of a copied log whose length is not known: one Codex packed.
WHOLE_LOG = 10 ** 14
CACHE_VERSION = 1

ACCOUNT_PROPERTY = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "home": {"type": "string"}, "default": {"type": "boolean"}},
}
ACCOUNT_SCHEMA = {"type": "object", "required": ["account"], "properties": {"account": ACCOUNT_PROPERTY}}
TOOLS = [
    {"name": "account_identity",
     "description": "Reports who is signed in to one Codex account, read from the sign-in file in its home folder.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_quota",
     "description": "Reports how much of the five-hour and weekly usage limits of one Codex account is left, asked of Codex itself, or read from its latest conversation log when it cannot answer.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_token_stats",
     "description": "Reports the tokens one Codex account used, by day and model, counted from the conversation logs in its home folder.",
     "inputSchema": {"type": "object", "required": ["account"],
                     "properties": {"account": ACCOUNT_PROPERTY, "since": {"type": "integer"}}}},
    {"name": "account_handoff_prepare",
     "description": "Checks a selected conversation ID in a project folder or names the latest conversation there.",
     "inputSchema": {"type": "object", "required": ["account"],
                     "properties": {"account": ACCOUNT_PROPERTY, "workspace": {"type": "string"},
                                    "conversation": {"type": "string"}}}},
    {"name": "account_handoff_apply",
     "description": "Copies one conversation log from another Codex account's home folder into this account's, and answers how Codex continues it there.",
     "inputSchema": {"type": "object", "required": ["account", "source", "conversation"],
                     "properties": {"account": ACCOUNT_PROPERTY, "source": ACCOUNT_PROPERTY,
                                    "conversation": {"type": "string"}, "workspace": {"type": "string"}}}},
]


def codex_dir(home):
    return home / ".codex"


def read_json(path):
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def jwt_claims(token):
    """The payload of a JWT, unverified: only to read who it names."""
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    payload = token.split(".")[1]
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def text(value, limit=200):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= limit else ""


def identity(home):
    signed_out = {"logged_in": False, "email": "", "organization": "", "plan": "", "display": ""}
    auth = read_json(codex_dir(home) / "auth.json")
    tokens = (auth or {}).get("tokens")
    if not isinstance(tokens, dict):
        return signed_out  # Not signed in, or signed in with an API key only.
    claims = jwt_claims(tokens.get("id_token"))
    email = text(claims.get("email")) or text((claims.get(PROFILE_CLAIMS) or {}).get("email"))
    if not email:
        return signed_out
    details = claims.get(AUTH_CLAIMS) if isinstance(claims.get(AUTH_CLAIMS), dict) else {}
    plan_type = text(details.get("chatgpt_plan_type"), 40).lower()
    workspace = text(details.get("chatgpt_account_id"), 80) or text(tokens.get("account_id"), 80)
    return {
        "logged_in": True,
        "email": email,
        "organization": workspace if plan_type in WORKSPACE_PLANS else "",
        "plan": PLAN_NAMES.get(plan_type, plan_type.capitalize()),
        "display": text(claims.get("name"), 80),
    }


def rollout_logs(home):
    """Conversation logs, newest first: sessions/YYYY/MM/DD/rollout-*.jsonl."""
    root = codex_dir(home) / "sessions"
    found = []
    try:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                if name.startswith("rollout-") and (name.endswith(".jsonl") or name.endswith(".jsonl.zst")):
                    path = Path(dirpath) / name
                    try:
                        found.append((path.stat().st_mtime, path))
                    except OSError:
                        pass
    except OSError:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in found[:MAX_LOGS]]


def tail_lines(path):
    """The log's lines, last first, from at most its last TAIL_BYTES."""
    if path.name.endswith(".zst"):
        program = shutil.which("zstd")
        if not program:
            return []
        try:
            run = subprocess.run([program, "-dcq", "--", str(path)], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return []
        data = run.stdout[-TAIL_BYTES:] if run.returncode == 0 else b""
    else:
        try:
            with open(path, "rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                stream.seek(max(0, size - TAIL_BYTES))
                data = stream.read()
        except OSError:
            return []
    lines = data.split(b"\n")
    if len(data) >= TAIL_BYTES:
        lines = lines[1:]  # Probably cut in the middle.
    return reversed(lines)


def unix_time(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if not isinstance(value, str) or not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def latest_limits(home):
    """(rate_limits, observed_at) of the newest token_count event that has them."""
    for path in rollout_logs(home):
        for raw in tail_lines(path):
            if b"rate_limits" not in raw:
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            payload = line.get("payload") if isinstance(line, dict) else None
            if not isinstance(payload, dict) or payload.get("type") != "token_count":
                continue
            limits = payload.get("rate_limits")
            if not isinstance(limits, dict):
                continue
            observed = unix_time(line.get("timestamp"))
            if observed <= 0:
                try:
                    observed = int(path.stat().st_mtime)
                except OSError:
                    observed = int(time.time())
            return limits, observed
    return None, 0


def window_name(minutes, fallback):
    """A key and a short label for a window of so many minutes."""
    if minutes == 300:
        return "five_hour", "5h"
    if minutes == 10080:
        return "seven_day", "7d"
    if not isinstance(minutes, int) or isinstance(minutes, bool) or minutes <= 0:
        return fallback, fallback.capitalize()
    if minutes % 1440 == 0:
        label = "%dd" % (minutes // 1440)
    elif minutes % 60 == 0:
        label = "%dh" % (minutes // 60)
    else:
        label = "%dm" % minutes
    return "window_%dm" % minutes, label


def codex_program():
    for path in CODEX_PROGRAMS:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return shutil.which("codex")


def live_limits(home):
    """The limits as Codex's server has them now, None when it cannot say.

    Starts `codex app-server` for the account's home, asks only
    account/rateLimits/read and stops it."""
    program = codex_program()
    if not program or not codex_dir(home).is_dir():
        return None
    env = dict(os.environ, CODEX_HOME=str(codex_dir(home)), HOME=str(home))
    try:
        child = subprocess.Popen([program, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, cwd=str(home), env=env)
    except OSError:
        return None
    try:
        messages = [
            {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cage-codex-accounts", "version": "0.2.1"}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/rateLimits/read"},
        ]
        child.stdin.write(b"".join(json.dumps(m).encode() + b"\n" for m in messages))
        child.stdin.flush()
        deadline = time.monotonic() + LIVE_TIMEOUT
        pending = b""
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([child.stdout], [], [], left)[0]:
                return None
            chunk = os.read(child.stdout.fileno(), 1 << 16)
            if not chunk:
                return None
            pending += chunk
            if len(pending) > 8 << 20:
                return None
            *lines, pending = pending.split(b"\n")
            for raw in lines:
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == 2:
                    result = message.get("result")
                    limits = result.get("rateLimits") if isinstance(result, dict) else None
                    return limits if isinstance(limits, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        try:
            child.kill()
        except OSError:
            pass
        try:
            child.wait(timeout=5)
        except subprocess.SubprocessError:
            pass
        for stream in (child.stdin, child.stdout):
            try:
                stream.close()
            except OSError:
                pass


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value == value else None


def limit_windows(limits, observed, live):
    """One window per limit, from the server's answer (live) or a log."""
    windows = []
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if not isinstance(window, dict):
            continue
        used = number(window.get("usedPercent" if live else "used_percent"))
        if used is None:
            continue
        minutes = window.get("windowDurationMins" if live else "window_minutes")
        key, label = window_name(minutes, slot)
        if any(w["key"] == key for w in windows):
            key, label = slot, slot.capitalize()
        resets_at = unix_time(window.get("resetsAt" if live else "resets_at"))
        if resets_at <= 0 and not live:
            seconds = number(window.get("resets_in_seconds"))  # Older Codex versions.
            if seconds is not None and seconds >= 0:
                resets_at = observed + int(seconds)
        windows.append({"key": key, "label": label, "kind": "window",
                        "remaining_percent": round(min(100.0, max(0.0, 100.0 - float(used))), 2),
                        "resets_at": max(0, resets_at), "observed_at": observed})
    return windows


def quota(home):
    now = int(time.time())
    limits = live_limits(home)
    if limits is not None:
        windows = limit_windows(limits, now, True)
        if windows:
            return {"status": "reported", "scope": "", "windows": windows}
    limits, observed = latest_limits(home)
    if limits is None:
        return {"status": "unavailable", "scope": "", "windows": []}
    windows = limit_windows(limits, min(observed, now), False)
    if not windows:
        return {"status": "unavailable", "scope": "", "windows": []}
    return {"status": "reported", "scope": "", "windows": windows}


class Refused(Exception):
    """A call that cannot be answered, with the reason for the user."""


def all_logs(home, folders=LOG_FOLDERS):
    """Every conversation log of the account, newest first: (path, size, mtime_ns)."""
    found = []
    for folder in folders:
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
                        found.append((path, status.st_size, status.st_mtime_ns))
        except OSError:
            continue
    found.sort(key=lambda item: item[2], reverse=True)
    return found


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


def count(value):
    """A token count: a whole number that is not negative, else 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 15 else 0


def usage_counts(usage):
    """(input, output, cache read, cache write) of one answer.

    Codex counts the tokens read from the cache inside the input, the way
    its provider reports them; here they are told apart, so that the four
    add up to what the answer used."""
    if not isinstance(usage, dict):
        return None
    given, output = count(usage.get("input_tokens")), count(usage.get("output_tokens"))
    read = min(count(usage.get("cached_input_tokens")), given)
    write = count(usage.get("cache_write_input_tokens"))
    fresh = given - read
    # Tokens written to the cache are taken out of the input too when the
    # total shows that they were counted inside it.
    if write and write <= fresh and count(usage.get("total_tokens")) == given + output:
        fresh -= write
    if not (fresh or output or read or write):
        return None
    return fresh, output, read, write


def local_day(stamp):
    """The day of a moment (Unix seconds) where this environment is."""
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")


def count_log(path, since, imported):
    """The tokens one log records, as rows [day, model, input, output,
    cache read, cache write, answers]; None when the log cannot be read.

    Each answer of the model leaves a token_usage_record line with what it
    used and the answer's identifier. Logs of older Codex versions have only
    token_count events, whose totals grow with each answer: there an answer
    is an event whose total changed. imported are the [start, end) bytes of
    the log that another account wrote."""
    stream = open_log(path)
    if stream is None:
        return None
    records, events = {}, {}
    model, seen, total, offset = "", set(), None, 0
    interesting = (b'"token_usage_record"', b'"turn_context"', b'"token_count"')

    def add(rows, stamp, counts):
        if stamp <= 0 or stamp < since:
            return
        row = rows.setdefault((local_day(stamp), model or "unknown"), [0, 0, 0, 0, 0])
        for index, value in enumerate(counts):
            row[index] += value
        row[4] += 1

    try:
        for raw in stream:
            start, offset = offset, offset + len(raw)
            if not any(mark in raw for mark in interesting):
                continue
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            payload = line.get("payload") if isinstance(line, dict) else None
            if not isinstance(payload, dict):
                continue
            kind = line.get("type")
            if kind == "turn_context":
                model = text(payload.get("model"), 128) or model
                continue
            foreign = any(first <= start < last for first, last in imported)
            if kind == "token_usage_record":
                answer = payload.get("response_id")
                counts = usage_counts(payload.get("usage"))
                if counts is None or (isinstance(answer, str) and answer in seen):
                    continue
                if isinstance(answer, str):
                    seen.add(answer)
                if not foreign:
                    add(records, unix_time(line.get("timestamp")), counts)
            elif kind == "event_msg" and payload.get("type") == "token_count":
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue
                grown = info.get("total_token_usage")
                grown = (count(grown.get("input_tokens")), count(grown.get("output_tokens"))) if isinstance(grown, dict) else None
                if grown is None or grown == total:
                    continue  # Only the limits changed; no new answer.
                total = grown
                counts = usage_counts(info.get("last_token_usage"))
                if counts is not None and not foreign:
                    add(events, unix_time(line.get("timestamp")), counts)
    except OSError:
        return None
    finally:
        stream.close()
    rows = records or events
    return [[day, name] + values for (day, name), values in sorted(rows.items())]


def cache_file():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "cage-codex-accounts" / "token-stats.json"


def read_cache(home):
    data = read_json(cache_file()) or {}
    homes = data.get("homes") if data.get("version") == CACHE_VERSION else None
    logs = homes.get(str(home)) if isinstance(homes, dict) else None
    return logs if isinstance(logs, dict) else {}


def write_cache(home, logs):
    """Keeps what was counted; a cache that cannot be kept only costs time."""
    path = cache_file()
    data = read_json(path) or {}
    homes = data.get("homes") if data.get("version") == CACHE_VERSION and isinstance(data.get("homes"), dict) else {}
    homes[str(home)] = logs
    write_private(path, json.dumps({"version": CACHE_VERSION, "homes": homes}, separators=(",", ":")).encode())


def write_private(path, data):
    """Writes a file only its owner reads, whole or not at all."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name(path.name + ".%d.tmp" % os.getpid())
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
        return True
    except OSError:
        return False


def imported_ranges(home):
    """{conversation: [[start, end], ...]}: the parts of this account's logs
    that came from another account."""
    note = read_json(home / HANDOFF_NOTE) or {}
    ranges = {}
    for conversation, parts in note.items():
        if CONVERSATION_ID.match(conversation) and isinstance(parts, list):
            kept = [[count(p[0]), count(p[1])] for p in parts
                    if isinstance(p, list) and len(p) == 2 and count(p[1]) > count(p[0])]
            if kept:
                ranges[conversation] = kept
    return ranges


def log_conversation(path):
    """The conversation a log's name says it holds: rollout-<time>-<id>.jsonl."""
    name = path.name[:-len(".zst")] if path.name.endswith(".zst") else path.name
    ident = name[:-len(".jsonl")][-36:]
    return ident if CONVERSATION_ID.match(ident) else ""


def token_stats(home, since):
    """Every day the account's logs still hold, counted. A log is counted
    once and again only when it changed; the first time over a long history
    may take more than one call."""
    since = since if isinstance(since, int) and not isinstance(since, bool) and since > 0 else 0
    cached, imported = read_cache(home), imported_ranges(home)
    root = codex_dir(home)
    kept, days, deadline, late = {}, {}, time.monotonic() + STATS_SECONDS, False
    for path, size, changed in all_logs(home):
        if since and changed < since * 10 ** 9:
            continue  # Last written before the statistics were cleared.
        key = str(path.relative_to(root))
        mine = imported.get(log_conversation(path), [])
        stamp = [size, changed, since, mine]
        entry = cached.get(key)
        if isinstance(entry, list) and len(entry) == 2 and entry[0] == stamp and isinstance(entry[1], list):
            rows = entry[1]
        elif late or time.monotonic() > deadline:
            late = True
            continue
        else:
            rows = count_log(path, since, mine)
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
        raise Refused("still counting this account's conversation logs; refresh again in a minute")
    return {"days": [{"date": day, "model": model, "input_tokens": v[0], "output_tokens": v[1],
                      "cache_read_input_tokens": v[2], "cache_creation_input_tokens": v[3], "requests": v[4]}
                     for (day, model), v in sorted(days.items())]}


def log_head(path):
    """What a log's first line says of its conversation, {} when unreadable."""
    stream = open_log(path)
    if stream is None:
        return {}
    try:
        line = json.loads(stream.readline(HEAD_BYTES))
    except (OSError, ValueError):
        return {}
    finally:
        stream.close()
    payload = line.get("payload") if isinstance(line, dict) and line.get("type") == "session_meta" else None
    return payload if isinstance(payload, dict) else {}


def folder_of(value):
    return os.path.normpath(value) if isinstance(value, str) and value.startswith("/") else ""


def conversation_title(home, conversation):
    """The name Codex lists the conversation under, "" when it cannot be read."""
    import sqlite3
    for path in sorted(codex_dir(home).glob("state_*.sqlite"), reverse=True):
        try:
            database = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=1)
            try:
                row = database.execute("select coalesce(nullif(name, ''), title) from threads where id = ?", (conversation,)).fetchone()
            finally:
                database.close()
        except sqlite3.Error:
            continue
        if row and isinstance(row[0], str):
            title = " ".join(row[0].split())
            return title[:120] if title.isprintable() else ""
    return ""


def handoff_prepare(home, workspace, requested=None):
    """The selected conversation, or the account's latest one in the project
    folder when one is named. One the user had in that very folder comes
    before one in a folder under it, and both before a run without a user
    (`codex exec`), as `codex resume --last` leaves those out. Conversations
    Codex started by itself for a sub-task are never the user's."""
    folder = folder_of(workspace)
    if requested is not None and (not isinstance(requested, str) or not CONVERSATION_ID.fullmatch(requested)):
        raise Refused("conversation must be a conversation identifier")
    best, chosen = 4, ""
    # The recent-log limit is for discovery. A selected history row may
    # be older, and must never turn into the latest conversation instead.
    logs = all_logs(home, ("sessions",))
    for path, _, _ in (logs if requested else logs[:HANDOFF_LOGS]):
        conversation = log_conversation(path)
        if not conversation or (requested and conversation != requested):
            continue
        head = log_head(path)
        if (head.get("id") != conversation or head.get("thread_source") not in (None, "user")
                or isinstance(head.get("source"), dict)):
            continue
        rank = 2 if head.get("source") == "exec" else 0
        if folder:
            where = folder_of(head.get("cwd"))
            if where != folder:
                if not where.startswith(folder.rstrip("/") + "/"):
                    continue
                rank += 1
        if rank < best:
            best, chosen = rank, conversation
            if rank == 0:
                break
    return {"conversation": chosen, "title": conversation_title(home, chosen) if chosen else ""}


def find_log(home, conversation):
    """The log of a conversation in an account's home, the one written last."""
    for path, _, _ in all_logs(home):
        if log_conversation(path) == conversation:
            return path
    return None


def complete_size(path):
    """The log's size up to its last whole line: Codex may be writing it."""
    size = path.stat().st_size
    with open(path, "rb") as stream:
        position = size
        while position > 0:
            step = min(1 << 16, position)
            stream.seek(position - step)
            cut = stream.read(step).rfind(b"\n")
            if cut >= 0:
                return position - step + cut + 1
            position -= step
    return 0


def same_start(first, second, length):
    """Whether two files hold the same first length bytes."""
    with open(first, "rb") as one, open(second, "rb") as other:
        left = length
        while left > 0:
            a, b = one.read(min(1 << 20, left)), other.read(min(1 << 20, left))
            if a != b or not a:
                return False
            left -= len(a)
    return True


def inside_home(home, path):
    """Whether path, links followed, stays in the account's home. For a
    folder that does not exist yet, the nearest one above it that does."""
    while not path.exists() and path != path.parent:
        path = path.parent
    root = os.path.realpath(home)
    return os.path.realpath(path).startswith(root.rstrip("/") + "/")


def copy_log(source, target, origin, conversation, required):
    """Brings one conversation's log from the home source to the home
    target and answers the [start, end) bytes that are new there, None
    when nothing was copied.

    The log in target may already hold the conversation from an earlier
    move. It is kept when it continues what source has, and replaced when
    source continues it. When both went on separately there are two
    conversations under one name, and nothing is done."""
    name = origin.relative_to(codex_dir(source))
    packed = origin.name.endswith(".zst")
    length = origin.stat().st_size if packed else complete_size(origin)
    existing = find_log(target, conversation)
    start = 0
    if existing is not None:
        present = existing.stat().st_size if existing.name.endswith(".zst") else complete_size(existing)
        if packed or existing.name.endswith(".zst"):
            return None  # A packed log is not written to any more.
        if present >= length and same_start(origin, existing, length):
            return None
        if present < length and same_start(origin, existing, present):
            start = present
        elif required:
            raise Refused("both accounts continued this conversation separately; it cannot be moved again")
        else:
            return None
    place = existing if existing is not None else codex_dir(target) / name
    if not inside_home(target, place.parent):
        raise Refused("the account's conversation folder is not inside its home")
    place.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = place.with_name(place.name + ".%d.tmp" % os.getpid())
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as out, open(origin, "rb") as stream:
            left = length
            while left > 0:
                chunk = stream.read(min(1 << 20, left))
                if not chunk:
                    break
                out.write(chunk)
                left -= len(chunk)
        os.replace(temporary, place)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    # A packed log is another account's whole; its length unpacked is not known here.
    return [start, WHOLE_LOG if packed else length]


def handoff_apply(home, source, conversation):
    """Copies a conversation, and the ones it was forked from, into the
    account's home, notes what came from elsewhere and answers the words
    after `codex` that continue it."""
    if not isinstance(conversation, str) or not CONVERSATION_ID.match(conversation):
        raise Refused("conversation must be a conversation identifier")
    if source is None or not source.is_dir():
        raise Refused("source.home must be an existing folder")
    if os.path.realpath(source) == os.path.realpath(home):
        raise Refused("the conversation is already in this account")
    if not home.is_dir():
        raise Refused("account.home must be an existing folder")
    copied, wanted = {}, conversation
    for depth in range(1 + HANDOFF_PARENTS):
        origin = find_log(source, wanted)
        if origin is None:
            if depth == 0:
                raise Refused("the conversation has no log in the account it comes from")
            break
        part = copy_log(source, home, origin, wanted, depth == 0)
        if part is not None:
            copied[wanted] = part
        parent = log_head(origin).get("forked_from_id")
        if not isinstance(parent, str) or not CONVERSATION_ID.match(parent) or parent == wanted or parent in copied:
            break
        wanted = parent
    if copied:
        note = imported_ranges(home)
        for name, part in copied.items():
            note.setdefault(name, []).append(part)
        if not write_private(home / HANDOFF_NOTE, json.dumps(note, separators=(",", ":")).encode()):
            raise Refused("the account's home could not be written")
    return {"resume": ["resume", conversation]}


def account_home(arguments, field="account"):
    account = (arguments or {}).get(field) if isinstance(arguments, dict) else None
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
        elif name == "account_token_stats":
            payload = token_stats(home, arguments.get("since"))
        elif name == "account_handoff_prepare":
            payload = handoff_prepare(home, arguments.get("workspace"), arguments.get("conversation"))
        else:
            payload = handoff_apply(home, account_home(arguments, "source"), arguments.get("conversation"))
    except Refused as refusal:
        return {"isError": True, "content": [{"type": "text", "text": str(refusal)}]}
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-accounts", "version": "0.2.1"}}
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

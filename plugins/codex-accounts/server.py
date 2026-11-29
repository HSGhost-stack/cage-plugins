#!/usr/bin/env python3
"""Codex account adapter.

Answers, for one Codex account, who is signed in and how much of its usage
limits is left, from Codex's own files under the account's home folder:

  ~/.codex/auth.json                  the sign-in; only the id_token's claims
                                      (email, plan, workspace) are read
  ~/.codex/sessions/**/rollout-*.jsonl
                                      conversation logs; the last token_count
                                      event carries the usage limits

It never starts Codex, signs in, refreshes a token or writes anything, and it
never returns a token. Called by the workbench only, one JSON-RPC message per
line on stdin and stdout.
"""

import base64
import json
import os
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

ACCOUNT_SCHEMA = {
    "type": "object",
    "required": ["account"],
    "properties": {
        "account": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "home": {"type": "string"}, "default": {"type": "boolean"}},
        }
    },
}
TOOLS = [
    {"name": "account_identity",
     "description": "Reports who is signed in to one Codex account, read from the sign-in file in its home folder.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_quota",
     "description": "Reports how much of the five-hour and weekly usage limits of one Codex account is left, read from its latest conversation log.",
     "inputSchema": ACCOUNT_SCHEMA},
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


def quota(home):
    limits, observed = latest_limits(home)
    if limits is None:
        return {"status": "unavailable", "scope": "", "windows": []}
    now = int(time.time())
    observed = min(observed, now)
    windows = []
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool) or used != used:
            continue
        minutes = window.get("window_minutes")
        key, label = window_name(minutes, slot)
        if any(w["key"] == key for w in windows):
            key, label = slot, slot.capitalize()
        resets_at = unix_time(window.get("resets_at"))
        if resets_at <= 0:
            seconds = window.get("resets_in_seconds")  # Older Codex versions.
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0:
                resets_at = observed + int(seconds)
        windows.append({"key": key, "label": label, "kind": "window",
                        "remaining_percent": round(min(100.0, max(0.0, 100.0 - float(used))), 2),
                        "resets_at": max(0, resets_at), "observed_at": observed})
    if not windows:
        return {"status": "unavailable", "scope": "", "windows": []}
    return {"status": "reported", "scope": "", "windows": windows}


def account_home(arguments):
    account = (arguments or {}).get("account") if isinstance(arguments, dict) else None
    home = account.get("home") if isinstance(account, dict) else None
    if not isinstance(home, str) or not home.startswith("/"):
        return None
    return Path(home)


def handle_call(params):
    name = params.get("name")
    home = account_home(params.get("arguments"))
    if name not in ("account_identity", "account_quota"):
        return {"isError": True, "content": [{"type": "text", "text": "unknown tool: %s" % name}]}
    if home is None:
        return {"isError": True, "content": [{"type": "text", "text": "account.home must be an absolute path"}]}
    payload = identity(home) if name == "account_identity" else quota(home)
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}], "structuredContent": payload}


def answer(message):
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "codex-accounts", "version": "0.1.0"}}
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

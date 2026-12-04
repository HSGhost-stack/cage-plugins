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

It never starts Antigravity, signs in or writes anything. Called by the
workbench only, one JSON-RPC message per line on stdin and stdout.
"""

import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

STATUS_PATH = "exa.language_server_pb.LanguageServerService/GetUserStatus"
SUMMARY_PATH = "exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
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
     "description": "Reports who is signed in to one Antigravity account, from its running app or the files in its home folder.",
     "inputSchema": ACCOUNT_SCHEMA},
    {"name": "account_quota",
     "description": "Reports how much quota each group of models of one Antigravity account has left (its tightest weekly or five-hour limit), asked of its running app.",
     "inputSchema": ACCOUNT_SCHEMA},
]


class Unreachable(Exception):
    """The app runs but did not answer."""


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
                     "x-codeium-csrf-token": token})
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
    try:
        summary = ask_app(home, SUMMARY_PATH)
    except Unreachable:
        summary = None
    groups, members = group_windows(summary, now)
    if groups:
        # The model in use counts against its group: the one whose models
        # its label starts with. Unknown, every group counts.
        label = model_label(status, scope).lower()
        scope = next((key for key, names in members.items()
                      if label and any(label.startswith(n.lower()) for n in names)), "")
        return {"status": "reported", "scope": scope, "windows": groups}
    return {"status": "reported" if windows else "unavailable", "scope": scope, "windows": windows}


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
                "serverInfo": {"name": "antigravity-accounts", "version": "0.1.2"}}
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

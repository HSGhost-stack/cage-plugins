"""Driver contract: sessions() -> rows, send(row, text, ticket, options=None), read(row) -> turns."""
import json
import os
from pathlib import Path
import select
import subprocess
import time

PASSTHROUGH_KEYS = ("model", "effort", "approval_policy", "sandbox")


def adapter_command(config):
    """Bridge standard local app scripts only. Leave custom MCP commands intact."""
    cmd = config["command"]
    client = config["client"]
    if (client in ("codex", "antigravity") and len(cmd) >= 2
            and Path(cmd[0]).name.startswith("python")
            and cmd[1:-1] in ([], ["-u"]) and Path(cmd[-1]).is_absolute()
            and Path(cmd[-1]).parts[-2:] == (client + "-app", "server.py")):
        return [*cmd[:-1], str(Path(__file__).resolve().with_name("app_bridge.py")), client, cmd[-1]]
    return cmd


class Conversations:
    """Persistent Cage conversations adapter. One child per configured account."""
    def __init__(self, config):
        self.config = config
        self.proc = None
        self.seq = 0
        self.buffer = b""
        self.send_options = None

    def close(self):
        p, self.proc = self.proc, None
        if p is None:
            return
        p.stdin.close()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdout.close()
        self.buffer = b""

    def rpc(self, method, params):
        self.seq += 1
        request = {"jsonrpc": "2.0", "method": method, "params": params}
        if method != "notifications/initialized":
            request["id"] = self.seq
        p = self.proc
        p.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        p.stdin.flush()
        if "id" not in request:
            return
        deadline = time.monotonic() + 45
        while True:
            while b"\n" not in self.buffer:
                left = deadline - time.monotonic()
                if left <= 0 or not select.select([p.stdout], [], [], left)[0]:
                    raise TimeoutError("Adapter timeout. Check delivery before retrying.")
                chunk = os.read(p.stdout.fileno(), 65536)
                if not chunk:
                    raise OSError("Adapter closed. Check delivery before retrying.")
                self.buffer += chunk
                if len(self.buffer) > 32 * 1024 * 1024:
                    raise ValueError("Adapter response too large")
            line, self.buffer = self.buffer.split(b"\n", 1)
            reply = json.loads(line)
            if reply.get("id") == self.seq:
                if "error" in reply:
                    raise ValueError(reply["error"]["message"])
                return reply["result"]

    def _ensure_started(self):
        if self.proc is not None:
            return
        self.proc = subprocess.Popen(adapter_command(self.config), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, cwd=self.config.get("cwd"))
        self.rpc("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                "clientInfo": {"name": "agent-link", "version": "0.2.4"}})
        self.rpc("notifications/initialized", {})
        if self.send_options is None:
            opts = set()
            try:
                listed = self.rpc("tools/list", {})
                tools = listed.get("tools") if isinstance(listed, dict) else None
                for item in tools if isinstance(tools, list) else []:
                    if isinstance(item, dict) and item.get("name") == "conversation_send":
                        props = (item.get("inputSchema") or {}).get("properties") or {}
                        opts = {k for k in PASSTHROUGH_KEYS if k in props}
                        break
            except (ValueError, KeyError, TypeError):
                opts = set()
            self.send_options = opts

    def supported_options(self):
        if self.send_options is None:
            try:
                self._ensure_started()
            except Exception:
                self.close()
                raise
        return [k for k in PASSTHROUGH_KEYS if k in (self.send_options or ())]

    def call(self, name, **fields):
        try:
            self._ensure_started()
            args = dict(fields, account=self.config["account"])
            result = self.rpc("tools/call", {"name": name, "arguments": args})
        except Exception:
            self.close()
            raise
        if result.get("isError"):
            raise ValueError(result["content"][0]["text"])
        if "structuredContent" in result:
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])

    def sessions(self):
        return self.call("conversations_list", workspaces=self.config["workspaces"])["conversations"]

    def send(self, row, text, ticket, options=None):
        fields = dict(id=row["id"], workspace=row["workspace"],
                      source=row["source"], text=text, request_id=ticket)
        if options:
            for key, value in options.items():
                if value not in (None, ""):
                    fields[key] = value
        return self.call("conversation_send", **fields)

    def stop(self, row):
        self.call("conversation_stop", id=row["id"])

    def respond(self, row, approval, allow):
        self.call("conversation_respond", id=row["id"], approval=approval, allow=allow)

    def read(self, row):
        return self.call("conversation_read", id=row["id"])["turns"]


DRIVERS = {"conversations": Conversations}

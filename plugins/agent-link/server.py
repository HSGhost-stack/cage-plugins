"""Route agent messages through configured local conversation drivers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

from adapters import DRIVERS

STRING = {"type": "string", "minLength": 1, "maxLength": 512}


def tool(name, description, fields, required=()):
    return {"name": "link_" + name, "description": description,
            "inputSchema": {"type": "object", "properties": fields,
                            "required": list(required), "additionalProperties": False}}


FILTERS = {"client": STRING, "account": STRING, "project": STRING,
           "exclude_id": STRING, "surface": STRING}
BOOL = {"type": "boolean"}
TOOLS = [
    tool("accounts", "List configured account aliases, supported actions and surfaces for the project.",
         {"client": STRING, "project": STRING}),
    tool("peers", "List allowed conversations by same folder, desktop, then recency. Use exclude_id to skip your own thread.", FILTERS),
    tool("send", "Send a message. For a fresh conversation set new_session=true with client and account. Defaults to desktop for new conversations. Use target for follow-ups.",
         {**FILTERS, "target": STRING, "new_session": BOOL, "text": dict(STRING, maxLength=8000)}, ["text"]),
    tool("reply", "Check the linked turn's progress, reply and approval status by ticket.",
         {"ticket": STRING}, ["ticket"]),
    tool("stop", "Request cancellation of the active turn sent using this ticket.",
         {"ticket": STRING}, ["ticket"]),
]
PANEL = [
    tool("activity", "List recent local messages for review.", {}),
    tool("review", "Show the selected turn and current approval request.", {"ticket": STRING}, ["ticket"]),
    tool("decide", "Submit a decision for the selected pending request.",
         {"ticket": STRING, "approval": STRING, "allow": BOOL}, ["ticket", "approval", "allow"]),
]
for entry in PANEL:
    entry["_meta"] = {"ui": {"visibility": ["app"]}}


def folder(path):
    if not os.path.isabs(path):
        raise ValueError("Expected absolute project path")
    return os.path.realpath(path)


def target_id(row):
    key = json.dumps([row[k] for k in ("client", "account", "id", "source", "workspace")])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def marker(ticket):
    return f"[Agent Link {ticket}]"


class Route:
    def __init__(self, entry):
        self.client = entry["client"]
        self.account = entry["account"]["id"]
        self.roots = [folder(p) for p in entry["workspaces"]]
        self.driver = DRIVERS[entry.get("driver", "conversations")](entry)
        defaults = ["desktop"] if self.client == "antigravity" else ["desktop", "cli"]
        self.surfaces = entry.get("surfaces", defaults)
        if (not isinstance(self.surfaces, list) or not self.surfaces
                or not all(isinstance(v, str) and v for v in self.surfaces)
                or (self.client in ("antigravity", "codex") and not set(self.surfaces) <= set(defaults))):
            raise ValueError(f"Invalid surfaces for {self.client}")
        supported = {"send", "create", "reply"}
        if self.client == "codex":
            supported.update(["stop", "review"])
        # Other drivers can explicitly declare additional operations.
        if self.client not in ("codex", "antigravity"):
            supported.update(entry.get("capabilities", []))
        self.actions = supported.intersection(entry.get("actions", supported))
        if "send" not in self.actions:
            self.actions.discard("create")
        if "reply" not in self.actions:
            self.actions.difference_update(["review", "stop"])

    def accepts(self, path):
        return any(os.path.commonpath([root, path]) == root for root in self.roots)

    def require(self, action):
        if action not in self.actions:
            raise ValueError(f"{self.client}/{self.account} does not support or allow {action}")


class Relay:
    def __init__(self, config, default, panel=False):
        self.default = default
        self.routes = {}
        self.tickets = {}
        self.tools = TOOLS + (PANEL if panel else [])
        if not config.exists():
            return
        for entry in json.loads(config.read_text(encoding="utf8")):
            route = Route(entry)
            key = (route.client, route.account)
            if key in self.routes:
                raise ValueError("Duplicate client/account pair")
            self.routes[key] = route

    def close(self):
        for route in self.routes.values():
            route.driver.close()

    def matching(self, args):
        if not self.routes:
            raise ValueError("Configure ~/.cage-agent-link/routes.json first")
        return [r for r in self.routes.values()
                if r.client == args.get("client", r.client) and r.account == args.get("account", r.account)]

    def candidates(self, a, project):
        exclude = a.get("exclude_id", os.environ.get("CODEX_THREAD_ID"))
        rows, errors = [], []
        for route in self.matching(a):
            try:
                for item in route.driver.sessions():
                    if item.get("archived") or not item["id"] or item["id"] == exclude:
                        continue
                    root = folder(item["workspace"])
                    source = item["source"]
                    if not route.accepts(root) or source not in route.surfaces or source != a.get("surface", source):
                        continue
                    row = dict(client=route.client, account=route.account, id=item["id"],
                               source=source, workspace=root, title=(item.get("title") or "")[:120],
                               same_project=root == project, running=bool(item.get("running")),
                               updated=item.get("updated_at") or 0)
                    row["target"] = target_id(row)
                    if row["target"] == a.get("target", row["target"]):
                        rows.append(row)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                errors.append(f"{route.client}/{route.account}: {exc}")
        rows.sort(key=lambda r: (not r["same_project"], r["source"] != "desktop",
                                 -r["updated"], r["target"]))
        return rows, errors

    def create(self, args, project):
        if "target" in args or "client" not in args:
            raise ValueError("A new conversation requires client and no target")
        routes = [r for r in self.matching(args) if r.accepts(project)]
        if len(routes) != 1:
            raise ValueError("Select one allowed client/account for this folder using link_accounts")
        route = routes[0]
        route.require("create")
        source = args.get("surface", "desktop" if "desktop" in route.surfaces else route.surfaces[0])
        if source not in route.surfaces or not os.path.isdir(project):
            raise ValueError("Unsupported surface or missing project directory")
        return dict(client=route.client, account=route.account, source=source,
                    id="", workspace=project, same_project=True)

    def send(self, row, text):
        route = self.routes[row["client"], row["account"]]
        route.require("send")
        ticket = str(uuid.uuid4())
        created = not row["id"]
        result = route.driver.send(row, marker(ticket) + "\n" + text, ticket) or {}
        if created:
            ident = result.get("id")
            if not isinstance(ident, str) or not ident.strip():
                raise ValueError("Missing new conversation id. Check the app before retrying.")
            row["id"] = ident
            row["target"] = target_id(row)
        if (result.get("id", row["id"]) != row["id"] or
                (result.get("workspace") and folder(result["workspace"]) != row["workspace"]) or
                result.get("source", row["source"]) != row["source"]):
            raise ValueError("Destination mismatch after send. Check the app before retrying.")
        row["running"] = result.get("running")
        self.tickets[ticket] = (route, row, time.time())
        if len(self.tickets) > 500:
            del self.tickets[next(iter(self.tickets))]
        return {"sent": True, "created": created, "peer": row, "ticket": ticket}

    def turn(self, name, args):
        ticket = args["ticket"]
        if ticket not in self.tickets:
            raise ValueError("Unknown or expired ticket")
        route, row, _ = self.tickets[ticket]
        route.require("reply")
        turns = route.driver.read(row)
        found = next((t for t in reversed(turns)
                      if (t.get("prompt") or "").split("\n", 1)[0].rstrip() == marker(ticket)), None)
        current = found is not None and found is turns[-1]
        approval = found.get("approval") if current else None
        if name == "link_stop":
            route.require("stop")
            if not current or found.get("status") != "running":
                raise ValueError("Ticket is not the active turn")
            route.driver.stop(row)
            return {"stop_requested": True}
        if name == "link_decide":
            route.require("review")
            if not approval or approval.get("id") != args["approval"]:
                raise ValueError("Request changed or expired. Refresh before deciding.")
            route.driver.respond(row, args["approval"], args["allow"])
            return {"submitted": True}
        if not found:
            return {"status": "pending"}
        result = {key: found.get(key) or "" for key in ("status", "progress", "text", "error")}
        result["needs_approval"] = bool(approval)
        result["can_stop"] = current and result["status"] == "running" and "stop" in route.actions
        if name == "link_review":
            result["prompt"] = found["prompt"].partition("\n")[2]
            if "review" in route.actions:
                result["approval"] = approval
        return result

    def call(self, name, args):
        schema = next((t["inputSchema"] for t in self.tools if t["name"] == name), None)
        if not schema or not isinstance(args, dict) or set(schema["required"]) - args.keys():
            raise ValueError("Unknown tool or missing arguments")
        for key, value in args.items():
            spec = schema["properties"].get(key)
            if not spec:
                raise ValueError("Unexpected " + key)
            if spec["type"] == "boolean":
                valid = type(value) is bool
            else:
                valid = isinstance(value, str) and value.strip() and len(value) <= spec["maxLength"]
            if not valid:
                raise ValueError("Invalid " + key)
        if name == "link_activity":
            return [{"ticket": ticket, "peer": row, "sent": sent}
                    for ticket, (_, row, sent) in reversed(self.tickets.items())][:50]
        if "ticket" in args:
            return self.turn(name, args)
        project = folder(args.get("project", self.default))
        if name == "link_accounts":
            return [{"client": r.client, "account": r.account, "surfaces": r.surfaces,
                     "actions": sorted(r.actions), "project": project, "project_allowed": r.accepts(project)}
                    for r in self.matching(args)]
        if args.get("new_session"):
            return self.send(self.create(args, project), args["text"])
        rows, errors = self.candidates(args, project)
        if name == "link_peers":
            return {"peers": rows, "errors": errors}
        if not any(k in args for k in ("target", "client", "account")):
            raise ValueError("Specify target, client or account")
        if errors and "target" not in args:
            raise ValueError("Incomplete discovery. Select an explicit target. " + str(errors))
        if not rows:
            raise ValueError("No matching conversation. " + str(errors))
        if rows[0]["running"]:
            raise ValueError("Selected conversation busy. Wait or select another target.")
        return self.send(rows[0], args["text"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-dir", default=os.getcwd())
    parser.add_argument("--home", type=Path, default=Path.home() / ".cage-agent-link")
    parser.add_argument("--panel", action="store_true")
    options = parser.parse_args()
    config = options.home / "routes.json"
    if not config.exists() and options.home == Path.home() / ".cage-agent-link":
        config = Path(__file__).with_name("local-routes.json")
    hub = Relay(config, options.project_dir, options.panel)
    try:
        for line in sys.stdin.buffer:
            reply = {"jsonrpc": "2.0", "id": None}
            try:
                req = json.loads(line)
                if "id" not in req:
                    continue
                reply["id"] = req["id"]
                method = req["method"]
                params = req.get("params", {})
                if method == "initialize":
                    reply["result"] = {"protocolVersion": params["protocolVersion"],
                                       "capabilities": {"tools": {}},
                                       "serverInfo": {"name": "agent-link", "version": "0.2.0"}}
                elif method == "ping":
                    reply["result"] = {}
                elif method == "tools/list":
                    reply["result"] = {"tools": hub.tools}
                elif method == "tools/call":
                    try:
                        data = hub.call(params["name"], params.get("arguments", {}))
                        reply["result"] = {"content": [{"type": "text", "text": json.dumps(data)}]}
                    except (ValueError, OSError, KeyError, TypeError, IndexError) as exc:
                        reply["result"] = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
                else:
                    reply["error"] = {"code": -32601, "message": "Method not found"}
            except (ValueError, TypeError, KeyError, AttributeError):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            print(json.dumps(reply), flush=True)
    finally:
        hub.close()


if __name__ == "__main__":
    main()

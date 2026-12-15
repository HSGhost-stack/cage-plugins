"""Route agent messages through configured local conversation drivers."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import uuid

from adapters import DRIVERS

VERSION = "0.2.1"
STRING = {"type": "string", "minLength": 1, "maxLength": 512}
TARGET_ITEM = {
    "type": "object",
    "properties": {"client": STRING, "account": STRING},
    "required": ["client", "account"],
    "additionalProperties": False,
}


def tool(name, description, fields, required=()):
    return {"name": "link_" + name, "description": description,
            "inputSchema": {"type": "object", "properties": fields,
                            "required": list(required), "additionalProperties": False}}


FILTERS = {"client": STRING, "account": STRING, "project": STRING,
           "exclude_id": STRING, "surface": STRING}
BOOL = {"type": "boolean"}
TOOLS = [
    tool("accounts", "List configured account aliases, supported actions, surfaces and allowed workspaces for the project.",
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
    tool("state", "Inspect active project directory, shared folders, route authorizations and configuration state.",
         {"project": STRING}),
    tool("authorize", "Add or remove an explicitly selected workspace directory for selected client/account routes.",
         {"action": {"type": "string", "enum": ["add", "remove"]},
          "workspace": STRING,
          "targets": {"type": "array", "minItems": 1, "maxItems": 64, "items": TARGET_ITEM}},
         ["action", "workspace", "targets"]),
]
for entry in PANEL:
    entry["_meta"] = {"ui": {"visibility": ["app"]}}


def folder(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ValueError("Expected absolute project path")
    return os.path.realpath(path)


def target_id(row):
    key = json.dumps([row[k] for k in ("client", "account", "id", "source", "workspace")])
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def marker(ticket):
    return f"[Agent Link {ticket}]"


def _validate_value(spec, value, key="argument"):
    kind = spec.get("type")
    if kind == "boolean":
        valid = type(value) is bool
    elif kind == "array":
        if not isinstance(value, list):
            raise ValueError("Invalid " + key)
        if len(value) < spec.get("minItems", 0) or len(value) > spec.get("maxItems", len(value)):
            raise ValueError("Invalid " + key)
        item_spec = spec.get("items")
        if item_spec:
            for item in value:
                _validate_value(item_spec, item, key)
        return
    elif kind == "object":
        if not isinstance(value, dict):
            raise ValueError("Invalid " + key)
        required = set(spec.get("required", ()))
        if required - value.keys():
            raise ValueError("Invalid " + key)
        props = spec.get("properties", {})
        for k, v in value.items():
            sub = props.get(k)
            if not sub:
                if spec.get("additionalProperties", True) is False:
                    raise ValueError("Unexpected " + k)
                continue
            _validate_value(sub, v, k)
        return
    else:
        max_len = spec.get("maxLength", 512)
        valid = isinstance(value, str) and bool(value.strip()) and len(value) <= max_len
        if valid and "enum" in spec:
            valid = value in spec["enum"]
    if not valid:
        raise ValueError("Invalid " + key)


class Route:
    def __init__(self, entry):
        if not isinstance(entry, dict):
            raise ValueError("Route entry must be an object")
        self.entry = copy.deepcopy(entry)
        self.client = entry["client"]
        account = entry["account"]
        if not isinstance(account, dict) or not isinstance(account.get("id"), str) or not account["id"].strip():
            raise ValueError("Route account.id is required")
        self.account = account["id"]
        workspaces = entry["workspaces"]
        if not isinstance(workspaces, list):
            raise ValueError("Route workspaces must be a list")
        self.roots = list(dict.fromkeys(folder(p) for p in workspaces))
        self.driver = DRIVERS[entry.get("driver", "conversations")](copy.deepcopy(entry))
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
    def __init__(self, config, default, panel=False, fallback=None, writable=None, shared_roots=None):
        self.default = default
        self.primary_config = Path(config)
        self.fallback_config = Path(fallback) if fallback else None
        self.writable_config = Path(writable) if writable else self.primary_config
        self.shared_roots_path = Path(shared_roots) if shared_roots else None
        self.routes = {}
        self.tickets = {}
        self.tools = TOOLS + (PANEL if panel else [])
        self._active_config = None
        self._config_sig = ("init",)
        self._config_error = ""
        self.reload_if_changed(raise_on_error=not panel)

    def _resolve_config(self):
        if self.primary_config.exists():
            return self.primary_config
        if self.fallback_config is not None and self.fallback_config.exists():
            return self.fallback_config
        return None

    @staticmethod
    def _config_signature(path):
        if path is None:
            return None
        st = path.stat()
        return (str(path), st.st_mtime_ns, st.st_size, getattr(st, "st_ino", 0))

    def reload_if_changed(self, raise_on_error=True):
        target = self._resolve_config()
        try:
            sig = self._config_signature(target)
        except OSError as exc:
            self._config_error = str(exc)
            if raise_on_error:
                raise ValueError(self._config_error) from exc
            return False

        if sig == self._config_sig:
            if self._config_error and raise_on_error:
                raise ValueError(self._config_error)
            return False

        old_routes = self.routes
        if target is None:
            for route in old_routes.values():
                route.driver.close()
            self.routes = {}
            self._active_config = None
            self._config_error = ""
            self._config_sig = None
            return True

        new_routes = {}
        reused = set()
        try:
            entries = json.loads(target.read_text(encoding="utf8"))
            if not isinstance(entries, list):
                raise ValueError("Routes config must be a JSON list")
            for entry in entries:
                if not isinstance(entry, dict):
                    raise ValueError("Route entry must be an object")
                client = entry["client"]
                account = entry["account"]["id"]
                key = (client, account)
                if key in new_routes:
                    raise ValueError("Duplicate client/account pair")
                prev = old_routes.get(key)
                if prev is not None and prev.entry == entry:
                    new_routes[key] = prev
                    reused.add(key)
                else:
                    new_routes[key] = Route(entry)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            for key, route in new_routes.items():
                if key not in reused:
                    route.driver.close()
            self._config_error = f"Failed to load {target.name}: {exc}"
            if raise_on_error:
                raise ValueError(self._config_error) from exc
            return False

        for key, route in old_routes.items():
            if key not in reused:
                route.driver.close()
        self.routes = new_routes
        self._active_config = target
        self._config_error = ""
        self._config_sig = sig
        return True

    def close(self):
        for route in self.routes.values():
            route.driver.close()

    def _default_project(self):
        try:
            return folder(self.default)
        except (OSError, ValueError):
            return self.default

    def _discover_shared_projects(self):
        candidates = []
        if isinstance(self.default, str) and os.path.isabs(self.default):
            try:
                candidates.append(folder(self.default))
            except (OSError, ValueError):
                pass
        if self.shared_roots_path is not None and self.shared_roots_path.is_file():
            try:
                data = json.loads(self.shared_roots_path.read_text(encoding="utf8"))
                roots = data.get("roots") if isinstance(data, dict) else None
                if isinstance(roots, list):
                    for item in roots:
                        if isinstance(item, str) and os.path.isabs(item):
                            try:
                                candidates.append(folder(item))
                            except (OSError, ValueError):
                                pass
            except (OSError, ValueError):
                pass
        return list(dict.fromkeys(candidates))

    def state(self, project=None):
        default_project = self._default_project()
        shared = self._discover_shared_projects()
        shared_set = set(shared)
        selected = folder(project) if project else default_project

        ordered = []
        for candidate in [selected, default_project, *shared]:
            if isinstance(candidate, str) and os.path.isabs(candidate):
                try:
                    norm = folder(candidate)
                    if norm not in ordered:
                        ordered.append(norm)
                except (OSError, ValueError):
                    pass
        for route in self.routes.values():
            for root in route.roots:
                if root not in ordered:
                    ordered.append(root)

        projects = [
            {
                "path": p,
                "active": bool(default_project and p == default_project),
                "shared": p in shared_set,
                "exists": os.path.isdir(p),
                "authorized_count": sum(1 for r in self.routes.values() if r.accepts(p)),
                "desktop_authorized_count": sum(
                    1 for r in self.routes.values()
                    if r.accepts(p) and "desktop" in r.surfaces and {"create", "send"} <= r.actions
                ),
            }
            for p in ordered
        ]
        routes = [
            {
                "client": r.client,
                "account": r.account,
                "surfaces": list(r.surfaces),
                "actions": sorted(r.actions),
                "workspaces": list(r.roots),
                "can_create_desktop": "desktop" in r.surfaces and {"create", "send"} <= r.actions,
            }
            for r in self.routes.values()
        ]
        return {
            "default_project": default_project,
            "selected_project": selected,
            "config_path": str(self._active_config) if self._active_config else "",
            "primary_config": str(self.primary_config),
            "using_fallback": bool(self._active_config and self._active_config != self.primary_config),
            "config_error": self._config_error,
            "shared_projects": shared,
            "projects": projects,
            "routes": routes,
        }

    def authorize(self, args):
        action = args["action"]
        target_dir = folder(args["workspace"])
        if action == "add" and not os.path.isdir(target_dir):
            raise ValueError(f"Workspace directory does not exist: {target_dir}")
        target_keys = list(dict.fromkeys((t["client"], t["account"]) for t in args["targets"]))
        for key in target_keys:
            if key not in self.routes:
                raise ValueError(f"Unknown client/account route: {key[0]}/{key[1]}")

        source = self._resolve_config()
        if source is None:
            raise ValueError("Configure ~/.cage-agent-link/routes.json first")
        raw_entries = json.loads(source.read_text(encoding="utf8"))
        if not isinstance(raw_entries, list):
            raise ValueError("Routes config must be a JSON list")

        updated_entries = copy.deepcopy(raw_entries)
        matched = set()
        for entry in updated_entries:
            key = (entry["client"], entry["account"]["id"])
            if key not in target_keys:
                continue
            matched.add(key)
            workspaces = list(dict.fromkeys(folder(p) for p in entry.get("workspaces", [])))
            if action == "add":
                if target_dir not in workspaces:
                    workspaces.append(target_dir)
            else:
                workspaces = [p for p in workspaces if p != target_dir]
            entry["workspaces"] = workspaces
            # Validate updated entry before writing.
            Route(entry).driver.close()

        if len(matched) != len(target_keys):
            missing = sorted(f"{c}/{a}" for c, a in set(target_keys) - matched)
            raise ValueError("Route not found in config: " + ", ".join(missing))

        self.writable_config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self.writable_config.parent, prefix=".routes.", suffix=".tmp")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as out:
                json.dump(updated_entries, out, indent=2, ensure_ascii=False)
                out.write("\n")
            os.chmod(tmp, 0o600)
            tmp.replace(self.writable_config)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

        self.reload_if_changed(raise_on_error=True)
        return {
            "updated": True,
            "action": action,
            "workspace": target_dir,
            "config_path": str(self.writable_config),
            "state": self.state(target_dir),
        }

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
        _, row, _ = self.tickets[ticket]
        route = self.routes.get((row["client"], row["account"]))
        if route is None or not route.accepts(row["workspace"]) or row["source"] not in route.surfaces:
            raise ValueError("Route or workspace authorization is no longer active")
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
            _validate_value(spec, value, key)
        if name == "link_state":
            self.reload_if_changed(raise_on_error=False)
            return self.state(args.get("project"))
        self.reload_if_changed(raise_on_error=True)
        if name == "link_authorize":
            return self.authorize(args)
        if name == "link_activity":
            return [{"ticket": ticket, "peer": row, "sent": sent}
                    for ticket, (_, row, sent) in reversed(self.tickets.items())][:50]
        if "ticket" in args:
            return self.turn(name, args)
        project = folder(args.get("project", self.default))
        if name == "link_accounts":
            return [{"client": r.client, "account": r.account, "surfaces": r.surfaces,
                     "actions": sorted(r.actions), "project": project,
                     "project_allowed": r.accepts(project), "workspaces": list(r.roots)}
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
    parser.add_argument("--shared-roots", type=Path, default=None)
    parser.add_argument("--panel", action="store_true")
    options = parser.parse_args()
    primary = options.home / "routes.json"
    default_home = options.home == Path.home() / ".cage-agent-link"
    fallback = Path(__file__).with_name("local-routes.json") if default_home else None
    shared_roots = options.shared_roots
    if shared_roots is None and default_home:
        shared_roots = Path.home() / ".local/share/mcp-relay/search.status.json"
    hub = Relay(primary, options.project_dir, options.panel,
                fallback=fallback, writable=primary, shared_roots=shared_roots)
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
                                       "serverInfo": {"name": "agent-link", "version": VERSION}}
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

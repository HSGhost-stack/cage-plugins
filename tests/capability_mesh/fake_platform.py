"""A stand-in for the host platform API (plugin platform contract v1), served
over a Unix socket. Secrets live only in this fake "vault"; upstream traffic goes
to a ReplaySender, so nothing reaches the network."""

from __future__ import annotations

import base64
import json
import os
import socketserver
import tempfile
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from mesh_kernel.adapters.manifest import host_allowed
from mesh_kernel.transport.sender import Outgoing

TOKEN = "f" * 64


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class FakePlatform:
    def __init__(self, upstream, features=("secrets", "inject", "release", "nodes", "egress", "netns", "events"), ceiling=None) -> None:
        self.upstream = upstream
        self.features = list(features)
        #: the manifest's platform.secrets.hosts; None = not enforced
        self.ceiling = ceiling
        self.outside_approved: list[str] = []
        #: the "run in the credential's namespace" prefix the fake hands out
        self.netns_exec = ["env", "MESH_FAKE_NETNS=1"]
        self.vault: dict[str, dict[str, Any]] = {}  # id -> credential record (+ "value")
        self.pending_values: dict[str, str] = {}  # what "the user" types into the window
        self.nodes = {"node-tokyo": {"id": "node-tokyo", "name": "Tokyo 2", "region": "JP", "online": True, "environment": False}}
        self.approved_nodes: set[str] = set()
        self.oauth_recipes = {"openai-codex", "test-vendor"}  # the manifest's declared recipes
        self.declared_recipes = set(self.oauth_recipes)
        self.log: list[dict[str, Any]] = []
        self.dir = Path(tempfile.mkdtemp(prefix="fakeplat-"))
        self.socket = str(self.dir / "p.sock")
        plat = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _json(self, status: int, obj: Any, headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _err(self, status: int, code: str, http_route: bool = False) -> None:
                self._json(status, {"error": {"code": code, "message": f"fake: {code}"}}, {"X-Plugin-Error": code} if http_route else None)

            def _body(self) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(n) if n else b""

            def _auth(self) -> bool:
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._err(401, "unauthorized")
                    return False
                return True

            def do_GET(self):
                if not self._auth():
                    return
                p = urlparse(self.path).path
                if p == "/v1/capabilities":
                    return self._json(200, {"api": 1, "plugin": "capability-mesh", "kind": "guest", "features": plat.features, "limits": {}})
                if p == "/v1/nodes":
                    return self._json(200, {"nodes": list(plat.nodes.values())})
                if p.startswith("/v1/credentials/"):
                    cid = p.split("/")[3]
                    rec = plat.vault.get(cid)
                    return self._json(200, plat.public(rec)) if rec else self._err(404, "not_found")
                if p == "/v1/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'event: node\ndata: {"node":"node-tokyo","online":false}\n\n')
                    return
                self._err(404, "not_supported")

            def do_DELETE(self):
                if not self._auth():
                    return
                cid = urlparse(self.path).path.split("/")[3]
                plat.vault.pop(cid, None)
                self._json(200, {"ok": True})

            def do_PUT(self):
                if not self._auth():
                    return
                parts = urlparse(self.path).path.split("/")
                body = json.loads(self._body() or b"{}")
                cid = parts[3]
                if len(parts) == 5 and parts[4] == "node":
                    rec = plat.vault.get(cid)
                    if not rec:
                        return self._err(404, "not_found")
                    node = body.get("node", "")
                    if node and node not in plat.nodes:
                        return self._err(404, "node_not_found")
                    plat.approved_nodes.add(node) if node else None
                    rec["node"] = node
                    rec["node_state"] = "approved" if node else "environment"
                    return self._json(200, plat.public(rec))
                if cid in plat.vault and plat.vault[cid]["kind"] == "secret":
                    return self._err(409, "conflict")
                plat.vault[cid] = {"id": cid, "handle": f"capability-mesh/{cid}", "kind": "network", "label": body.get("label", ""), "node": "", "node_state": "environment"}
                return self._json(200, plat.public(plat.vault[cid]))

            def do_POST(self):
                if not self._auth():
                    return
                p = urlparse(self.path).path
                body = self._body()
                if p == "/v1/secrets/request":
                    req = json.loads(body)
                    cid = req["id"]
                    plat.log.append({"op": "secrets_request", "id": cid, "console_url": req.get("console_url")})
                    if not plat.check_ceiling(req.get("hosts") or []):
                        return self._err(403, "host_not_allowed")
                    value = plat.pending_values.get(cid)
                    if value is None:
                        return self._err(409, "user_cancelled")
                    created = cid not in plat.vault
                    rec = plat.vault.setdefault(cid, {"id": cid, "handle": f"capability-mesh/{cid}", "kind": "secret", "node": req.get("node", ""), "node_state": "approved" if req.get("node") else "environment"})
                    rec.update({"kind": "secret", "value": value, "hosts": req.get("hosts") or rec.get("hosts"), "inject": req.get("inject") or rec.get("inject"), "label": req.get("label", "")})
                    return self._json(200, {"handle": rec["handle"], "created": created})
                if p == "/v1/oauth/login":
                    from mesh_kernel.transport.platform import INLINE_RECIPE_FIELD

                    req = json.loads(body)
                    cid = req["id"]
                    token = plat.pending_values.get(cid)  # what the host's sign-in would obtain
                    if not plat.check_ceiling(req.get("hosts") or []):
                        return self._err(403, "host_not_allowed")
                    inline = req.get(INLINE_RECIPE_FIELD)
                    if inline is not None:
                        if "extra_hosts" not in plat.features:
                            return self._err(400, "bad_request")
                        if inline.get("id") in plat.declared_recipes:
                            return self._err(409, "conflict")
                        if req.get("recipe") not in (None, inline.get("id")):
                            return self._err(400, "bad_request")
                        plat.log.append({"op": "inline_recipe", "recipe": inline})
                        plat.oauth_recipes.add(inline["id"])
                    if token is None or req.get("recipe") not in plat.oauth_recipes:
                        return self._err(404 if token else 409, "not_found" if token else "user_cancelled")
                    created = cid not in plat.vault
                    rec = plat.vault.setdefault(cid, {"id": cid, "handle": f"capability-mesh/{cid}", "node": req.get("node", ""), "node_state": "environment"})
                    rec.update({"kind": "oauth", "recipe": req["recipe"], "value": token, "hosts": req.get("hosts") or rec.get("hosts"),
                                "inject": req.get("inject") or rec.get("inject") or {"type": "header", "name": "Authorization", "prefix": "Bearer "}})
                    plat.log.append({"op": "oauth_login", "recipe": req["recipe"], "id": cid, "console_url": req.get("console_url")})
                    return self._json(200, {"handle": rec["handle"], "created": created})
                if p == "/v1/http":
                    env = json.loads(base64.urlsafe_b64decode(self.headers["X-Plugin-Request"] + "=="))
                    plat.log.append({"op": "http", **{k: v for k, v in env.items() if k != "headers"}, "plugin_sent_auth": any(h.lower() == "authorization" for h in env.get("headers") or {})})
                    rec = plat.vault.get(env["credential"])
                    if not rec or rec.get("kind") not in ("secret", "oauth"):
                        return self._err(404, "not_found", True)
                    u = urlparse(env["url"])
                    if u.scheme != "https":
                        return self._err(403, "url_not_allowed", True)
                    if not host_allowed(u.hostname or "", rec.get("hosts") or []):
                        return self._err(403, "host_not_allowed", True)
                    node = rec.get("node")
                    if node and not plat.nodes.get(node, {}).get("online"):
                        return self._err(503, "node_offline", True)
                    headers = dict(env.get("headers") or {})
                    url = env["url"]
                    inj = rec["inject"]
                    if inj["type"] == "header":
                        headers[inj["name"]] = inj.get("prefix", "") + rec["value"]
                    elif inj["type"] == "query":
                        q = [kv for kv in parse_qsl(u.query) if kv[0] != inj["name"]] + [(inj["name"], rec["value"])]
                        url = urlunparse(u._replace(query=urlencode(q)))
                    else:
                        obj = json.loads(body or b"{}")
                        obj[inj["field"]] = rec["value"]
                        body = json.dumps(obj).encode()
                    resp = plat.upstream(Outgoing(env["method"], url, headers, body or None, float(env.get("timeout") or 300)), None)
                    raw = resp.body.replace(rec["value"].encode(), f"[secret:{rec['handle']}]".encode())
                    self.send_response(resp.status)
                    for k, v in resp.headers.items():
                        if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                            self.send_header(k, v)
                    self.send_header("X-Plugin-Upstream", "1")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if p.startswith("/v1/secrets/") and p.endswith("/release"):
                    if "release" not in plat.features:
                        return self._err(404, "not_supported")
                    cid = p.split("/")[3]
                    rec = plat.vault.get(cid)
                    if not rec or "value" not in rec:
                        return self._err(404, "not_found")
                    rec["released"] = True
                    return self._json(200, {"handle": rec["handle"], "value": rec["value"]})
                if p.startswith("/v1/credentials/") and p.endswith("/browser"):
                    if "browser" not in plat.features:
                        return self._err(404, "not_supported")
                    cid = p.split("/")[3]
                    if cid not in plat.vault:
                        return self._err(404, "not_found")
                    url = json.loads(body or b"{}").get("url", "")
                    from urllib.parse import urlparse as _up

                    u = _up(url)
                    if not (u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1") and u.port)):
                        return self._err(403, "url_not_allowed")
                    plat.log.append({"op": "browser", "id": cid, "url": url})
                    return self._json(200, {"opened": True})
                if p.startswith("/v1/credentials/") and p.endswith("/netns"):
                    cid = p.split("/")[3]
                    rec = plat.vault.get(cid) or {}
                    if rec.get("node"):
                        return self._json(200, {"mode": "node", "node": rec["node"], "exec": list(plat.netns_exec)})
                    return self._json(200, {"mode": "environment", "exec": []})
                self._err(404, "not_supported")

        self.server = _UnixServer(self.socket, H)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def check_ceiling(self, hosts: list[str]) -> bool:
        if self.ceiling is None:
            return True
        from mesh_kernel.transport.standalone import host_matches

        outside = [h for h in hosts if not (h in self.ceiling or host_matches(h, self.ceiling))]
        if outside and "extra_hosts" not in self.features:
            return False
        self.outside_approved += outside  # the user approved them in the host's window ("不在插件声明范围内")
        return True

    @staticmethod
    def public(rec: dict[str, Any] | None) -> dict[str, Any]:
        r = {k: v for k, v in (rec or {}).items() if k != "value"}
        if rec and "value" in rec:
            r["masked"] = "••••" + rec["value"][-4:]
        return r

    def env(self) -> dict[str, str]:
        return {"PLUGIN_PLATFORM_TOKEN": TOKEN, "PLUGIN_PLATFORM_URL": "http://platform.invalid", "PLUGIN_PLATFORM_SOCKET": self.socket}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        try:
            os.unlink(self.socket)
        except OSError:
            pass

"""Transports: standalone (keyring/encrypted file, proxies) and platform (contract v1, against a fake)."""

from __future__ import annotations

import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

from helpers import FAKE_KEY, RODIN, fal_rodin_routes

from fake_platform import FakePlatform
from mesh_kernel.credentials import Credential
from mesh_kernel.errors import EgressUnavailable, HostNotAllowed, IntegrityError, InvalidRequest, SecretMissing
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import (
    AuthSpec,
    HttpRequest,
    PlatformClient,
    PlatformTransport,
    ReplaySender,
    StandaloneTransport,
    select_transport,
)
from mesh_kernel.transport.platform import auth_to_inject, map_platform_error
from mesh_kernel.transport.secretstore import EncryptedFileBackend, MemoryBackend


class StandaloneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.sender = ReplaySender([{"method": "POST", "url": "https://api.v.example/*", "json": {"ok": True}}])
        self.t = StandaloneTransport(self.dir, MemoryBackend(), self.sender)
        self.cred = Credential(id="c1", adapter="openai", secret_ref="mesh/c1", hosts=["api.v.example"])
        self.t.secret_put(self.cred, FAKE_KEY)

    def send(self, auth, body=b'{"a":1}', cred=None):
        self.t.request(HttpRequest("POST", "https://api.v.example/x?y=1", {"Content-Type": "application/json"}, body, auth=auth), cred or self.cred)
        return self.sender.calls[-1]

    def test_auth_placements(self) -> None:
        self.assertEqual(self.send(AuthSpec("header", "X-Key", "{secret}")).headers["X-Key"], FAKE_KEY)
        self.assertIn(f"api_key={FAKE_KEY}", self.send(AuthSpec("query", "api_key", "{secret}")).url)
        self.assertEqual(json.loads(self.send(AuthSpec("body", "token", "{secret}")).body), {"a": 1, "token": FAKE_KEY})
        self.assertNotIn("Authorization", self.send(None).headers)

    def test_missing_secret_and_egress(self) -> None:
        with self.assertRaises(SecretMissing):
            self.send(AuthSpec(), cred=Credential(id="c2", adapter="openai", secret_ref="mesh/c2", hosts=["api.v.example"]))
        proxied = Credential(id="c1", adapter="openai", secret_ref="mesh/c1", hosts=["api.v.example"], egress={"mode": "proxy", "url": "http://127.0.0.1:8888"})
        self.assertEqual(self.send(AuthSpec(), cred=proxied).proxy, "http://127.0.0.1:8888")
        node = Credential(id="c1", adapter="openai", secret_ref="mesh/c1", hosts=["api.v.example"], egress={"mode": "node", "node": "tokyo"})
        with self.assertRaises(EgressUnavailable):
            self.send(AuthSpec(), cred=node)
        self.assertFalse(self.t.egress_status(node).available)

    def test_cli_token_env_and_proxy(self) -> None:
        sub = Credential(id="c1", adapter="codex_cli", kind="subscription", mode="release", secret_ref="mesh/c1", cli={"env": "CODEX_TOKEN"}, egress={"mode": "proxy", "url": "http://127.0.0.1:9"})
        launch = self.t.prepare_cli(sub, ["codex", "exec"], {})
        self.assertEqual(launch.env["CODEX_TOKEN"], FAKE_KEY)
        self.assertEqual(launch.env["HTTPS_PROXY"], "http://127.0.0.1:9")

    def test_proxy_url_validation_and_masking(self) -> None:
        with self.assertRaises(InvalidRequest):
            Credential(id="c", adapter="fal", egress={"mode": "proxy", "url": "file:///etc"}).validate()
        c = Credential(id="c", adapter="fal", egress={"mode": "proxy", "url": "http://user:pw@proxy.local:3128"}).validate()
        self.assertEqual(c.public()["egress"]["url"], "http://***@proxy.local:3128")


class EncryptedFileTests(unittest.TestCase):
    def test_roundtrip_tamper_and_passphrase(self) -> None:
        d = Path(tempfile.mkdtemp())
        b = EncryptedFileBackend(d)
        b.put("mesh/a", FAKE_KEY)
        raw = (d / "vault.json").read_text()
        self.assertNotIn(FAKE_KEY, raw)
        self.assertEqual(EncryptedFileBackend(d).get("mesh/a"), FAKE_KEY)
        data = json.loads(raw)
        data["entries"]["mesh/b"] = data["entries"]["mesh/a"]  # moved ciphertext must not open under another name
        (d / "vault.json").write_text(json.dumps(data))
        with self.assertRaises(IntegrityError):
            EncryptedFileBackend(d).get("mesh/b")
        b.delete("mesh/a")
        self.assertIsNone(b.get("mesh/a"))
        d2 = Path(tempfile.mkdtemp())
        EncryptedFileBackend(d2, passphrase="correct horse").put("k", "v1")
        self.assertFalse((d2 / "vault.key").exists())
        self.assertEqual(EncryptedFileBackend(d2, passphrase="correct horse").get("k"), "v1")
        with self.assertRaises(IntegrityError):
            EncryptedFileBackend(d2, passphrase="wrong").get("k")


class PlatformTests(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream = ReplaySender(fal_rodin_routes())
        self.plat = FakePlatform(self.upstream)
        self.addCleanup(self.plat.close)
        self.t = PlatformTransport(PlatformClient.from_env(self.plat.env()), local_sender=self.upstream)

    def test_detection(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.assertIsInstance(select_transport(d, self.plat.env()), PlatformTransport)
        self.assertIsInstance(select_transport(d, {}), StandaloneTransport)
        self.assertIsInstance(select_transport(d, {**self.plat.env(), "AGENT_MESH_TRANSPORT": "standalone"}), StandaloneTransport)
        broken = {**self.plat.env(), "PLUGIN_PLATFORM_TOKEN": "0" * 64}
        self.assertIsInstance(select_transport(d, broken), StandaloneTransport, "unusable platform falls back")

    def test_inject_rule_translation(self) -> None:
        self.assertEqual(auth_to_inject(AuthSpec("header", "Authorization", "Bearer {secret}")), {"type": "header", "name": "Authorization", "prefix": "Bearer "})
        self.assertEqual(auth_to_inject(AuthSpec("header", "x-api-key", "{secret}")), {"type": "header", "name": "x-api-key"})
        self.assertEqual(auth_to_inject(AuthSpec("body", "token")), {"type": "json", "field": "token"})
        with self.assertRaises(InvalidRequest):
            auth_to_inject(AuthSpec("header", "Authorization", "{secret}-suffix"))

    def test_error_mapping(self) -> None:
        self.assertIsInstance(map_platform_error("node_offline", ""), EgressUnavailable)
        self.assertIsInstance(map_platform_error("egress_closed", ""), EgressUnavailable)
        self.assertIsInstance(map_platform_error("host_not_allowed", ""), HostNotAllowed)
        self.assertIsInstance(map_platform_error("vault_locked", ""), SecretMissing)
        from mesh_kernel.errors import AuthFailed
        self.assertIsInstance(map_platform_error("relogin_required", ""), AuthFailed)

    def test_node_binding_offline_failover_and_events(self) -> None:
        state = Path(tempfile.mkdtemp())
        k = MeshKernel(state, transport=self.t, project_dir=Path(tempfile.mkdtemp()), poll_scale=0.01)
        k.set_spend_guard(enabled=False)
        for cid, node in (("fal-tokyo", "node-tokyo"), ("fal-env", "")):
            k.put_credential({"id": cid, "adapter": "fal", "egress": {"mode": "node", "node": node} if node else {"mode": "env"}})
            self.plat.pending_values[cid] = FAKE_KEY
            k.request_secret(cid)
        self.assertEqual(self.plat.vault["fal-tokyo"]["node"], "node-tokyo")
        self.assertEqual(k.transport.egress_nodes()[0]["name"], "Tokyo 2")
        k.put_route({"id": "g", "capability": "3d.generate", "members": [{"credential": "fal-tokyo", "model": RODIN}, {"credential": "fal-env", "model": RODIN}]})
        self.plat.nodes["node-tokyo"]["online"] = False
        k.transport._nodes_at = 0  # force a fresh node list
        done = k.job_status(k.submit_job("3d.generate", {"prompt": "crate"})["job_id"], wait_seconds=30, detail=True)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertEqual(done["route"]["credential"], "fal-env")
        self.assertEqual(done["attempts"][0]["error"]["code"], "egress_unavailable")
        states = {c["id"]: c["state"] for c in k.list_credentials()}
        self.assertEqual(states["fal-tokyo"], "egress_unavailable")
        # SSE: node back online
        self.t.handle_sse_lines([b"event: node\n", b'data: {"node":"node-tokyo","online":true}\n', b"\n"])
        self.assertTrue(self.t.egress_status(k.credentials.get("fal-tokyo")).available)

    def test_host_not_allowed_is_refused(self) -> None:
        cred = Credential(id="fal-1", adapter="fal")
        self.plat.pending_values["fal-1"] = FAKE_KEY
        self.t.secret_request(cred, AuthSpec("header", "Authorization", "Key {secret}"), ["queue.fal.run"])
        with self.assertRaises(HostNotAllowed):
            self.t.request(HttpRequest("GET", "https://evil.example/x", auth=AuthSpec()), cred)

    def test_cli_release_and_netns_prefix(self) -> None:
        cred = Credential(id="codex-2", adapter="codex_cli", kind="subscription", mode="release", cli={"env": "CODEX_TOKEN"}, egress={"mode": "node", "node": "node-tokyo"})
        self.plat.pending_values["codex-2"] = "codex-token-test"
        self.t.secret_request(cred, AuthSpec("header", "Authorization", "Bearer {secret}"), ["chatgpt.com"])
        self.t.sync_credential(cred)
        launch = self.t.prepare_cli(cred, ["codex", "exec", "hi"], {"PLUGIN_PLATFORM_TOKEN": "x", "PATH": "/usr/bin"})
        self.assertEqual(launch.argv, ["env", "MESH_FAKE_NETNS=1", "codex", "exec", "hi"])
        self.assertEqual(launch.env["CODEX_TOKEN"], "codex-token-test")
        self.assertNotIn("PLUGIN_PLATFORM_TOKEN", launch.env, "child CLIs never get the platform token")
        net_only = Credential(id="claude-home", adapter="claude_cli", kind="subscription", mode="official_client", egress={"mode": "node", "node": "node-tokyo"})
        self.t.sync_credential(net_only)
        self.assertEqual(self.plat.vault["claude-home"]["kind"], "network")

    def test_keyless_download_runs_in_namespace(self) -> None:
        body = b"glb-bytes-from-cdn"

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        cred = Credential(id="fal-n", adapter="fal", egress={"mode": "node", "node": "node-tokyo"})
        self.plat.pending_values["fal-n"] = FAKE_KEY
        self.t.secret_request(cred, AuthSpec("header", "Authorization", "Key {secret}"), ["queue.fal.run"])
        out = Path(tempfile.mkdtemp()) / "m.glb"
        r = self.t.request(HttpRequest("GET", f"http://127.0.0.1:{srv.server_port}/f.glb", stream_to=out), cred)
        self.assertEqual((r.status, out.read_bytes()), (200, body))
        self.assertEqual(self.upstream.calls, [], "not sent from the plugin's own process")


if __name__ == "__main__":
    unittest.main()

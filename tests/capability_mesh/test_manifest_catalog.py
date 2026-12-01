"""Declarative manifests and the checksummed catalog."""

from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import PLUGIN, png_1x1, standalone_kernel, tiny_glb

from mesh_kernel.catalog import Catalog, build_index, verify_dir
from mesh_kernel.errors import IntegrityError, InvalidRequest
from mesh_kernel.util import sha256_bytes

TRIPO = json.loads((PLUGIN / "catalog/manifests/tripo3d.json").read_text())

NEW_VENDOR = {
    "id": "acme3d",
    "version": "1.0.0",
    "base_url": "https://api.acme3d.example",
    "hosts": ["api.acme3d.example", "*.cdn.acme3d.example"],
    "auth": {"location": "query", "name": "api_key"},
    "capabilities": {
        "3d.generate": {
            "submit": {"method": "POST", "path": "/jobs", "body": {"text": "{{inputs.prompt}}", "fmt": "{{options.format | \"glb\"}}"}, "id": "$.job.id"},
            "poll": {"method": "GET", "path": "/jobs/{{handle.id}}", "state": "$.job.state", "states": {"succeeded": ["ready"]}},
            "result": {"files": [{"url": "$.job.files.mesh", "kind": "model", "format": "glb", "role": "primary"}]},
        },
        "chat": {"request": {"method": "POST", "path": "/chat", "body": {"q": "{{inputs.prompt}}"}}, "result": {"text": "$.answer"}},
    },
}


def tripo_routes(fail=False):
    return [
        {"method": "POST", "url": "https://api.tripo3d.ai/v2/openapi/task", "json": {"code": 0, "data": {"task_id": "t-1"}}},
        {"method": "GET", "url": "https://api.tripo3d.ai/v2/openapi/task/t-1", "responses": [
            {"json": {"code": 0, "data": {"status": "queued", "progress": 0}}},
            {"json": {"code": 0, "data": {"status": "running", "progress": 40}}},
            {"json": {"code": 0, "data": {"status": "failed" if fail else "success", "progress": 100, "output": {
                "pbr_model": "https://tripo-data.example/pbr.glb", "rendered_image": "https://tripo-data.example/r.webp"}}}},
        ]},
        {"method": "GET", "url": "https://tripo-data.example/pbr.glb", "body_bytes": tiny_glb()},
        {"method": "GET", "url": "https://tripo-data.example/r.webp", "body_bytes": png_1x1()},
    ]


class ManifestTests(unittest.TestCase):
    def test_validation(self) -> None:
        from mesh_kernel.adapters.manifest import validate_manifest

        self.assertEqual(validate_manifest(TRIPO), [])
        bad = copy.deepcopy(NEW_VENDOR)
        bad["base_url"] = "http://api.acme3d.example"
        bad["capabilities"]["teleport"] = {"request": {}}
        del bad["capabilities"]["3d.generate"]["poll"]
        errs = validate_manifest(bad)
        self.assertTrue(any("https" in e for e in errs) and any("teleport" in e for e in errs) and any("poll" in e for e in errs), errs)

    def test_bundled_manifest_full_async_flow(self) -> None:
        project = Path(tempfile.mkdtemp())
        k, sender = standalone_kernel(tripo_routes(), project=project)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "tripo-1", "adapter": "manifest:tripo3d", "kind": "api_key"})
        k.set_secret("tripo-1", "tsk_test_not_real")
        k.put_route({"id": "t3d", "capability": "3d.generate", "members": [{"credential": "tripo-1", "model": "v2.5-20250123"}]})
        job = k.submit_job("3d.generate", {"prompt": "a barrel", "texture": True, "face_limit": 5000}, params={"style": "cartoon"})
        done = k.job_status(job["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        body = json.loads(sender.calls[0].body)
        self.assertEqual(body, {"type": "text_to_model", "prompt": "a barrel", "model_version": "v2.5-20250123", "texture": True, "face_limit": 5000, "style": "cartoon"})
        self.assertEqual(sender.calls[0].headers["Authorization"], "Bearer tsk_test_not_real")
        self.assertEqual([f["kind"] for f in done["files"]], ["model", "preview"])
        self.assertTrue((project / done["files"][0]["path"]).is_file())

    def test_new_host_needs_approval_and_query_auth(self) -> None:
        k, sender = standalone_kernel([
            {"method": "POST", "url": "https://api.acme3d.example/chat*", "json": {"answer": "hi there"}},
        ])
        k.set_spend_guard(enabled=False)
        draft = k.propose_adapter(NEW_VENDOR, "from docs page")
        self.assertEqual(sorted(draft["new_hosts"]), ["*.cdn.acme3d.example", "api.acme3d.example"])
        self.assertNotIn("manifest:acme3d", k.catalog.manifests, "drafts never take effect on their own")
        with self.assertRaises(Exception):
            k.put_credential({"id": "acme", "adapter": "manifest:acme3d"})
        k.catalog.approve(draft["draft_id"])
        k.put_credential({"id": "acme", "adapter": "manifest:acme3d"})
        k.set_secret("acme", "acme_test_key")
        k.put_route({"id": "acme-chat", "capability": "chat", "members": [{"credential": "acme", "model": "default"}]})
        res = k.submit_job("chat", {"prompt": "hello"})
        self.assertEqual(res["status"], "succeeded", res)
        self.assertEqual(res["text"], "hi there")
        self.assertIn("api_key=acme_test_key", sender.calls[0].url)

    def test_unapproved_update_host_blocks_member(self) -> None:
        k, _ = standalone_kernel([])
        m = copy.deepcopy(NEW_VENDOR)
        from mesh_kernel.adapters.manifest import ManifestAdapter

        a = ManifestAdapter(m, approved=k.catalog.host_approved)
        sup = a.supports("chat", "x", {}, None, None)
        self.assertFalse(sup["ok"])
        self.assertIn("approval", sup)

    def test_template_escape_refused(self) -> None:
        from mesh_kernel.adapters.manifest import ManifestAdapter

        m = copy.deepcopy(NEW_VENDOR)
        m["capabilities"]["chat"]["request"]["url"] = "https://evil.example/{{inputs.prompt}}"
        k, _ = standalone_kernel([])
        k.catalog.approve_hosts(m["hosts"])
        a = ManifestAdapter(m, approved=lambda h: True)
        k._builtin[a.id] = a
        k.put_credential({"id": "acme", "adapter": a.id})
        k.set_secret("acme", "acme_test_key")
        k.set_spend_guard(enabled=False)
        k.put_route({"id": "c", "capability": "chat", "members": [{"credential": "acme", "model": "m"}]})
        res = k.submit_job("chat", {"prompt": "x"})
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["error"]["code"], "approval_required")


class CatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bundled = Path(tempfile.mkdtemp()) / "catalog"
        shutil.copytree(PLUGIN / "catalog", self.bundled)
        self.state = Path(tempfile.mkdtemp())

    def test_bundled_verifies(self) -> None:
        c = Catalog(self.state, self.bundled)
        self.assertEqual(c.problems, [])
        self.assertEqual(c.active["source"], "bundled")
        self.assertIn("manifest:tripo3d", c.manifests)
        self.assertTrue(c.host_approved("api.tripo3d.ai"))
        self.assertTrue(any(p["id"] == "magpie" for p in c.presets))

    def test_tampered_file_rejected(self) -> None:
        p = self.bundled / "manifests/tripo3d.json"
        p.write_text(p.read_text().replace("api.tripo3d.ai", "api.tripo3d.ai.evil.example"))
        c = Catalog(self.state, self.bundled)
        self.assertEqual(c.active["source"], "none")
        self.assertEqual(c.manifests, {})
        self.assertTrue(any("checksum" in x for x in c.problems))

    def test_tampered_index_rejected(self) -> None:
        idx = json.loads((self.bundled / "index.json").read_text())
        idx["version"] = "9999"
        (self.bundled / "index.json").write_text(json.dumps(idx))
        with self.assertRaises(IntegrityError):
            verify_dir(self.bundled, (self.bundled / "index.json.sha256").read_text().strip())

    def test_install_update_and_pending_hosts(self) -> None:
        upd = Path(tempfile.mkdtemp()) / "upd"
        shutil.copytree(self.bundled, upd)
        (upd / "manifests/acme3d.json").write_text(json.dumps(NEW_VENDOR))
        idx = build_index(upd, "2099.01.01.1")  # always newer than the bundled catalog
        pin = sha256_bytes((upd / "index.json").read_bytes())
        c = Catalog(self.state, self.bundled)
        with self.assertRaises(IntegrityError):
            c.install(str(upd), "0" * 64)
        res = c.install(str(upd), pin)
        self.assertEqual(res["version"], "2099.01.01.1")
        self.assertEqual(c.active["source"], "update")
        self.assertEqual(sorted(h["host"] for h in res["pending_hosts"]), ["*.cdn.acme3d.example", "api.acme3d.example"])
        self.assertFalse(c.manifests["manifest:acme3d"].supports("chat", "", {}, None, None)["ok"])
        c.approve_hosts(["api.acme3d.example", "*.cdn.acme3d.example"])
        self.assertTrue(c.manifests["manifest:acme3d"].supports("chat", "", {}, None, None)["ok"])
        # tampering with the installed copy falls back to bundled
        (self.state / "catalog/current/models.json").write_text("{}")
        c.reload()
        self.assertEqual(c.active["source"], "bundled")
        self.assertEqual(idx["catalog"], "capability-mesh-catalog")

    def test_local_manifest_changed_after_approval_is_ignored(self) -> None:
        c = Catalog(self.state, self.bundled)
        d = c.propose(NEW_VENDOR)
        c.approve(d["draft_id"])
        self.assertIn("manifest:acme3d", c.manifests)
        f = self.state / "catalog/local/acme3d.json"
        f.write_text(f.read_text().replace("api.acme3d.example", "api.other.example"))
        c.reload()
        self.assertNotIn("manifest:acme3d", c.manifests)
        with self.assertRaises(InvalidRequest):
            c.propose({"id": "broken"})


if __name__ == "__main__":
    unittest.main()

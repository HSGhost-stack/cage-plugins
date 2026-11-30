"""End to end: one sentence → fal 3D job → textured model file on disk.
Recorded fixtures only: no network, no real key."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from helpers import FAKE_KEY, RODIN, add_fal, fal_rodin_routes, standalone_kernel

from mesh_kernel.api import call_model_tool, call_panel
from mesh_kernel.convert import read_glb
from mesh_kernel.kernel import MeshKernel
from mesh_kernel.transport import PlatformClient, PlatformTransport, ReplaySender


class FalTextTo3DEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.project = Path(tempfile.mkdtemp(prefix="unity-project-"))
        self.k, self.sender = standalone_kernel(fal_rodin_routes(), project=self.project)
        add_fal(self.k)
        self.k.set_spend_guard(enabled=False)

    def test_sentence_to_glb_on_disk(self) -> None:
        job = call_model_tool(self.k, "submit_job", {
            "capability": "3d.generate",
            "inputs": {"prompt": "a weathered wooden supply crate with iron corners", "format": "glb", "pbr": True},
            "params": {"quality": "medium", "TAPose": False},
            "output_dir": "Assets/Props/Crate",
        })
        self.assertIn(job["status"], ("queued", "submitted", "running", "succeeded"))
        done = call_model_tool(self.k, "job_status", {"job_id": job["job_id"], "wait_seconds": 30})
        self.assertEqual(done["status"], "succeeded", done)

        model = self.project / "Assets/Props/Crate/model.glb"
        self.assertTrue(model.is_file())
        doc, blob = read_glb(model.read_bytes())
        self.assertEqual(doc["asset"]["version"], "2.0")
        self.assertTrue(doc["images"] and doc["textures"], "model keeps its texture")
        self.assertTrue((self.project / "Assets/Props/Crate/crate_basecolor.png").is_file())

        self.assertEqual(done["files"][0]["path"], "Assets/Props/Crate/model.glb")
        self.assertEqual(done["files"][0]["role"], "primary")
        self.assertIn("model.glb", done["summary"])
        self.assertEqual(done["route"]["model"], RODIN)
        self.assertEqual(done["cost_usd"], 0.4)  # catalog price hint

        submit = next(c for c in self.sender.calls if c.method == "POST")
        body = json.loads(submit.body)
        self.assertEqual(body["prompt"], "a weathered wooden supply crate with iron corners")
        self.assertEqual(body["geometry_file_format"], "glb")
        self.assertEqual(body["material"], "PBR")
        self.assertEqual(body["TAPose"], False)  # vendor param passed through
        self.assertEqual(submit.headers["Authorization"], f"Key {FAKE_KEY}")
        cdn = [c for c in self.sender.calls if "fal.media" in c.url]
        self.assertTrue(cdn and all("Authorization" not in c.headers for c in cdn), "key never goes to the CDN")

        # the key never lands in kernel state
        for p in self.k.state_dir.rglob("*.json"):
            self.assertNotIn(FAKE_KEY, p.read_text(encoding="utf-8"), p)

        usage = call_panel(self.k, "spend.get", {})
        self.assertEqual(usage["stats"]["by_capability"]["3d.generate"]["calls"], 1)

    def test_requested_format_is_converted(self) -> None:
        job = self.k.submit_job("3d.generate", {"prompt": "a crate"}, params={"format": "gltf"}, output_dir="Assets/Gltf")
        done = self.k.job_status(job["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        submit = next(c for c in self.sender.calls if c.method == "POST")
        self.assertEqual(json.loads(submit.body)["geometry_file_format"], "glb", "vendor has no gltf, so glb is requested")
        prim = done["files"][0]
        self.assertEqual((prim["path"], prim["format"]), ("Assets/Gltf/model.gltf", "gltf"))
        gltf = json.loads((self.project / prim["path"]).read_text())
        self.assertEqual(gltf["buffers"][0]["uri"], "model.bin")
        self.assertTrue(any("converted glb → gltf" in n for n in done["notes"]))

    def test_model_outside_groups_is_refused(self) -> None:
        with self.assertRaises(Exception) as cm:
            self.k.submit_job("3d.generate", {"prompt": "x"}, preference="fal-ai/some-other-model")
        self.assertIn("not one of your routing groups", str(cm.exception))
        with self.assertRaises(Exception):
            self.k.model_detail("fal-ai/some-other-model")
        detail = call_model_tool(self.k, "model_detail", {"model": RODIN})
        self.assertIn("geometry_file_format", json.dumps(detail["schema"]))


class FalTextTo3DThroughPlatform(unittest.TestCase):
    """Same flow with the platform transport: the key lives only in the fake vault."""

    def test_inject_mode(self) -> None:
        from fake_platform import FakePlatform

        upstream = ReplaySender(fal_rodin_routes("req-plat"))
        plat = FakePlatform(upstream)
        self.addCleanup(plat.close)
        state = Path(tempfile.mkdtemp())
        project = Path(tempfile.mkdtemp())
        transport = PlatformTransport(PlatformClient.from_env(plat.env()), local_sender=upstream)
        k = MeshKernel(state, transport=transport, project_dir=project, poll_scale=0.01)
        k.set_spend_guard(enabled=False)
        k.put_credential({"id": "fal-1", "adapter": "fal", "kind": "api_key", "label": "fal key 1"})
        # standalone-style entry is refused: values never pass through the plugin
        self.assertFalse(k.set_secret("fal-1", FAKE_KEY)["ok"])
        plat.pending_values["fal-1"] = FAKE_KEY  # what the user types into the host window
        spec = call_panel(k, "credentials.secret_spec", {"id": "fal-1"})
        self.assertEqual(spec["inject"], {"type": "header", "name": "Authorization", "prefix": "Key "})
        res = k.request_secret("fal-1", "Paste the fal key")
        self.assertEqual(res["handle"], "capability-mesh/fal-1")
        k.put_route({"id": "props-3d", "capability": "3d.generate", "members": [{"credential": "fal-1", "model": RODIN}]})

        job = k.submit_job("3d.generate", {"prompt": "a crate"}, output_dir="Assets")
        done = k.job_status(job["job_id"], wait_seconds=30)
        self.assertEqual(done["status"], "succeeded", done)
        self.assertTrue((project / "Assets/model.glb").is_file())
        http = [e for e in plat.log if e["op"] == "http"]
        self.assertTrue(http and all(e["credential"] == "fal-1" and not e["plugin_sent_auth"] for e in http))
        submit = next(c for c in upstream.calls if c.method == "POST")
        self.assertEqual(submit.headers["Authorization"], f"Key {FAKE_KEY}", "the platform injected it")
        for p in state.rglob("*.json"):
            self.assertNotIn(FAKE_KEY, p.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()

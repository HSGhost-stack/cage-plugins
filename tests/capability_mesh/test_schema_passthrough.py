"""Live schema fetch + cache, and unknown-param pass-through."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from helpers import RODIN, RODIN_SCHEMA_URL, rodin_openapi

from mesh_kernel.adapters.base import CallContext
from mesh_kernel.adapters.mapping import build_vendor_input
from mesh_kernel.contracts import get_contract
from mesh_kernel.credentials import Credential
from mesh_kernel.errors import InvalidRequest, NotFound
from mesh_kernel.schema import SchemaCache, parse_replicate_model
from mesh_kernel.transport import ReplaySender, StandaloneTransport
from mesh_kernel.transport.secretstore import MemoryBackend

REPLICATE_MODEL = {
    "url": "https://replicate.com/acme/mesher",
    "description": "test model",
    "latest_version": {
        "id": "v123",
        "openapi_schema": {
            "components": {
                "schemas": {
                    "Input": {"type": "object", "required": ["image"], "properties": {
                        "image": {"type": "string", "format": "uri"},
                        "output_format": {"allOf": [{"$ref": "#/components/schemas/output_format"}], "default": "glb"},
                        "seed": {"type": "integer"},
                    }},
                    "output_format": {"enum": ["glb", "obj"], "type": "string"},
                    "Output": {"type": "string", "format": "uri"},
                }
            }
        },
    },
}


def cache_with(routes):
    d = Path(tempfile.mkdtemp())
    sender = ReplaySender(routes)
    return SchemaCache(d, StandaloneTransport(d, MemoryBackend(), sender)), sender


class SchemaCacheTests(unittest.TestCase):
    def test_fal_fetch_parse_and_cache_hit(self) -> None:
        cache, sender = cache_with([{"method": "GET", "url": RODIN_SCHEMA_URL, "json": rodin_openapi()}])
        s = cache.fal(RODIN)
        self.assertEqual(s.capabilities, ["3d.generate"])
        self.assertEqual(s.category, "image-to-3d")
        self.assertIn("geometry_file_format", s.properties)
        self.assertEqual(s.enum_of("geometry_file_format"), ["glb", "usdz", "fbx", "obj", "stl"])
        self.assertIn("model_mesh", s.output["properties"])
        self.assertIn("url", json.dumps(s.output["properties"]["model_mesh"]), "$ref to File resolved")
        cache.fal(RODIN)
        self.assertEqual(len(sender.calls), 1, "second read is served from cache")

    def test_stale_served_when_vendor_down(self) -> None:
        cache, sender = cache_with([{"method": "GET", "url": RODIN_SCHEMA_URL, "responses": [{"json": rodin_openapi()}, {"raise": "network"}]}])
        cache.ttl = 0.0
        self.assertFalse(cache.fal(RODIN).stale)
        s = cache.fal(RODIN)
        self.assertTrue(s.stale)
        self.assertEqual(len(sender.calls), 2)

    def test_etag_revalidation(self) -> None:
        cache, sender = cache_with([{"method": "GET", "url": RODIN_SCHEMA_URL, "responses": [
            {"json": rodin_openapi(), "headers": {"ETag": '"v1"'}}, {"status": 304}]}])
        cache.ttl = 0.0
        cache.fal(RODIN)
        s = cache.fal(RODIN)
        self.assertFalse(s.stale)
        self.assertEqual(sender.calls[1].headers.get("If-None-Match"), '"v1"')

    def test_cold_miss_without_network_raises(self) -> None:
        cache, _ = cache_with([{"method": "GET", "url": RODIN_SCHEMA_URL, "raise": "network"}])
        with self.assertRaises(Exception):
            cache.fal(RODIN)

    def test_fal_null_document(self) -> None:
        cache, _ = cache_with([{"method": "GET", "url": RODIN_SCHEMA_URL, "text": "null", "headers": {"Content-Type": "application/json"}}])
        with self.assertRaises(Exception):
            cache.fal(RODIN)

    def test_replicate_shape(self) -> None:
        s = parse_replicate_model("acme/mesher", REPLICATE_MODEL)
        self.assertEqual(s.required, ["image"])
        self.assertEqual(s.meta["version"], "v123")
        self.assertEqual(s.properties["output_format"]["enum"], ["glb", "obj"])  # allOf $ref resolved
        cache, sender = cache_with([{"method": "GET", "url": "https://api.replicate.com/v1/models/acme/mesher", "json": REPLICATE_MODEL}])
        cred = Credential(id="r1", adapter="replicate", secret_ref="mesh/r1", hosts=["api.replicate.com"])
        cache.transport.secrets.put("mesh/r1", "r8_test_not_real")
        s2 = cache.replicate("acme/mesher:v123", cred)
        self.assertEqual(s2.meta["version"], "v123")
        self.assertEqual(sender.calls[0].headers["Authorization"], "Bearer r8_test_not_real", "model API needs the key")
        with self.assertRaises(NotFound):
            parse_replicate_model("x/y", None)


def ctx_for(cap, inputs, options=None, params=None, hints=None, project=None):
    c = get_contract(cap)
    ins, opts, extra, notes = c.normalize(inputs, options, params)
    return CallContext(cap, c, ins, opts, extra, RODIN, Credential(id="x", adapter="fal"), None, None, project, threading.Event(), notes, hints or {}), notes


class PassthroughTests(unittest.TestCase):
    def setUp(self) -> None:
        from mesh_kernel.schema import parse_fal_openapi

        self.schema = parse_fal_openapi(RODIN, rodin_openapi())

    def test_contract_keeps_unknown_keys(self) -> None:
        c = get_contract("3d.generate")
        ins, opts, extra, notes = c.normalize({"prompt": "crate", "TAPose": True}, {"format": "fbx", "addons": "HighPack"}, {"bbox_condition": [1, 2, 3]})
        self.assertEqual(ins, {"prompt": "crate"})
        self.assertEqual(extra, {"TAPose": True, "addons": "HighPack", "bbox_condition": [1, 2, 3]})
        self.assertEqual(opts["format"], "fbx")
        self.assertEqual(len(notes), 2)
        with self.assertRaises(InvalidRequest):
            c.normalize({}, {}, {})  # needs prompt or images
        with self.assertRaises(InvalidRequest):
            c.normalize({"prompt": "x"}, {"format": "blend"}, {})
        with self.assertRaises(InvalidRequest):
            c.normalize({"prompt": "x"}, {"face_limit": "many"}, {})

    def test_mapping_against_live_schema(self) -> None:
        project = Path(tempfile.mkdtemp())
        (project / "ref.png").write_bytes(b"\x89PNG fake")
        ctx, _ = ctx_for("3d.generate", {"prompt": "crate", "images": ["ref.png", "https://example.com/b.png"]},
                         {"format": "fbx", "pbr": False, "quality": "high", "seed": 7}, {"use_hyper": True, "brand_new_param": 1}, project=project)
        body, info = build_vendor_input(ctx, self.schema)
        self.assertEqual(body["prompt"], "crate")
        self.assertEqual(body["geometry_file_format"], "fbx")
        self.assertEqual(body["material"], "Shaded")
        self.assertEqual(body["quality"], "high")
        self.assertEqual(body["seed"], 7)
        self.assertEqual(len(body["input_image_urls"]), 2)
        self.assertTrue(body["input_image_urls"][0].startswith("data:image/png;base64,"))
        self.assertEqual(body["use_hyper"], True)
        self.assertEqual(body["brand_new_param"], 1, "unknown params pass through")
        self.assertTrue(any("brand_new_param" in n for n in ctx.notes))
        self.assertEqual(info["format_sent"], "fbx")

    def test_unsupported_format_requests_convertible_one(self) -> None:
        ctx, _ = ctx_for("3d.generate", {"prompt": "crate"}, {"format": "gltf"})
        body, info = build_vendor_input(ctx, self.schema)
        self.assertEqual(body["geometry_file_format"], "glb")
        self.assertEqual((info["format_requested"], info["format_sent"]), ("gltf", "glb"))

    def test_field_map_and_no_schema(self) -> None:
        ctx, _ = ctx_for("3d.generate", {"prompt": "crate"}, {"format": "obj"}, hints={"field_map": {"prompt": "text_prompt", "options.format": "mesh_type"}})
        body, _ = build_vendor_input(ctx, None)
        self.assertEqual(body["text_prompt"], "crate")
        self.assertEqual(body["mesh_type"], "obj")
        self.assertTrue(any("schema unavailable" in n for n in ctx.notes))

    def test_files_outside_project_refused(self) -> None:
        project = Path(tempfile.mkdtemp())
        ctx, _ = ctx_for("3d.generate", {"images": ["../../etc/passwd"]}, project=project)
        with self.assertRaises(InvalidRequest):
            build_vendor_input(ctx, self.schema)


if __name__ == "__main__":
    unittest.main()

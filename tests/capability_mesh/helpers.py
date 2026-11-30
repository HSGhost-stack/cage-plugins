"""Shared test helpers: kernels wired to recorded fixtures, a tiny textured GLB,
and fal queue fixtures. No test touches the network or uses a real key."""

from __future__ import annotations

import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins" / "capability-mesh"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(PLUGIN))

from mesh_kernel.kernel import MeshKernel  # noqa: E402
from mesh_kernel.transport import ReplaySender, StandaloneTransport  # noqa: E402
from mesh_kernel.transport.secretstore import MemoryBackend  # noqa: E402

FAKE_KEY = "test-key-not-a-real-secret-0001"
RODIN = "fal-ai/hyper3d/rodin"
RODIN_SCHEMA_URL = f"https://fal.ai/api/openapi/queue/openapi.json?endpoint_id={RODIN}"


def png_1x1(rgb=(200, 120, 40)) -> bytes:
    raw = b"\x00" + bytes(rgb)
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def tiny_glb() -> bytes:
    """One textured triangle: positions, UVs, indices and an embedded PNG."""
    pos = struct.pack("<9f", 0, 0, 0, 1, 0, 0, 0, 1, 0)
    uv = struct.pack("<6f", 0, 0, 1, 0, 0, 1)
    idx = struct.pack("<3H", 0, 1, 2) + b"\x00\x00"
    img = png_1x1()
    blob = pos + uv + idx + img
    doc = {
        "asset": {"version": "2.0", "generator": "mesh-tests"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0, "TEXCOORD_0": 1}, "indices": 2, "material": 0}]}],
        "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
        "textures": [{"source": 0}],
        "images": [{"bufferView": 3, "mimeType": "image/png"}],
        "buffers": [{"byteLength": len(blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": 36},
            {"buffer": 0, "byteOffset": 36, "byteLength": 24},
            {"buffer": 0, "byteOffset": 60, "byteLength": 6},
            {"buffer": 0, "byteOffset": 68, "byteLength": len(img)},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3", "min": [0, 0, 0], "max": [1, 1, 0]},
            {"bufferView": 1, "componentType": 5126, "count": 3, "type": "VEC2"},
            {"bufferView": 2, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
    }
    from mesh_kernel.convert import write_glb

    return write_glb(doc, blob)


def rodin_openapi() -> dict:
    return json.loads((FIXTURES / "fal" / "openapi_fal-ai_hyper3d_rodin.json").read_text(encoding="utf-8"))


def fal_rodin_routes(request_id: str = "req-0001", fail_first: bool = False) -> list[dict]:
    """The fal queue conversation for one Rodin job, as recorded fixtures."""
    base = f"https://queue.fal.run/{RODIN}/requests/{request_id}"
    return [
        {"method": "GET", "url": RODIN_SCHEMA_URL, "json": rodin_openapi(), "headers": {"ETag": '"rodin-v1"'}},
        {"method": "POST", "url": f"https://queue.fal.run/{RODIN}", "json": {
            "request_id": request_id, "status": "IN_QUEUE", "queue_position": 0,
            "status_url": f"{base}/status", "response_url": base, "cancel_url": f"{base}/cancel"}},
        {"method": "GET", "url": f"{base}/status*", "responses": [
            {"json": {"status": "IN_QUEUE", "request_id": request_id, "queue_position": 2}},
            {"json": {"status": "IN_PROGRESS", "request_id": request_id}},
            {"json": {"status": "COMPLETED", "request_id": request_id}},
        ]},
        {"method": "GET", "url": base, "json": {
            "model_mesh": {"url": "https://v3.fal.media/files/test/crate_pbr.glb", "content_type": "model/gltf-binary", "file_name": "crate_pbr.glb", "file_size": 1234},
            "seed": 4242,
            "textures": [{"url": "https://v3.fal.media/files/test/crate_basecolor.png", "content_type": "image/png", "file_name": "crate_basecolor.png", "width": 1, "height": 1}],
        }},
        {"method": "GET", "url": "https://v3.fal.media/files/test/crate_pbr.glb", "body_bytes": tiny_glb(), "headers": {"Content-Type": "model/gltf-binary"}},
        {"method": "GET", "url": "https://v3.fal.media/files/test/crate_basecolor.png", "body_bytes": png_1x1(), "headers": {"Content-Type": "image/png"}},
    ]


def standalone_kernel(routes: list[dict], project: Path | None = None, state: Path | None = None, **kw):
    state = state or Path(tempfile.mkdtemp(prefix="mesh-state-"))
    sender = ReplaySender(routes)
    secrets = kw.pop("secrets", None) or MemoryBackend()
    transport = StandaloneTransport(state, secrets, sender)
    k = MeshKernel(state, transport=transport, project_dir=project, poll_scale=0.01, **kw)
    seed_models_dev(k)
    return k, sender


def seed_models_dev(k, doc=None) -> None:
    """An offline models.dev copy (empty unless given), so price lookups never reach out."""
    k.schemas.seed("models.dev", "api", "https://models.dev/api.json", doc or {})


def add_fal(k: MeshKernel, cred_id: str = "fal-1", secret: str = FAKE_KEY, models=(RODIN,), group: str = "props-3d", **cred_extra):
    k.put_credential({"id": cred_id, "adapter": "fal", "kind": "api_key", "label": "fal test", **cred_extra})
    if secret:
        k.set_secret(cred_id, secret)
    k.put_route({"id": group, "capability": "3d.generate", "mode": "order", "members": [{"credential": cred_id, "model": m} for m in models]}, make_default=True)

"""
Format conversion hook.

When the caller asks for a format the vendor cannot produce, the adapter asks
for one it can and the kernel converts afterwards. Converters are pluggable:

  * ``GlbGltfConverter`` – built in, pure Python: glb ⇄ gltf (+ .bin, images kept)
  * ``CommandConverter``  – any external tool the user configures in
    ``<state>/converters.json`` (Blender, assimp, FBX2glTF ...), e.g.
      {"converters": [{"name": "assimp", "from": ["glb", "gltf", "obj"],
                       "to": ["fbx", "obj", "stl"],
                       "argv": ["assimp", "export", "{src}", "{dst}"]}]}
    No heavy dependency ships with the kernel.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import struct
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from .errors import NotSupported
from .util import child_env, read_json, write_bytes_atomic

GLB_MAGIC = 0x46546C67
CHUNK_JSON = 0x4E4F534A
CHUNK_BIN = 0x004E4942


def free_stem(out_dir: Path, stem: str, exts: tuple[str, ...]) -> str:
    """Reserve stem.<ext> for every ext by creating them with O_EXCL (stem, stem-1, ...):
    no other writer can take the same names between choosing and writing. The caller
    then writes into the reserved (empty) files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    while n < 10000:
        cand = stem if n == 0 else f"{stem}-{n}"
        made: list[Path] = []
        try:
            for e in exts:
                p = out_dir / f"{cand}.{e}"
                os.close(os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o644))
                made.append(p)
            return cand
        except FileExistsError:
            for p in made:
                p.unlink(missing_ok=True)
            n += 1
    raise NotSupported("no free output name")


class Converter(ABC):
    name = "abstract"

    @abstractmethod
    def pairs(self) -> list[tuple[str, str]]: ...

    @abstractmethod
    def convert(self, src: Path, dst_format: str, out_dir: Path, stem: str) -> list[Path]:
        """Write the converted file(s) into out_dir; first path is the primary file."""


class GlbGltfConverter(Converter):
    name = "builtin-gltf"

    def pairs(self) -> list[tuple[str, str]]:
        return [("glb", "gltf"), ("gltf", "glb")]

    def convert(self, src: Path, dst_format: str, out_dir: Path, stem: str) -> list[Path]:
        src_fmt = src.suffix.lower().lstrip(".")
        if (src_fmt, dst_format) == ("glb", "gltf"):
            return glb_to_gltf(src, out_dir, stem)
        if (src_fmt, dst_format) == ("gltf", "glb"):
            return [gltf_to_glb(src, out_dir / f"{free_stem(out_dir, stem, ('glb',))}.glb")]
        raise NotSupported(f"{self.name} cannot convert {src_fmt} to {dst_format}")


def read_glb(data: bytes) -> tuple[dict[str, Any], bytes]:
    if len(data) < 20:
        raise ValueError("not a GLB file (too short)")
    magic, version, length = struct.unpack_from("<III", data, 0)
    if magic != GLB_MAGIC or version != 2:
        raise ValueError("not a glTF 2.0 binary")
    off, doc, bin_chunk = 12, None, b""
    while off + 8 <= min(length, len(data)):
        clen, ctype = struct.unpack_from("<II", data, off)
        chunk = data[off + 8 : off + 8 + clen]
        if ctype == CHUNK_JSON:
            doc = json.loads(chunk.decode("utf-8").rstrip(" \x00"))
        elif ctype == CHUNK_BIN and not bin_chunk:
            bin_chunk = bytes(chunk)
        off += 8 + clen
    if doc is None:
        raise ValueError("GLB has no JSON chunk")
    return doc, bin_chunk


def write_glb(doc: dict[str, Any], bin_chunk: bytes) -> bytes:
    js = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    js += b" " * ((4 - len(js) % 4) % 4)
    bn = bin_chunk + b"\x00" * ((4 - len(bin_chunk) % 4) % 4)
    total = 12 + 8 + len(js) + (8 + len(bn) if bn else 0)
    out = struct.pack("<III", GLB_MAGIC, 2, total) + struct.pack("<II", len(js), CHUNK_JSON) + js
    if bn:
        out += struct.pack("<II", len(bn), CHUNK_BIN) + bn
    return out


def glb_to_gltf(src: Path, out_dir: Path, stem: str) -> list[Path]:
    doc, bin_chunk = read_glb(src.read_bytes())
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = free_stem(out_dir, stem, ("gltf", "bin"))
    paths: list[Path] = []
    gltf = out_dir / f"{stem}.gltf"
    binp = out_dir / f"{stem}.bin"
    if bin_chunk:
        write_bytes_atomic(binp, bin_chunk)  # renamed into place: a planted link is replaced, not written through
        bufs = doc.get("buffers") or [{}]
        bufs[0] = {"byteLength": len(bin_chunk), "uri": binp.name}
        doc["buffers"] = bufs
        paths.append(binp)
    write_bytes_atomic(gltf, json.dumps(doc, indent=2).encode("utf-8"))
    if not bin_chunk:
        binp.unlink(missing_ok=True)  # reserved but not needed
    return [gltf] + paths


def _load_uri(uri: str, base: Path) -> bytes:
    if uri.startswith("data:"):
        return base64.b64decode(uri.split(",", 1)[1])
    p = (base / uri).resolve()
    if not p.is_relative_to(base.resolve()):
        raise ValueError(f"glTF uri escapes its folder: {uri}")
    return p.read_bytes()


def gltf_to_glb(src: Path, dst: Path) -> Path:
    doc = json.loads(src.read_text(encoding="utf-8"))
    base = src.parent
    blob = bytearray()
    offsets: list[int] = []
    for buf in doc.get("buffers") or []:
        while len(blob) % 4:
            blob += b"\x00"
        offsets.append(len(blob))
        blob += _load_uri(buf["uri"], base) if buf.get("uri") else b""
    for bv in doc.get("bufferViews") or []:
        bi = int(bv.get("buffer", 0))
        bv["byteOffset"] = int(bv.get("byteOffset", 0)) + (offsets[bi] if bi < len(offsets) else 0)
        bv["buffer"] = 0
    views = doc.setdefault("bufferViews", [])
    for img in doc.get("images") or []:
        uri = img.pop("uri", None)
        if not uri:
            continue
        data = _load_uri(uri, base)
        while len(blob) % 4:
            blob += b"\x00"
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        blob += data
        img["bufferView"] = len(views) - 1
        if "mimeType" not in img:
            img["mimeType"] = "image/png" if uri.lower().endswith(".png") or "image/png" in uri else "image/jpeg"
    doc["buffers"] = [{"byteLength": len(blob)}] if blob else []
    dst.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(dst, write_glb(doc, bytes(blob)))
    return dst


class CommandConverter(Converter):
    def __init__(self, spec: dict[str, Any]) -> None:
        self.name = str(spec.get("name") or "command")
        self._from = [str(x).lower() for x in spec.get("from") or []]
        self._to = [str(x).lower() for x in spec.get("to") or []]
        self.argv = [str(x) for x in spec.get("argv") or []]
        self.timeout = float(spec.get("timeout") or 600)
        if not self.argv or "{src}" not in " ".join(self.argv) or "{dst}" not in " ".join(self.argv):
            raise ValueError(f"converter {self.name}: argv needs {{src}} and {{dst}}")

    def pairs(self) -> list[tuple[str, str]]:
        return [(a, b) for a in self._from for b in self._to if a != b]

    def convert(self, src: Path, dst_format: str, out_dir: Path, stem: str) -> list[Path]:
        out_dir.mkdir(parents=True, exist_ok=True)
        dst = out_dir / f"{free_stem(out_dir, stem, (dst_format,))}.{dst_format}"
        argv = [a.replace("{src}", str(src)).replace("{dst}", str(dst)).replace("{format}", dst_format) for a in self.argv]
        if not shutil.which(argv[0]) and not Path(argv[0]).is_file():
            raise NotSupported(f"converter {self.name}: {argv[0]} is not installed")
        r = subprocess.run(argv, capture_output=True, timeout=self.timeout, stdin=subprocess.DEVNULL, env=child_env())
        if r.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
            dst.unlink(missing_ok=True)
            raise NotSupported(f"converter {self.name} failed: {r.stderr.decode('utf-8', 'replace')[-300:]}")
        return [dst]


class ConverterRegistry:
    def __init__(self, state_dir: Path | None = None) -> None:
        self._items: list[Converter] = [GlbGltfConverter()]
        if state_dir is not None:
            for spec in (read_json(Path(state_dir) / "converters.json", {}) or {}).get("converters") or []:
                try:
                    self._items.append(CommandConverter(spec))
                except ValueError:
                    continue

    def register(self, conv: Converter) -> None:
        self._items.insert(0, conv)

    def find(self, src: str, dst: str) -> Converter | None:
        for c in self._items:
            if (src.lower(), dst.lower()) in c.pairs():
                return c
        return None

    def targets(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for c in self._items:
            for a, b in c.pairs():
                out.setdefault(a, [])
                if b not in out[a]:
                    out[a].append(b)
        return out

    def convert(self, src: Path, dst_format: str, out_dir: Path, stem: str) -> list[Path]:
        fmt = src.suffix.lower().lstrip(".")
        c = self.find(fmt, dst_format)
        if c is None:
            raise NotSupported(f"no converter from {fmt} to {dst_format}; configure one in converters.json")
        return c.convert(src, dst_format, out_dir, stem)

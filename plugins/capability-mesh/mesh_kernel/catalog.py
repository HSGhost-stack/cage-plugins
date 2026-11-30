"""
The catalog: data that tells the kernel about vendors, versioned and shipped
apart from kernel code.

Layout of a catalog directory:

  index.json     {"catalog": "agent-mesh-catalog", "version": "2026.11.30.1",
                  "schema": 1, "files": {"models.json": "<sha256>",
                                         "manifests/acme3d.json": "<sha256>"}}
  models.json    curated route hints: [{"adapter", "model", "capability",
                  "field_map", "defaults", "price_usd", "notes"}]
  manifests/*.json  declarative adapters (adapters/manifest.py)

Integrity: every file named in ``index.json`` must match its SHA-256; files not
named are ignored. ``index.json`` itself is pinned: the bundled copy by
``index.json.sha256`` next to it, an installed update by the hash given when it
was installed (``pin.json``). A source that fails verification is skipped
entirely and the next one is used.

Sources, most preferred first:
  1. ``<state>/catalog/current``  an installed update (only if newer than bundled)
  2. ``<plugin>/catalog``         the copy shipped with the plugin
  plus ``<state>/catalog/local``  manifests the user approved from drafts

Hosts: bundled manifests' hosts are approved by shipping. Hosts that first appear
in an update or a draft wait for the user's approval.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from .adapters.manifest import ManifestAdapter, validate_manifest
from .errors import ApprovalRequired, IntegrityError, InvalidRequest, MeshError, NotFound
from .transport.base import HttpRequest, Transport
from .util import JsonStore, iso, new_id, read_json, sha256_bytes, write_bytes_atomic, write_json


def version_key(v: str) -> tuple[int, ...]:
    parts = []
    for p in str(v or "0").replace("-", ".").split("."):
        parts.append(int(p) if p.isdigit() else 0)
    return tuple(parts)


def verify_dir(root: Path, pinned_index_sha: str | None) -> dict[str, Any]:
    """Verify a catalog directory; return its parsed index. Raises IntegrityError."""
    idx_path = root / "index.json"
    if not idx_path.is_file():
        raise IntegrityError(f"{root}: no index.json")
    raw = idx_path.read_bytes()
    if pinned_index_sha is not None and sha256_bytes(raw) != pinned_index_sha.strip().lower():
        raise IntegrityError(f"{root}: index.json does not match its pinned checksum")
    index = json.loads(raw.decode("utf-8"))
    files = index.get("files") or {}
    if not isinstance(files, dict):
        raise IntegrityError(f"{root}: index.files must be an object")
    for rel, digest in files.items():
        p = (root / rel).resolve()
        if not p.is_relative_to(root.resolve()) or not p.is_file():
            raise IntegrityError(f"{root}: listed file {rel!r} is missing")
        if sha256_bytes(p.read_bytes()) != str(digest).lower():
            raise IntegrityError(f"{root}: {rel} does not match its checksum")
    return index


def build_index(root: Path, version: str, name: str = "capability-mesh-catalog") -> dict[str, Any]:
    """Write index.json (+ index.json.sha256) for every json file under root. Tooling helper."""
    files = {}
    for p in sorted(root.rglob("*.json")):
        rel = p.relative_to(root).as_posix()
        if rel in ("index.json",):
            continue
        files[rel] = sha256_bytes(p.read_bytes())
    index = {"catalog": name, "version": version, "schema": 1, "files": files}
    raw = (json.dumps(index, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_bytes_atomic(root / "index.json", raw)
    write_bytes_atomic(root / "index.json.sha256", (sha256_bytes(raw) + "\n").encode("ascii"))
    return index


class Catalog:
    def __init__(self, state_dir: Path, bundled_dir: Path, transport: Transport | None = None) -> None:
        self.root = Path(state_dir) / "catalog"
        self.bundled = Path(bundled_dir)
        self.transport = transport
        self._hosts = JsonStore(self.root / "approved_hosts.json", {"hosts": {}})
        self._pin = JsonStore(self.root / "pin.json", {})
        self._lock = threading.RLock()
        self.active: dict[str, Any] = {}
        self.models: list[dict[str, Any]] = []
        self.presets: list[dict[str, Any]] = []
        self.clis: dict[str, Any] = {}
        self.oauth: list[dict[str, Any]] = []
        self.manifests: dict[str, ManifestAdapter] = {}
        self.problems: list[str] = []
        self.reload()

    # ---- loading ----
    def _load_source(self, root: Path, pinned: str | None, origin: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        index = verify_dir(root, pinned)
        models: list[dict[str, Any]] = []
        manifests: list[dict[str, Any]] = []
        index["_presets"] = []
        for rel in (index.get("files") or {}):
            data = json.loads((root / rel).read_text(encoding="utf-8"))
            if rel == "models.json":
                models = list(data.get("models") or [])
            elif rel == "presets.json":
                index["_presets"] = list(data.get("presets") or [])
            elif rel == "clis.json":
                index["_clis"] = dict(data.get("clis") or {})
            elif rel == "oauth.json":
                index["_oauth"] = list(data.get("recipes") or [])
            elif rel.startswith("manifests/"):
                data["_origin"] = origin
                manifests.append(data)
        return index, models, manifests

    def reload(self) -> None:
        with self._lock:
            self.problems = []
            chosen: tuple[dict[str, Any], list, list, str] | None = None
            bundled: tuple[dict[str, Any], list, list, str] | None = None
            try:
                pin_file = self.bundled / "index.json.sha256"
                pinned = pin_file.read_text().strip() if pin_file.is_file() else None
                if pinned is None:
                    self.problems.append("bundled catalog has no index.json.sha256")
                idx, models, mans = self._load_source(self.bundled, pinned or "", "bundled")
                bundled = (idx, models, mans, "bundled")
                self._approve_hosts_from(mans, "bundled")
                self._approve_hosts_from([{"hosts": self._extra_hosts(idx)}], "bundled")
            except (MeshError, OSError, ValueError) as exc:
                self.problems.append(f"bundled catalog rejected: {exc}")
            cur = self.root / "current"
            pin = self._pin.load()
            if cur.is_dir() and pin.get("index_sha256"):
                try:
                    idx, models, mans = self._load_source(cur, pin["index_sha256"], "update")
                    if bundled is None or version_key(idx.get("version")) >= version_key(bundled[0].get("version")):
                        chosen = (idx, models, mans, "update")
                except (MeshError, OSError, ValueError) as exc:
                    self.problems.append(f"installed catalog update rejected: {exc}")
            chosen = chosen or bundled
            local_mans = self._load_local()
            self.active = {
                "source": chosen[3] if chosen else "none",
                "version": (chosen[0].get("version") if chosen else ""),
                "bundled_version": bundled[0].get("version") if bundled else "",
            }
            self.models = list(chosen[1]) if chosen else []
            self.presets = list(chosen[0].get("_presets") or []) if chosen else []
            self.clis = dict(chosen[0].get("_clis") or {}) if chosen else {}
            self.oauth = list(chosen[0].get("_oauth") or []) if chosen else []
            self.manifests = {}
            for m in (list(chosen[2]) if chosen else []) + local_mans:
                try:
                    a = ManifestAdapter(m, approved=self.host_approved, source=m.get("_origin", ""))
                    self.manifests[a.id] = a
                except MeshError as exc:
                    self.problems.append(f"manifest {m.get('id')!r} skipped: {exc}")

    def _load_local(self) -> list[dict[str, Any]]:
        out = []
        local = self.root / "local"
        if not local.is_dir():
            return out
        sums = read_json(local / "checksums.json", {}) or {}
        for p in sorted(local.glob("*.json")):
            if p.name == "checksums.json":
                continue
            if sums.get(p.name) != sha256_bytes(p.read_bytes()):
                self.problems.append(f"local manifest {p.name} changed after approval; ignored")
                continue
            try:
                m = json.loads(p.read_text(encoding="utf-8"))
                m["_origin"] = "local"
                out.append(m)
            except ValueError:
                self.problems.append(f"local manifest {p.name} is not JSON")
        return out

    @staticmethod
    def _extra_hosts(index: dict[str, Any]) -> list[str]:
        """Hosts named outside manifests: sign-in recipes (authorize, token, API) and the
        CLIs' sign-in pages. They go through the same approval as manifest hosts."""
        from urllib.parse import urlsplit

        hosts: list[str] = []
        for r in index.get("_oauth") or []:
            for k in ("authorizeUrl", "tokenUrl"):
                h = urlsplit(str(r.get(k) or "")).hostname
                if h:
                    hosts.append(h)
            hosts += [str(h) for h in r.get("api_hosts") or []]
        for spec in (index.get("_clis") or {}).values():
            hosts += [str(h) for h in ((spec.get("login") or {}).get("open_hosts") or [])]
        return sorted(set(hosts))

    def _extra_host_sources(self) -> list[tuple[str, str]]:
        from urllib.parse import urlsplit

        out = []
        for r in self.oauth:
            for h in [urlsplit(str(r.get(k) or "")).hostname for k in ("authorizeUrl", "tokenUrl")] + list(r.get("api_hosts") or []):
                if h:
                    out.append((str(h), f"oauth:{r.get('id')}"))
        for name, spec in self.clis.items():
            for h in (spec.get("login") or {}).get("open_hosts") or []:
                out.append((str(h), f"cli:{name}"))
        return out

    # ---- hosts ----
    def host_approved(self, host: str) -> bool:
        return host.lower() in (self._hosts.load().get("hosts") or {})

    def _approve_hosts_from(self, manifests: list[dict[str, Any]], how: str) -> None:
        def _upd(d: dict[str, Any]) -> None:
            hs = d.setdefault("hosts", {})
            for m in manifests:
                for h in m.get("hosts") or []:
                    hs.setdefault(str(h).lower(), {"by": how, "at": iso()})

        self._hosts.update(_upd)

    def approve_hosts(self, hosts: list[str], by: str = "user") -> None:
        def _upd(d: dict[str, Any]) -> None:
            for h in hosts:
                d.setdefault("hosts", {})[str(h).lower()] = {"by": by, "at": iso()}

        self._hosts.update(_upd)

    def pending_hosts(self) -> list[dict[str, Any]]:
        out = []
        for a in self.manifests.values():
            for h in a.unapproved_hosts():
                out.append({"host": h, "manifest": a.m["id"], "source": a.source})
        seen = {o["host"] for o in out}
        for h, src in self._extra_host_sources():
            if not self.host_approved(h) and h not in seen:
                out.append({"host": h, "manifest": src, "source": self.active.get("source", "")})
                seen.add(h)
        return out

    # ---- queries ----
    def model_hints(self, adapter: str, model: str, capability: str) -> dict[str, Any]:
        for m in self.models:
            if m.get("adapter") == adapter and m.get("model") == model and m.get("capability") in (capability, None):
                return m
        return {}

    def suggestions(self, capability: str) -> list[dict[str, Any]]:
        return [m for m in self.models if m.get("capability") == capability]

    def status(self) -> dict[str, Any]:
        return {
            **self.active,
            "manifests": [a.describe() for a in self.manifests.values()],
            "models": len(self.models),
            "pending_hosts": self.pending_hosts(),
            "drafts": self.list_drafts(),
            "problems": self.problems,
        }

    # ---- updates ----
    def install(self, source: str, index_sha256: str) -> dict[str, Any]:
        """Install a catalog update from a local directory or an https base URL.
        ``index_sha256`` pins the update's index.json (published with the release)."""
        with self._lock:
            stage = Path(tempfile.mkdtemp(prefix="stage-", dir=str(self._ensure_root())))
            try:
                if source.startswith("https://"):
                    self._download(source.rstrip("/"), stage, index_sha256)
                else:
                    src = Path(source).expanduser()
                    shutil.copytree(src, stage, dirs_exist_ok=True)
                index = verify_dir(stage, index_sha256)
                for rel in index.get("files") or {}:
                    if rel.startswith("manifests/"):
                        errs = validate_manifest(json.loads((stage / rel).read_text(encoding="utf-8")))
                        if errs:
                            raise IntegrityError(f"{rel}: " + "; ".join(errs))
                    elif rel == "oauth.json":
                        from .oauth import check_recipes

                        errs = check_recipes(json.loads((stage / rel).read_text(encoding="utf-8")).get("recipes") or [])
                        if errs:
                            raise IntegrityError("oauth.json: " + "; ".join(errs))
                cur = self.root / "current"
                old = self.root / f"previous-{new_id()}"
                if cur.exists():
                    cur.rename(old)
                stage.rename(cur)
                self._pin.save({"index_sha256": index_sha256.lower(), "version": index.get("version"), "installed_at": iso(), "source": source})
                if old.exists():
                    shutil.rmtree(old, ignore_errors=True)
            finally:
                if stage.exists():
                    shutil.rmtree(stage, ignore_errors=True)
            self.reload()
            return {"ok": True, "version": index.get("version"), "active": self.active, "pending_hosts": self.pending_hosts()}

    def _ensure_root(self) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        return self.root

    def _download(self, base: str, stage: Path, index_sha256: str) -> None:
        if self.transport is None:
            raise InvalidRequest("no transport for catalog download")
        r = self.transport.request(HttpRequest("GET", base + "/index.json", timeout=60))
        if not r.ok:
            raise IntegrityError(f"catalog index download failed: HTTP {r.status}")
        if sha256_bytes(r.body) != index_sha256.lower():
            raise IntegrityError("downloaded index.json does not match the pinned checksum")
        write_bytes_atomic(stage / "index.json", r.body)
        for rel in (json.loads(r.body.decode("utf-8")).get("files") or {}):
            if ".." in rel.split("/") or rel.startswith("/"):
                raise IntegrityError(f"bad path in catalog index: {rel}")
            fr = self.transport.request(HttpRequest("GET", f"{base}/{rel}", timeout=60))
            if not fr.ok:
                raise IntegrityError(f"catalog file {rel} download failed: HTTP {fr.status}")
            write_bytes_atomic(stage / rel, fr.body)

    # ---- drafts (main model proposes, user approves) ----
    def _drafts(self) -> Path:
        return self.root / "drafts"

    def propose(self, manifest: dict[str, Any], note: str = "") -> dict[str, Any]:
        errs = validate_manifest(manifest)
        if errs:
            raise InvalidRequest("manifest is not valid: " + "; ".join(errs))
        did = new_id("d")
        existing = self.manifests.get(f"manifest:{manifest['id']}")
        new_hosts = [h for h in manifest.get("hosts") or [] if not self.host_approved(h)]
        rec = {
            "draft_id": did,
            "created_at": iso(),
            "note": note[:2000],
            "manifest": manifest,
            "replaces": existing.m.get("version") if existing else None,
            "new_hosts": new_hosts,
            "status": "pending",
        }
        write_json(self._drafts() / f"{did}.json", rec)
        return {"draft_id": did, "new_hosts": new_hosts, "replaces": rec["replaces"], "status": "pending"}

    def list_drafts(self) -> list[dict[str, Any]]:
        d = self._drafts()
        if not d.is_dir():
            return []
        out = []
        for p in sorted(d.glob("*.json")):
            rec = read_json(p, {}) or {}
            out.append({k: rec.get(k) for k in ("draft_id", "created_at", "note", "new_hosts", "replaces", "status")} | {"id": (rec.get("manifest") or {}).get("id")})
        return out

    def get_draft(self, draft_id: str) -> dict[str, Any]:
        p = self._drafts() / f"{draft_id}.json"
        if not p.is_file() or not draft_id.isalnum():
            raise NotFound(f"draft {draft_id!r} not found")
        return read_json(p, {}) or {}

    def approve(self, draft_id: str) -> dict[str, Any]:
        """User action: accept a draft manifest and its hosts."""
        rec = self.get_draft(draft_id)
        m = rec["manifest"]
        errs = validate_manifest(m)
        if errs:
            raise InvalidRequest("draft no longer valid: " + "; ".join(errs))
        local = self.root / "local"
        raw = (json.dumps(m, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        name = f"{m['id']}.json"
        write_bytes_atomic(local / name, raw)
        sums = read_json(local / "checksums.json", {}) or {}
        sums[name] = sha256_bytes(raw)
        write_json(local / "checksums.json", sums)
        self.approve_hosts(list(m.get("hosts") or []), by=f"draft:{draft_id}")
        (self._drafts() / f"{draft_id}.json").unlink(missing_ok=True)
        self.reload()
        return {"ok": True, "manifest": m["id"], "hosts": m.get("hosts")}

    def reject(self, draft_id: str) -> dict[str, Any]:
        self.get_draft(draft_id)
        (self._drafts() / f"{draft_id}.json").unlink(missing_ok=True)
        return {"ok": True}

    def require_approved(self, adapter_id: str) -> None:
        a = self.manifests.get(adapter_id)
        if a and a.unapproved_hosts():
            raise ApprovalRequired(f"{adapter_id} waits for host approval", hosts=a.unapproved_hosts())

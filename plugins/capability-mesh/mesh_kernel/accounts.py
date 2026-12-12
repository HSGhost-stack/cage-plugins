"""
Accounts and the add-model wizard: the panel's model-centred view on top of
credentials and routing groups.

Nothing here adds a new kind of state the kernel did not have before:
  * an *account* is a credential; ``extra.vendor`` names its preset, and
    ``extra.enabled_models`` the models the user picked for it;
  * the models of a *capability* are the members of its default routing group
    (first = preferred, the rest = backups); other groups of the same capability
    are saved alternatives ("方案");
  * the order of a vendor's accounts is ``extra.order``; reordering moves the
    accounts' members inside every group, so "the upper one is used first" holds
    everywhere.
Secrets still go only through the transport (the host's secure window on the
platform), and sign-ins through the CLI login flow; this module never sees one.
"""

from __future__ import annotations

import fnmatch
import re
import time
from typing import Any
from urllib.parse import urlparse

from .contracts import CONTRACTS
from .errors import (
    AuthFailed,
    EgressUnavailable,
    HostNotAllowed,
    InvalidRequest,
    MeshError,
    NotFound,
    SecretMissing,
)
from .routing import RouteMember, RoutingGroup
from .transport.base import HttpRequest

CAPABILITY_ORDER = ("chat", "code", "image.generate", "image.edit", "vision", "audio.speech", "audio.transcribe",
                    "audio.music", "video.generate", "3d.generate")

# a model's kind from its name, when models.dev does not know it (order matters: first match wins)
_KIND_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("skip", ("embed", "moderation", "rerank", "guard", "search-preview")),
    ("audio.transcribe", ("whisper", "transcribe", "asr", "sensevoice", "paraformer", "speech-to-text", "stt")),
    ("audio.speech", ("tts", "text-to-speech", "cosyvoice", "speech")),
    ("audio.music", ("music", "song", "suno")),
    ("video.generate", ("video", "kling", "veo", "sora", "hunyuanvideo", "wan2", "wanx-video", "seedance")),
    ("3d.generate", ("3d", "rodin", "trellis", "tripo", "hunyuan3d")),
    ("image.edit", ("kontext", "inpaint", "image-edit", "edit")),
    ("image.both", ("gpt-image", "gpt-img", "4o-image", "dall-e-2", "seedream", "qwen-image", "nano-banana", "img2", "flash-image", "image-preview", "image-generation")),
    ("image.generate", ("dall-e", "flux", "stable-diffusion", "sdxl", "kolors", "cogview", "imagen", "wanx", "image")),
)
_VISION_HINTS = ("vision", "-vl", "vl-", "4o", "gpt-4.1", "gpt-4.5", "gpt-5", "o3", "o4", "claude", "gemini",
                 "glm-4v", "glm-4.5v", "glm-4.6v", "kimi-k2.5", "pixtral", "llava", "grok-3", "grok-4", "llama-4")


def kinds_of(model: str, info: dict[str, Any] | None = None) -> list[str]:
    """What a model can do, from models.dev's modalities when known, else from its name."""
    if isinstance(info, dict) and isinstance(info.get("modalities"), dict):
        mi = [str(x) for x in info["modalities"].get("input") or []]
        mo = [str(x) for x in info["modalities"].get("output") or []]
        out = []
        if "audio" in mi and "text" not in mi and "text" in mo:
            out.append("audio.transcribe")
        elif "text" in mo:
            out.append("chat")
            if "image" in mi:
                out.append("vision")
            if "audio" in mi:
                out.append("audio.transcribe")
        if "image" in mo:
            out.append("image.generate")
            if "image" in mi:
                out.append("image.edit")
        if "video" in mo:
            out.append("video.generate")
        if "audio" in mo and "text" not in mo:
            out.append("audio.speech")
        if out:
            return out
    low = model.lower()
    for kind, words in _KIND_RULES:
        if any(w in low for w in words):
            if kind == "skip":
                return []
            if kind == "image.both":
                return ["image.generate", "image.edit"]
            return [kind]
    out = ["chat"]
    if any(w in low for w in _VISION_HINTS):
        out.append("vision")
    return out


def _version_key(name: str) -> list[Any]:
    """Sort key putting newer-looking names first among glob matches (gemini-2.5 before 2.0)."""
    return [(-int(p) if p.isdigit() else p) for p in re.split(r"(\d+)", name)]


class Accounts:
    def __init__(self, kernel: Any) -> None:
        from .util import JsonStore

        self.k = kernel
        #: the last connection test (or vendor refusal) per account, for its state badge
        self._checks = JsonStore(kernel.state_dir / "account_checks.json", {"checks": {}})

    def remember(self, cred_id: str, result: dict[str, Any]) -> dict[str, Any]:
        entry = {"ok": result.get("ok"), "state": result.get("state"), "message": str(result.get("message") or "")[:200], "at": time.time()}
        self._checks.update(lambda d: d.setdefault("checks", {}).__setitem__(cred_id, entry))
        return result

    def checks(self) -> dict[str, Any]:
        return dict(self._checks.load().get("checks") or {})

    # ------------------------------------------------------------------
    # vendors (wizard step 1)
    # ------------------------------------------------------------------
    def preset(self, vendor: str) -> dict[str, Any]:
        for p in self.k.catalog.presets:
            if p.get("id") == vendor:
                return p
        raise NotFound(f"unknown vendor {vendor!r}")

    def vendors(self, refresh: bool = False) -> list[dict[str, Any]]:
        """The wizard's vendor cards, with what each can do; subscription vendors carry the
        detected command-line tool, if any."""
        clis = {c["name"]: c for c in self.k.clis.overview()}
        # each installed tool's own sign-in, checked side by side (each answer is cached)
        from concurrent.futures import ThreadPoolExecutor

        names = [n for n, c in clis.items() if (c.get("selected") or {}).get("meets_minimum")]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda n: self.k.clis.existing_login(n, refresh=refresh), names))
        added = {}
        for c in self.k.credentials.list():
            v = self.vendor_of(c)
            added[v] = added.get(v, 0) + 1
        out = []
        for p in self.k.catalog.presets:
            try:
                adapter = self.k.adapter(p["adapter"])
            except MeshError:
                continue  # a preset for an adapter this build does not have
            caps = [c for c in (p.get("capabilities") or adapter.capabilities) if c in adapter.capabilities and c in CONTRACTS]
            item = {k: p.get(k) for k in ("id", "title", "title_zh", "group", "adapter", "kind", "base_url", "hint", "console_url", "custom_url")}
            item["group"] = item["group"] or ("subscription" if p.get("kind") == "subscription" else "api_key")
            item["capabilities"] = caps
            item["accounts"] = added.get(p["id"], 0)
            item["balance"] = bool(p.get("balance"))
            if p.get("cli"):
                cli = clis.get(p["cli"]) or {}
                best = cli.get("selected") or {}
                installed = bool(best) and bool(best.get("meets_minimum"))
                cli_spec = self.k.clis.specs.get(p["cli"], {})
                item["cli"] = {
                    "name": p["cli"], "title": cli.get("title"), "installed": installed,
                    "version": best.get("version"), "outdated": bool(cli.get("outdated")), "missing": bool(cli.get("missing")),
                    "can_install": bool(cli.get("can_install_private")), "install": cli.get("install"),
                    "login_cmd": bool((cli_spec.get("login") or {}).get("argv")),
                }
                if installed:
                    # the tool's own sign-in: offered as "use this account" when it is there
                    ex = self.k.clis.existing_login(p["cli"])
                    shared = [c.id for c in self.k.credentials.list() if self.k.clis.shares_login(c) and self.vendor_of(c) == p["id"]]
                    item["cli"]["existing_login"] = bool(ex.get("logged_in"))
                    item["cli"]["shared_account"] = shared[0] if shared else None
            out.append(item)
        return out

    def vendor_of(self, cred: Any) -> str:
        """The preset a credential belongs to: recorded at creation, else guessed from its
        adapter and host (credentials made before the wizard existed)."""
        v = (cred.extra or {}).get("vendor")
        if v:
            return str(v)
        host = urlparse(cred.base_url).hostname if cred.base_url else None
        for p in self.k.catalog.presets:
            if p.get("adapter") != cred.adapter or p.get("custom_url"):
                continue
            pu = p.get("base_url") or ""
            if host is None and not pu:
                return str(p["id"])
            if host and pu and urlparse(pu).hostname == host:
                return str(p["id"])
        if cred.kind == "subscription":
            for p in self.k.catalog.presets:
                if p.get("adapter") == cred.adapter:
                    return str(p["id"])
        if cred.adapter == "anthropic":
            return "anthropic-compatible"
        return "openai-compatible" if cred.adapter == "openai" else cred.adapter

    # ------------------------------------------------------------------
    # adding an account (wizard step 2)
    # ------------------------------------------------------------------
    def add(self, vendor: str, label: str = "", egress: dict[str, Any] | None = None, base_url: str = "", shared: bool = False) -> dict[str, Any]:
        """A new account of a vendor. ``shared``: a subscription account that uses the
        command-line tool's existing sign-in (only when the tool is signed in, one per tool)."""
        p = self.preset(vendor)
        if shared:
            if not p.get("cli"):
                raise InvalidRequest("only a subscription through a command-line tool can use the tool's own sign-in")
            if not self.k.clis.existing_login(p["cli"]).get("logged_in"):
                raise InvalidRequest("the command-line tool is not signed in; sign in with the tool, or add a separate account")
            if any(self.k.clis.shares_login(c) and self.vendor_of(c) == vendor for c in self.k.credentials.list()):
                raise InvalidRequest("an account already uses this tool's own sign-in")
        same = [c for c in self.k.credentials.list() if self.vendor_of(c) == vendor]
        n = len(same) + 1
        ids = {c.id for c in self.k.credentials.list()}
        cid = f"{vendor}-{n}"
        while cid in ids:
            n += 1
            cid = f"{vendor}-{n}"
        url = (base_url or "").strip() or ("" if p.get("custom_url") else (p.get("base_url") or ""))
        if p.get("custom_url") and not url:
            raise InvalidRequest("this vendor needs its API address")
        extra = dict(p.get("extra") or {})
        extra["vendor"] = vendor
        if p.get("provider"):
            extra["provider"] = p["provider"]
        if p.get("balance"):
            extra["balance"] = dict(p["balance"])
        if p.get("console_url"):
            extra["console_url"] = p["console_url"]
        if shared:
            extra["shared_login"] = True
        extra["order"] = max([int((c.extra or {}).get("order") or 0) for c in same] + [0]) + 1
        data: dict[str, Any] = {"id": cid, "label": label.strip() or f"{p.get('title') or vendor} · {n}", "adapter": p["adapter"],
                                "kind": p.get("kind") or "api_key", "base_url": url, "extra": extra, "enabled": True,
                                "egress": egress or {"mode": "env"}}
        if shared:
            data["mode"] = "official_client"
        res = self.k.put_credential(data)
        cred = self.k.credentials.get(cid)
        cred_view = dict(res["credential"])
        cred_view["token_visible"] = cred.token_visible
        cred_view["shared_login"] = self.k.clis.shares_login(cred)
        adapter = self.k._builtin.get(cred.adapter)
        if getattr(adapter, "cli_name", None):
            cli_name = adapter.cli_name
            cred_view["cli"] = cli_name
            cred_view["login_cmd"] = bool((self.k.clis.specs.get(cli_name, {}).get("login") or {}).get("argv"))
            cred_view["oauth_recipe"] = (self.k.oauth_recipe_for(cli_name) or {}).get("id") if cred.kind == "subscription" else None
        if self.k.clis.shares_login(cred):
            nxt = "test"
        elif cred.kind == "subscription":
            nxt = "login" if cred.mode == "official_client" else "oauth"
        elif cred.needs_secret:
            nxt = "secret"
        else:
            nxt = "test"
        return {"credential": cred_view, "egress": res.get("egress"), "next": nxt}

    # ------------------------------------------------------------------
    # connection test
    # ------------------------------------------------------------------
    def test(self, cred_id: str) -> dict[str, Any]:
        """Is this account usable? One cheap request where the vendor has one (the model list,
        or the account page); the answer names what is wrong. Remembered for the badge."""
        return self.remember(cred_id, self._test(cred_id))

    def _test(self, cred_id: str) -> dict[str, Any]:
        cred = self.k.credentials.get(cred_id)
        a = self.k.adapter(cred.adapter)
        if cred.kind == "subscription" and getattr(a, "cli_name", None):
            try:
                st = self.k.cli_login_status(cred_id)
            except MeshError as exc:
                return {"ok": False, "state": "cli_missing" if "not installed" in str(exc) else "error", "message": str(exc)}
            if not st.get("known"):
                return {"ok": None, "state": "unknown", "message": "this CLI cannot report its sign-in; the first job will show it"}
            return {"ok": bool(st.get("logged_in")), "state": "ok" if st.get("logged_in") else "login_expired", "message": st.get("output", "")[-200:]}
        if cred.needs_secret and not self._secret_set(cred):
            return {"ok": False, "state": "secret_missing", "message": "no key yet"}
        req = self._probe(cred, a)
        if req is None:
            return {"ok": None, "state": "untested", "message": "this vendor has no free test request; the first job checks the key"}
        try:
            r = self.k.transport.request(req, cred)
        except SecretMissing as exc:
            return {"ok": False, "state": "secret_missing", "message": str(exc)}
        except EgressUnavailable as exc:
            return {"ok": False, "state": "egress_unavailable", "message": str(exc)}
        except HostNotAllowed as exc:
            return {"ok": False, "state": "host_not_allowed", "message": str(exc)}
        except AuthFailed as exc:
            return {"ok": False, "state": "key_invalid", "message": str(exc)}
        except MeshError as exc:
            return {"ok": False, "state": "network", "message": str(exc)}
        if r.status in (401, 403):
            return {"ok": False, "state": "key_invalid", "message": f"the vendor refused the key (HTTP {r.status})"}
        if r.status == 404:
            return {"ok": True, "state": "ok", "message": "connected (no model list at this address)"}
        if not r.ok:
            return {"ok": False, "state": "error", "message": f"HTTP {r.status}: {r.text()[:200]}"}
        return {"ok": True, "state": "ok", "message": "connected"}

    def _secret_set(self, cred: Any) -> bool:
        try:
            return bool(self.k.transport.secret_status(cred).get("set"))
        except MeshError:
            return False

    @staticmethod
    def _probe(cred: Any, a: Any) -> HttpRequest | None:
        if a.id == "openai":
            return HttpRequest("GET", a.base(cred) + "/models", {"Accept": "application/json", **a.headers(cred)}, None, 20.0, auth=a.auth(cred))
        if a.id == "anthropic":
            return HttpRequest("GET", a.base(cred) + "/v1/models", {"Accept": "application/json", "anthropic-version": "2023-06-01"}, None, 20.0,
                               auth=a.auth(cred))
        if a.id == "gemini":
            return HttpRequest("GET", a.base(cred) + "/v1beta/models?pageSize=1", {"Accept": "application/json", **a.headers(cred)}, None, 20.0,
                               auth=a.auth(cred))
        if a.id == "replicate":
            return HttpRequest("GET", "https://api.replicate.com/v1/account", {"Accept": "application/json"}, None, 20.0, auth=a.auth(cred))
        return None

    # ------------------------------------------------------------------
    # models (wizard step 3, account "manage models")
    # ------------------------------------------------------------------
    @staticmethod
    def _model_kinds(model: str, info: dict[str, Any] | None, caps: list[str], vendor: str) -> list[str]:
        ks = [k for k in kinds_of(model, info) if k in caps]
        if vendor == "openai-compatible" and "image.generate" in ks and "image.edit" in caps and "image.edit" not in ks and "dall-e-3" not in model.lower():
            ks.append("image.edit")
        if vendor == "gemini" and "vision" in ks and "audio.transcribe" in caps and "audio.transcribe" not in ks:
            ks.append("audio.transcribe")
        return ks

    def models(self, cred_id: str) -> dict[str, Any]:
        """The models this account offers, by capability: the live list when the vendor has
        one (else the catalog's), each with a price when known and ``default`` for the ones
        ticked by default (or already enabled)."""
        cred = self.k.credentials.get(cred_id)
        vendor = self.vendor_of(cred)
        try:
            p = self.preset(vendor)
        except NotFound:
            p = {}
        a = self.k.adapter(cred.adapter)
        caps = [c for c in (p.get("capabilities") or a.capabilities) if c in a.capabilities]
        provider = (cred.extra or {}).get("provider") or p.get("provider")
        info_of = self._models_dev(provider)
        source, error, names = "catalog", "", []
        if getattr(a, "cli_name", None):
            spec = self.k.clis.spec(a.cli_name)
            names = [""] + list((spec.get("model_aliases") or {}).keys())
            source = "cli"
        elif p.get("list_models", hasattr(a, "list_models")) and hasattr(a, "list_models"):
            try:
                names = a.list_models(cred, self.k.transport)
                source = "live" if names else "catalog"
                if not names:
                    error = "the vendor returned no model list"
            except MeshError as exc:
                error = str(exc)
        rows: dict[str, set[str]] = {}
        if source == "live":
            for n in names:
                ks = self._model_kinds(n, info_of(n), caps, vendor)
                if ks:
                    rows.setdefault(n, set()).update(ks)
        if source == "cli":
            for n in names:
                rows[n] = set(caps)
        if source == "catalog" or not rows:
            for f in p.get("fallback") or []:
                ks = [k for k in f.get("capabilities") or [] if k in caps]
                if ks:
                    rows.setdefault(str(f["model"]), set()).update(ks)
            for m in self.k.catalog.models:
                if m.get("adapter") == cred.adapter and m.get("capability") in caps:
                    rows.setdefault(str(m["model"]), set()).add(m["capability"])
            if rows and source != "cli":
                source = "catalog"
        enabled = {(e.get("model"), e.get("capability")) for e in (cred.extra or {}).get("enabled_models") or [] if isinstance(e, dict)}
        enabled |= {(m.model, g.capability) for g in self.k.routes.list() for m in g.members if m.credential == cred.id}
        for n, cap in enabled:
            if isinstance(n, str) and cap in caps:
                rows.setdefault(n, set()).add(cap)
        suggest = p.get("suggest") or {}
        picked_default: dict[str, str] = {}
        for cap, pats in suggest.items():
            for pat in pats:
                hits = sorted((n for n, ks in rows.items() if cap in ks and fnmatch.fnmatchcase(n, pat)), key=_version_key)
                if hits:
                    picked_default.setdefault(cap, hits[0])
                    break
        out = []
        for n in sorted(rows, key=lambda x: (x != "", x.lower())):
            for cap in sorted(rows[n], key=CAPABILITY_ORDER.index):
                item: dict[str, Any] = {"model": n, "capability": cap}
                if (n, cap) in enabled:
                    item["enabled"] = True
                item["default"] = (n, cap) in enabled or picked_default.get(cap) == n or (source == "cli" and n == "")
                price = self._price(cred, n, cap, provider)
                if price:
                    item["price"] = price
                out.append(item)
        if not out and source == "live":
            error = error or "none of the vendor's models fits what Mesh can do with this account"
        return {"source": source, "error": error, "capabilities": caps, "models": out}

    def _models_dev(self, provider: str | None) -> Any:
        try:
            doc = self.k.schemas.models_dev()
        except MeshError:
            doc = {}
        models = ((doc.get(provider) or {}).get("models") or {}) if provider and isinstance(doc, dict) else {}
        return lambda name: models.get(name) or models.get(name.removeprefix("models/"))

    def _price(self, cred: Any, model: str, cap: str, provider: str | None) -> dict[str, Any] | None:
        hint = self.k.catalog.model_hints(cred.adapter, model, cap)
        if hint.get("price_usd") is not None:
            return {"usd": hint["price_usd"], "unit": hint.get("price_unit") or "call"}
        info = self._models_dev(provider)(model) if provider else None
        cost = (info or {}).get("cost") if isinstance(info, dict) else None
        if isinstance(cost, dict) and isinstance(cost.get("input"), (int, float)):
            return {"in_mtok": cost["input"], "out_mtok": cost.get("output") or cost["input"]}
        if model:
            tp = self.k.token_price(cred.adapter, model)
            if tp:
                return {"in_mtok": tp[0], "out_mtok": tp[1]}
        return None

    # ------------------------------------------------------------------
    # enabling models (wizard step 4)
    # ------------------------------------------------------------------
    def enable_models(self, cred_id: str, picks: list[dict[str, Any]]) -> dict[str, Any]:
        """Add picked models to their capabilities: the capability's default group gets
        them as backups, or a new group is made the default when the capability had none.
        Unpicked models of this account that were enabled before are removed again."""
        cred = self.k.credentials.get(cred_id)
        clean = []
        for pk in picks or []:
            cap, model = str(pk.get("capability") or ""), str(pk.get("model") or "")
            if cap not in CONTRACTS:
                raise InvalidRequest(f"unknown capability {cap!r}")
            clean.append((model, cap))
        before = {(e.get("model"), e.get("capability")) for e in (cred.extra or {}).get("enabled_models") or [] if isinstance(e, dict)}
        before |= {(m.model, g.capability) for g in self.k.routes.list() for m in g.members if m.credential == cred.id}
        removed = before - set(clean)
        added: dict[str, list[str]] = {}
        new_default: list[str] = []
        for model, cap in clean:
            g = self.k.routes.default_for(cap)
            member = RouteMember(credential=cred.id, model=model)
            if g is None:
                gid = self._free_group_id(cap)
                self.k.put_route({"id": gid, "capability": cap, "title": "", "members": [member.__dict__]}, make_default=True)
                new_default.append(cap)
            elif not any(m.credential == cred.id and m.model == model for m in g.members):
                d = g.to_dict()
                d["members"] = d["members"] + [member.__dict__]
                self.k.put_route(d)
            else:
                continue
            added.setdefault(cap, []).append(model)
        for model, cap in removed:
            for g in self.k.groups_for(cap):
                keep = [m for m in g.members if not (m.credential == cred.id and m.model == model)]
                if len(keep) != len(g.members):
                    if keep:
                        d = g.to_dict()
                        d["members"] = [m.__dict__ for m in keep]
                        self.k.put_route(d)
                    else:
                        self.k.routes.delete(g.id)
        extra = dict(cred.extra or {})
        extra["enabled_models"] = [{"model": m, "capability": c} for m, c in clean]
        self.k.put_credential({"id": cred.id, "extra": extra})
        return {"added": added, "new_default": new_default, "removed": [{"model": m, "capability": c} for m, c in sorted(removed)],
                "empty": [c for c in CAPABILITY_ORDER if self.k.routes.default_for(c) is None and any(c == rc for _, rc in removed)]}

    def _free_group_id(self, cap: str) -> str:
        base = cap.replace(".", "-")
        ids = {g.id for g in self.k.routes.list()}
        gid, n = base, 2
        while gid in ids:
            gid, n = f"{base}-{n}", n + 1
        return gid

    # ------------------------------------------------------------------
    # account order
    # ------------------------------------------------------------------
    def reorder(self, ids: list[str]) -> dict[str, Any]:
        """Set the order of some accounts (one vendor's, as dragged on the accounts page) and
        move their members inside every routing group into that order, keeping the places
        the block of these accounts takes in the group."""
        ids = [str(i) for i in ids]
        for n, cid in enumerate(ids, 1):
            cred = self.k.credentials.get(cid)
            self.k.put_credential({"id": cred.id, "extra": {**(cred.extra or {}), "order": n}})
        rank = {cid: n for n, cid in enumerate(ids)}
        for g in self.k.routes.list():
            slots = [i for i, m in enumerate(g.members) if m.credential in rank]
            if len(slots) < 2:
                continue
            moved = sorted((g.members[i] for i in slots), key=lambda m: rank[m.credential])
            members = list(g.members)
            for i, m in zip(slots, moved):
                members[i] = m
            if members != g.members:
                d = g.to_dict()
                d["members"] = [m.__dict__ for m in members]
                self.k.routes.put(RoutingGroup.from_dict(d))
        return {"ok": True}

    # ------------------------------------------------------------------
    # the accounts page
    # ------------------------------------------------------------------
    def overview(self) -> dict[str, Any]:
        creds = self.k.list_credentials()
        groups = self.k.routes.list()
        switches = self.k.routes.switches()
        tz = self.k.settings()["spend_guard"].get("timezone")
        midnight = self.k.quota.midnight(tz)
        names = {d["id"]: d.get("label") or d["id"] for d in creds}
        checks = self.checks()
        out = []
        for d in creds:
            cred = self.k.credentials.get(d["id"])
            d["vendor"] = self.vendor_of(cred)
            d["order"] = int((cred.extra or {}).get("order") or 0)
            d["models_enabled"] = [{"capability": g.capability, "model": m.model, "group": g.id}
                                   for g in groups for m in g.members if m.credential == cred.id]
            d["spend_today_usd"] = round(self.k.quota.spend_of(cred.id, midnight), 6)
            d["spend_30d_usd"] = d["usage"]["usd_30d"]
            d["balance_supported"] = bool((cred.extra or {}).get("balance"))
            blocked, _why = self.k.quota.blocked_until(cred)
            if blocked:
                d["state_until"] = blocked
            last = checks.get(cred.id)
            if last:
                d["last_check"] = last
            if d.get("state") == "ok":
                # a failed test or a refusal by the vendor shows until the next good one; a
                # sign-in account nobody checked yet says so instead of "ready"
                if last and last.get("ok") is False:
                    d["state"], d["state_detail"] = last.get("state") or "error", last.get("message") or ""
                elif not last and cred.kind == "subscription":
                    d["state"] = "unchecked"
            mine = [s for s in switches if s.get("from") == cred.id or s.get("to") == cred.id]
            if mine:
                s = dict(mine[-1])
                s["from_label"], s["to_label"] = names.get(s.get("from"), s.get("from")), names.get(s.get("to"), s.get("to"))
                d["last_switch"] = s
            out.append(d)
        out.sort(key=lambda x: (x["vendor"], x["order"], x.get("label") or x["id"]))
        return {"accounts": out, "vendors": {v["id"]: {"title": v["title"], "title_zh": v.get("title_zh"), "group": v["group"]}
                                             for v in self.vendors()}}

    def delete(self, cred_id: str) -> dict[str, Any]:
        """Delete an account and take its models out of every capability (a group left
        without members is removed); returns the capabilities that now have no model."""
        res = self.k.delete_credential(cred_id)
        emptied = []
        for g in self.k.routes.list():
            keep = [m for m in g.members if m.credential != cred_id]
            if len(keep) == len(g.members):
                continue
            if keep:
                d = g.to_dict()
                d["members"] = [m.__dict__ for m in keep]
                self.k.routes.put(RoutingGroup.from_dict(d))
            else:
                self.k.routes.delete(g.id)
                if self.k.routes.default_for(g.capability) is None:
                    emptied.append(g.capability)
        return {**res, "emptied": sorted(set(emptied))}

    def models_view(self) -> dict[str, Any]:
        """The models page: per capability, its default group's members in order, plus the
        saved alternative groups and what the accounts could add."""
        routes = self.k.routes
        defaults = routes.defaults()
        creds = {c.id: c for c in self.k.credentials.list()}
        health = routes.health()
        caps = []
        for cap in CAPABILITY_ORDER:
            if cap not in CONTRACTS:
                continue
            groups = [g for g in routes.list() if g.capability == cap]
            gid = defaults.get(cap)
            main = next((g for g in groups if g.id == gid), groups[0] if groups else None)
            members = []
            for i, m in enumerate(main.members if main else []):
                c = creds.get(m.credential)
                row: dict[str, Any] = {"credential": m.credential, "model": m.model, "aux_models": list(m.aux_models or []),
                                       "label": (c.label or c.id) if c else m.credential, "vendor": self.vendor_of(c) if c else "",
                                       "missing": c is None, "role": "preferred" if i == 0 else "backup"}
                if c is not None:
                    blocked, why = self.k.quota.blocked_until(c)
                    if not c.enabled:
                        row["state"] = "disabled"
                    elif blocked:
                        row["state"], row["until"], row["detail"] = "quota_exhausted", blocked, why
                    elif m.key in health:
                        row["state"], row["detail"] = "cooling", health[m.key].get("reason")
                    else:
                        row["state"] = "ok"
                    price = self._price(c, m.model, cap, (c.extra or {}).get("provider"))
                    if price:
                        row["price"] = price
                members.append(row)
            caps.append({"capability": cap, "group": main.to_dict() if main else None, "members": members,
                         "plans": [{"id": g.id, "title": g.title, "default": g.id == gid} for g in groups],
                         "candidates": self.candidates(cap)})
        return {"capabilities": caps, "accounts": len(creds), "modes": ["order", "rotate", "least_used", "soonest_reset"],
                "preferences": ["quality", "cost", "speed"]}

    def candidates(self, cap: str) -> list[dict[str, Any]]:
        """Models the user already has that can do ``cap``, for the add drop-down: an
        account's models enabled for ``cap`` (or for another capability when the model can
        also do ``cap``, e.g. a chat model that sees images), members of ``cap``'s groups,
        and a CLI account's default model."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        groups = [g for g in self.k.routes.list() if g.capability == cap]
        for c in self.k.credentials.list():
            try:
                a = self.k.adapter(c.adapter)
            except MeshError:
                continue
            if cap not in a.capabilities:
                continue
            info = self._models_dev((c.extra or {}).get("provider"))
            vendor = self.vendor_of(c)
            acaps = list(a.capabilities)
            names: set[str] = set()
            for e in (c.extra or {}).get("enabled_models") or []:
                if isinstance(e, dict) and isinstance(e.get("model"), str):
                    if e.get("capability") == cap or (e["model"] and cap in self._model_kinds(e["model"], info(e["model"]), acaps, vendor)):
                        names.add(e["model"])
            names |= {m.model for g in groups for m in g.members if m.credential == c.id}
            if getattr(a, "cli_name", None):
                names.add("")
            for n in sorted(names):
                row: dict[str, Any] = {"credential": c.id, "label": c.label or c.id, "model": n}
                price = self._price(c, n, cap, (c.extra or {}).get("provider"))
                if price:
                    row["price"] = price
                out[(c.id, n)] = row
        return list(out.values())

    # ------------------------------------------------------------------
    # per-capability order & switching (replaces the routing-group dialog)
    # ------------------------------------------------------------------
    def put_order(self, cap: str, data: dict[str, Any]) -> dict[str, Any]:
        """Save a capability's group from the "order & switching" area: the default group
        (or ``group`` when one is named) is created, changed, or removed when it has no model
        left. Returns the capability's new view and whether it still has a model."""
        if cap not in CONTRACTS:
            raise InvalidRequest(f"unknown capability {cap!r}")
        gid = str(data.get("id") or "") or (self.k.routes.defaults().get(cap) or self._free_group_id(cap))
        members = data.get("members") or []
        if not members:
            existed = any(g.id == gid for g in self.k.routes.list())
            if existed:
                self.k.routes.delete(gid)
            return {"empty": self.k.routes.default_for(cap) is None, "deleted": existed}
        body = {**{k: v for k, v in data.items() if k != "make_default"}, "id": gid, "capability": cap}
        g = self.k.put_route(body, make_default=bool(data.get("make_default")))
        return {"group": g, "empty": False}

    def save_plan(self, cap: str, title: str, data: dict[str, Any]) -> dict[str, Any]:
        """"另存为方案": a copy of the current settings under a new group whose id is made
        from the title."""
        title = (title or "").strip()
        if not title:
            raise InvalidRequest("a plan needs a name")
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        base = f"{cap.replace('.', '-')}-{slug}" if slug else f"{cap.replace('.', '-')}-plan"
        ids = {g.id for g in self.k.routes.list()}
        gid, n = base, 2
        while gid in ids:
            gid, n = f"{base}-{n}", n + 1
        body = {**data, "id": gid, "capability": cap, "title": title}
        return {"group": self.k.put_route(body, make_default=False)}


def note_switch(routes: Any, group: RoutingGroup, failed: RouteMember, kind: str, error: dict[str, Any], to: RouteMember) -> None:
    """Record that a call moved from one account to the next (shown on the account cards)."""
    routes.log_switch({"at": time.time(), "capability": group.capability, "group": group.id, "from": failed.credential,
                       "from_model": failed.model, "to": to.credential, "to_model": to.model, "kind": kind,
                       "reason": str(error.get("message") or "")[:200]})

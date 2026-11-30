"""
OAuth sign-in for subscription credentials in inject mode.

Recipes are data (``catalog/oauth.json``). The fields the platform contract
defines (§4.9) are mirrored into ``plugin.json`` ``contributes.platform.oauth``
because the host only accepts recipes from the manifest; a test keeps the two
identical. Mesh-only fields (``cli``, ``api_base``, ``account_claim``) stay in
the catalog.

  * platform transport: ``POST /v1/oauth/login`` — sign-in, token exchange and
    every refresh happen on the host; tokens never reach this process;
  * standalone: Mesh runs the authorization-code flow with PKCE itself, on a
    loopback redirect, stores the access token as the credential's secret and
    the refresh token next to it in the keyring, and refreshes 60 s before
    expiry or once after a 401.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets as pysecrets
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from .credentials import Credential
from .errors import AuthFailed, MeshError, NotFound, TransportError
from .transport.base import HttpRequest, Transport
from .util import JsonStore, new_id

#: authorize parameters the protocol owns; a recipe may not set them
PROTOCOL_PARAMS = frozenset({"state", "redirect_uri", "client_id", "response_type", "code_challenge", "code_challenge_method", "scope"})

CONTRACT_FIELDS = ("id", "title", "authorizeUrl", "tokenUrl", "clientId", "clientSecret", "scopes", "redirect", "authorizeParams", "tokenFormat", "pkce")
REFRESH_SUFFIX = "#refresh"


def manifest_recipes(recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The part of each recipe the platform manifest carries."""
    return [{k: r[k] for k in CONTRACT_FIELDS if k in r} for r in recipes]


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(pysecrets.token_bytes(32)).decode().rstrip("=")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def jwt_claims(token: str) -> dict[str, Any]:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


class OAuthManager:
    """Standalone OAuth (the platform transport does this on the host)."""

    def __init__(self, state_dir: Path, recipes: list[dict[str, Any]], transport: Transport) -> None:
        self.problems: list[str] = []
        good = []
        for r in recipes:
            errs = check_recipes([r])
            if errs:
                self.problems += errs  # an invalid recipe is never used
            else:
                good.append(r)
        self.recipes = {r["id"]: r for r in good}
        self.transport = transport
        self.meta = JsonStore(Path(state_dir) / "oauth.json", {"credentials": {}})
        self._flows: dict[str, dict[str, Any]] = {}
        self._refresh_lock = threading.Lock()

    def recipe(self, rid: str) -> dict[str, Any]:
        r = self.recipes.get(rid)
        if r is None:
            raise NotFound(f"unknown sign-in recipe {rid!r}")
        return r

    def recipe_for_cli(self, cli: str) -> dict[str, Any] | None:
        return next((r for r in self.recipes.values() if r.get("cli") == cli), None)

    # ---- sign-in ----
    def start(self, cred: Credential, rid: str, secrets: Any, store_extra) -> dict[str, Any]:
        r = self.recipe(rid)
        verifier, challenge = pkce_pair()
        state = pysecrets.token_urlsafe(24)
        red = r.get("redirect") or {"host": "127.0.0.1", "port": 0, "path": "/callback"}
        flow_id = new_id("o")
        flow: dict[str, Any] = {"state": "waiting", "credential": cred.id, "recipe": rid}
        mgr = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_GET(self) -> None:
                u = urlsplit(self.path)
                if u.path != red["path"]:
                    self.send_response(404)
                    self.end_headers()
                    return
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                ok = q.get("state") == state and "code" in q
                self.send_response(200 if ok else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(("<p>Signed in. You can close this tab.</p>" if ok else "<p>Sign-in failed.</p>").encode())
                if ok:
                    flow["code"] = q["code"]
                elif q.get("state") == state:
                    flow["error"] = q.get("error") or "no code"

        if (red.get("host") or "127.0.0.1") not in ("localhost", "127.0.0.1"):
            raise AuthFailed("sign-in redirects must go to localhost")
        server = HTTPServer(("127.0.0.1", int(red.get("port") or 0)), H)  # loopback only, whatever the recipe says
        port = server.server_address[1]
        redirect_uri = f"http://{red.get('host') or '127.0.0.1'}:{port}{red['path']}"
        extra = dict(r.get("authorizeParams") or {})
        errs = check_recipes([r])
        if errs:
            server.server_close()
            raise AuthFailed("invalid sign-in recipe: " + "; ".join(errs))
        params = {
            **extra,
            "response_type": "code",
            "client_id": r["clientId"],
            "redirect_uri": redirect_uri,
            "scope": " ".join(r.get("scopes") or []),
            "state": state,
        }
        if r.get("pkce", True):
            params.update(code_challenge=challenge, code_challenge_method="S256")
        base = urlsplit(r["authorizeUrl"])
        query = [(k, v) for k, v in parse_qsl(base.query, keep_blank_values=True) if k.lower() not in PROTOCOL_PARAMS] + list(params.items())
        flow["authorize_url"] = urlunsplit((base.scheme, base.netloc, base.path, urlencode(query), ""))

        def wait() -> None:
            server.timeout = 1.0
            deadline = time.time() + 600
            try:
                while time.time() < deadline and "code" not in flow and "error" not in flow:
                    server.handle_request()
            finally:
                server.server_close()
            if "code" not in flow:
                flow["state"] = "failed"
                flow.setdefault("error", "timed out")
                return
            try:
                tok = mgr._exchange(r, cred, {"grant_type": "authorization_code", "code": flow.pop("code"), "redirect_uri": redirect_uri,
                                              **({"code_verifier": verifier} if r.get("pkce", True) else {})}, state)
                mgr._store(cred, r, tok, secrets, store_extra)
                flow["state"] = "done"
            except MeshError as exc:
                flow["state"], flow["error"] = "failed", str(exc)

        threading.Thread(target=wait, daemon=True).start()
        self._flows[flow_id] = flow
        return {"flow": flow_id, "authorize_url": flow["authorize_url"], "redirect_uri": redirect_uri}

    def flow(self, flow_id: str) -> dict[str, Any]:
        f = self._flows.get(flow_id)
        if f is None:
            raise NotFound("sign-in flow not found")
        return {k: v for k, v in f.items() if k in ("state", "error", "credential", "recipe", "authorize_url")}

    def _exchange(self, r: dict[str, Any], cred: Credential, fields: dict[str, str], state: str | None = None) -> dict[str, Any]:
        body = {"client_id": r["clientId"], **fields}
        if r.get("clientSecret"):
            body["client_secret"] = r["clientSecret"]
        if r.get("tokenFormat") == "json":
            if state:
                body["state"] = state
            req = HttpRequest.json_body("POST", r["tokenUrl"], body, timeout=60)
        else:
            req = HttpRequest("POST", r["tokenUrl"], {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, urlencode(body).encode(), 60.0)
        resp = self.transport.request(req, cred)
        if resp.status >= 500 or resp.status == 429:
            # the token endpoint is down or busy: transient, not a reason to sign in again
            raise TransportError(f"token endpoint unavailable (HTTP {resp.status})")
        try:
            data = resp.json() if resp.body else {}
        except ValueError:
            data = {}
        if not resp.ok or not isinstance(data, dict) or not data.get("access_token"):
            raise AuthFailed(f"token endpoint refused the sign-in (HTTP {resp.status})")
        return data

    def _store(self, cred: Credential, r: dict[str, Any], tok: dict[str, Any], secrets: Any, store_extra) -> None:
        secrets.put(cred.secret_ref, tok["access_token"])
        if tok.get("refresh_token"):
            secrets.put(cred.secret_ref + REFRESH_SUFFIX, tok["refresh_token"])
        expires = time.time() + float(tok["expires_in"]) if tok.get("expires_in") else None
        extra: dict[str, Any] = {}
        claim = r.get("account_claim")
        if claim and tok.get("id_token"):
            cur: Any = jwt_claims(tok["id_token"])
            for part in claim.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
            if isinstance(cur, str):
                extra["account_id"] = cur  # not a secret: an account identifier the vendor wants as a header
        self.meta.update(lambda d: d.setdefault("credentials", {}).__setitem__(cred.id, {"recipe": r["id"], "expires": expires, "relogin": False}))
        if store_extra:
            store_extra(cred.id, extra)

    # ---- refresh (called by the standalone transport) ----
    def info(self, cred_id: str) -> dict[str, Any] | None:
        return (self.meta.load().get("credentials") or {}).get(cred_id)

    def needs_refresh(self, cred: Credential) -> bool:
        m = self.info(cred.id)
        return bool(m and m.get("expires") and m["expires"] - time.time() < 60)

    def refresh(self, cred: Credential, secrets: Any) -> None:
        m = self.info(cred.id)
        if not m:
            raise AuthFailed("credential has no OAuth sign-in")
        with self._refresh_lock:
            rt = secrets.get(cred.secret_ref + REFRESH_SUFFIX)
            if not rt:
                self._mark_relogin(cred.id)
                raise AuthFailed("sign-in expired; sign in again", platform_code="relogin_required")
            try:
                tok = self._exchange(self.recipe(m["recipe"]), cred, {"grant_type": "refresh_token", "refresh_token": rt})
            except AuthFailed:
                self._mark_relogin(cred.id)
                raise AuthFailed("sign-in expired; sign in again", platform_code="relogin_required") from None
            self._store(cred, self.recipe(m["recipe"]), tok, secrets, None)

    def _mark_relogin(self, cid: str) -> None:
        def _upd(d: dict[str, Any]) -> None:
            rec = d.setdefault("credentials", {}).get(cid)
            if rec:
                rec["relogin"] = True

        self.meta.update(_upd)


def check_recipes(recipes: list[dict[str, Any]]) -> list[str]:
    errs = []
    for r in recipes:
        for k in ("id", "authorizeUrl", "tokenUrl", "clientId"):
            if not r.get(k):
                errs.append(f"{r.get('id')}: missing {k}")
        for k in ("authorizeUrl", "tokenUrl"):
            if r.get(k) and not str(r[k]).startswith("https://"):
                errs.append(f"{r.get('id')}: {k} must be https")
            v = str(r.get(k) or "")
            if ("\\" in v or "@" in v or "#" in v or "%40" in v.lower() or not v.isascii()
                    or any(c.isspace() or not c.isprintable() or ord(c) < 32 or ord(c) == 127 for c in v)):
                errs.append(f"{r.get('id')}: {k} may not carry @ or %40, a fragment, backslashes, spaces, "
                            "invisible or non-ASCII characters")
        red = r.get("redirect") or {}
        if red and red.get("host") not in ("localhost", "127.0.0.1"):
            errs.append(f"{r.get('id')}: redirect host must be localhost or 127.0.0.1")
        bad = {str(k).strip().lower() for k in (r.get("authorizeParams") or {})} & PROTOCOL_PARAMS
        if bad:
            errs.append(f"{r.get('id')}: authorizeParams may not set {sorted(bad)}")
        q = {k.strip().lower() for k, _ in parse_qsl(urlsplit(str(r.get("authorizeUrl") or "")).query, keep_blank_values=True)}
        if q & PROTOCOL_PARAMS:
            errs.append(f"{r.get('id')}: authorizeUrl may not carry {sorted(q & PROTOCOL_PARAMS)} in its query")
        if r.get("console_url"):
            from .errors import MeshError as _ME
            from .util import console_url_ok

            try:
                console_url_ok(r["console_url"])
            except _ME as exc:
                errs.append(f"{r.get('id')}: {exc}")
        for h in r.get("api_hosts") or []:
            if not isinstance(h, str) or not h or "/" in h or " " in h:
                errs.append(f"{r.get('id')}: bad api host {h!r}")
    return errs


"""
Code-agent CLIs (Codex, Claude Code, Gemini CLI, Antigravity): find them, install
a private copy when needed, give every credential its own HOME, and run their
own login flows.

Rules (user decisions):
  * a shared install (desktop app, system, npm global, ~/.local/bin) is
    execute-only: never upgraded, modified or deleted;
  * Mesh's own copy is pinned in the catalog (version + sha512 integrity of each
    npm tarball), downloaded through the transport, verified, and unpacked into
    ``<state>/clis/<name>/<version>`` without running any install script; no
    sudo, no apt — CLIs that come with a desktop-app plugin point to that plugin;
  * each credential gets ``<state>/homes/<credential>`` as HOME (with the CLI's
    own config dir inside it); the real ~/.codex, ~/.claude, ~/.gemini, the
    host's account homes and other plugins' folders are never touched;
  * with the host platform present, the project search server and its routing
    instructions are registered in each per-credential HOME, as the accounts
    framework's ``searchClient`` does.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import platform as pyplatform
import re
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .credentials import Credential
from .errors import Cancelled, IntegrityError, InvalidRequest, MeshError, NotFound, NotSupported
from .transport.base import HttpRequest, Transport
from .util import child_env, new_id, read_json, write_json

VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
URL_RE = re.compile(r"https://[^\s\"'<>]+")
CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4,5})\b")
PASSTHROUGH = (".gitconfig", ".config/git", ".ssh")
# folders no per-credential HOME may link to or contain (see the accounts rules)
PROTECTED = (".local/share/workbench", ".local/share/cage", ".local/share/keyrings", ".local/share/mcp-relay", ".local/share/plugins",
             ".config/mcp-relay", ".config/Claude", ".claude", ".claude.json", ".codex", ".gemini")
BLOCK_BEGIN = "<!-- project-search: kept by the workbench, edits here are replaced -->"
BLOCK_END = "<!-- /project-search -->"


def version_tuple(v: str | None) -> tuple[int, int, int] | None:
    m = VERSION_RE.search(v or "")
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


def platform_key() -> str:
    machine = pyplatform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(machine, machine)
    system = {"linux": "linux", "darwin": "darwin", "windows": "win32"}.get(pyplatform.system().lower(), pyplatform.system().lower())
    return f"{system}-{arch}"


def verify_integrity(data: bytes, integrity: str) -> None:
    algo, _, want = integrity.partition("-")
    if algo not in ("sha512", "sha384", "sha256"):
        raise IntegrityError(f"unsupported integrity algorithm {algo!r}")
    got = base64.b64encode(hashlib.new(algo, data).digest()).decode("ascii")
    if got != want:
        raise IntegrityError("downloaded package does not match its pinned checksum")


def safe_extract(data: bytes, dest: Path) -> None:
    """Unpack an npm tarball (top folder ``package/``) into dest, refusing links and escapes."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf.getmembers():
            name = m.name.split("/", 1)[1] if "/" in m.name else ""
            if not name:
                continue
            target = (root / name).resolve()
            if not target.is_relative_to(root) or m.issym() or m.islnk() or m.isdev():
                raise IntegrityError(f"refusing archive entry {m.name!r}")
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(target, "wb") as f:
                shutil.copyfileobj(src, f)
            os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)


HELPER = Path(__file__).resolve().parent.parent / "bin" / "mesh-open-url"
MAX_SPOOL_URLS = 8
LOCAL_URL_RE = re.compile(r"\bhttps?://(?:localhost|127\.0\.0\.1):(\d{2,5})(/[^\s\"'<>]*)?")
OPENER_NAMES = ("xdg-open", "open", "sensible-browser", "www-browser", "x-www-browser")


class LoginSession:
    def __init__(self, proc: subprocess.Popen[bytes], cleanup, spool: Path | None = None, on_open=None, warning: str = "") -> None:
        self.id = new_id("l")
        self.proc = proc
        self.lines: list[str] = []
        self.urls: list[str] = []
        self.codes: list[str] = []
        self.opened: list[dict[str, Any]] = []
        self.warning = warning
        #: a device-code login (pages open in the user's own browser), and whether this
        #: browser-flow login may be restarted as one (set by the kernel)
        self.device = False
        self.can_device = False
        #: the local callback this login really uses (port -> exact path), learned once, from the
        #: redirect_uri of the CLI's own first accepted authorize URL
        self.callbacks: dict[int, str] = {}
        self.callback_learned = False
        self.spooled = 0
        self.started = time.time()
        self.cleanup = cleanup
        self.spool = spool
        self.on_open = on_open
        self._lock = threading.Lock()
        self._spool_thread = threading.Thread(target=self._watch_spool, daemon=True) if spool is not None else None
        if self._spool_thread is not None:
            self._spool_thread.start()
        threading.Thread(target=self._pump, daemon=True).start()

    def _watch_spool(self) -> None:
        """URLs the CLI asked its 'browser' to open (see bin/mesh-open-url)."""
        assert self.spool is not None
        pos = 0
        while True:
            done = self.proc.poll() is not None
            try:
                with open(self.spool, encoding="utf-8") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
            except FileNotFoundError:
                chunk = ""
            for line in chunk.splitlines():
                try:
                    url = str(json.loads(line).get("url") or "")
                except ValueError:
                    continue
                if not url:
                    continue
                self.spooled += 1
                if self.spooled > MAX_SPOOL_URLS:
                    if self.spooled == MAX_SPOOL_URLS + 1:
                        with self._lock:
                            self.lines.append(f"[Mesh] more than {MAX_SPOOL_URLS} pages requested; the rest are ignored")
                    continue
                if self.on_open is None:
                    continue
                try:
                    res = self.on_open(url, self)  # checks the URL; opens it in the environment browser if there is one
                except Exception as exc:  # refused: shown in the panel as an error, never as a button
                    res = {"url": "", "opened": False, "where": "refused", "error": str(exc)}
                with self._lock:
                    # one cap for spooled and printed URLs together (they arrive on two threads)
                    if res.get("url") and res["url"] not in self.urls and len(self.urls) < MAX_SPOOL_URLS:
                        self.urls.append(res["url"])
                    self.opened.append(res)
            if done:
                return
            time.sleep(0.2)

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for raw in iter(self.proc.stdout.readline, b""):
            line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw.decode("utf-8", "replace")).rstrip()
            with self._lock:
                self.lines = (self.lines + [line])[-200:]
                for u in URL_RE.findall(line):
                    u = u.rstrip(").,;:]")
                    if u:
                        self._offer(u)
                for c in CODE_RE.findall(line):
                    if c not in self.codes:
                        self.codes.append(c)
        self.proc.wait()
        if self._spool_thread is not None:
            self._spool_thread.join(timeout=5)  # read the last URLs before the folder goes
        try:
            self.cleanup()
        except Exception:
            pass

    def _offer(self, url: str) -> None:
        """A URL printed by the CLI (device-code page): offered as a button only once it
        passes the same check as spooled ones. Called with the lock held."""
        if self.on_open is None or len(self.urls) >= MAX_SPOOL_URLS:
            return
        checker = getattr(self.on_open, "check", None)
        if checker is None:
            return
        try:
            ok = checker(url, self)
        except Exception:
            return
        if ok not in self.urls:
            self.urls.append(ok)

    def process_tree(self) -> list[int]:
        """The login process and its descendants (the CLI may run under a prefix that forks)."""
        pids, seen = [self.proc.pid], set()
        children: dict[int, list[int]] = {}
        for d in Path("/proc").glob("[0-9]*") if Path("/proc").is_dir() else []:
            try:
                ppid = int((d / "stat").read_text().rsplit(")", 1)[1].split()[1])
                children.setdefault(ppid, []).append(int(d.name))
            except (OSError, ValueError, IndexError):
                continue
        out = []
        while pids:
            p = pids.pop()
            if p in seen:
                continue
            seen.add(p)
            out.append(p)
            pids += children.get(p, [])
        return out

    def listening(self, port: int) -> bool | None:
        """Does a process of this login's own tree hold a socket listening on loopback
        ``port``? /proc/<pid>/net/tcp* lists the whole network namespace, so each LISTEN row's
        socket inode must be one of the tree's own open sockets (/proc/<pid>/fd). Processes
        whose fds cannot be read (a root-owned ``sudo``/``ip netns exec`` hop) are skipped.
        None when no process of the tree can be read (or there are no TCP tables): nothing
        can be verified, and the caller refuses. There is no namespace-wide fallback: the
        root hop sits in the host namespace, whose table lists every host listener."""
        import os

        if not Path("/proc/self/net/tcp").exists():
            return None
        inodes: set[str] = set()
        readable = 0
        tree = self.process_tree()
        for pid in tree:
            try:
                fds = os.listdir(f"/proc/{pid}/fd")
            except OSError:
                continue  # another user's process of the tree: skipped, not a reason to give up
            readable += 1
            for fd in fds:
                try:
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:["):
                    inodes.add(link[8:-1])
        want = f"{port:04X}"
        loop4 = ("0100007F", "00000000")
        if not readable:
            return None
        tables = 0
        for pid in tree:
            for name in ("tcp", "tcp6"):
                try:
                    rows = Path(f"/proc/{pid}/net/{name}").read_text().splitlines()[1:]
                except OSError:
                    continue
                tables += 1
                for row in rows:
                    cols = row.split()
                    if len(cols) > 9 and cols[3] == "0A":  # LISTEN
                        addr, _, p = cols[1].partition(":")
                        if p == want and (name == "tcp6" or addr in loop4) and cols[9] in inodes:
                            return True
        return False if tables else None

    def view(self) -> dict[str, Any]:
        with self._lock:
            rc = self.proc.poll()
            return {"session": self.id, "done": rc is not None, "exit_code": rc, "lines": list(self.lines[-60:]), "urls": list(self.urls),
                    "codes": list(self.codes), "opened": list(self.opened), "warning": self.warning,
                    "device": self.device, "can_device": self.can_device}


class CliManager:
    def __init__(self, state_dir: Path, specs: dict[str, Any], transport: Transport, real_home: Path | None = None) -> None:
        self.state = Path(state_dir)
        self.specs = specs
        self.transport = transport
        self.real_home = Path(real_home) if real_home else Path.home()
        self.private_root = self.state / "clis"
        self.homes_root = self.state / "homes"
        self._versions: dict[tuple[str, float], str | None] = {}
        self._logins: dict[str, LoginSession] = {}
        self._installs: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, threading.Event] = {}
        self._shared_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    # ---- specs ----
    def spec(self, name: str) -> dict[str, Any]:
        s = self.specs.get(name)
        if not s:
            raise NotFound(f"unknown CLI {name!r}")
        return s

    def name_for_adapter(self, adapter_id: str) -> str | None:
        return next((n for n, s in self.specs.items() if s.get("adapter") == adapter_id), None)

    # ---- detection ----
    def _expand(self, p: str) -> Path:
        return self.real_home / p[2:] if p.startswith("~/") else Path(p)

    def _version(self, argv: list[str], path: Path) -> str | None:
        try:
            key = (str(path), path.stat().st_mtime)
        except OSError:
            return None
        if key in self._versions:
            return self._versions[key]
        v = None
        try:
            env = child_env({"HOME": str(self.state / "probe-home"), "NO_COLOR": "1"})
            (self.state / "probe-home").mkdir(parents=True, exist_ok=True)
            r = subprocess.run(argv, capture_output=True, timeout=20, env=env, stdin=subprocess.DEVNULL)
            m = VERSION_RE.search((r.stdout or b"").decode("utf-8", "replace") + (r.stderr or b"").decode("utf-8", "replace"))
            v = m.group(0) if m else None
        except (OSError, subprocess.TimeoutExpired):
            v = None
        self._versions[key] = v
        return v

    def _private_installs(self, name: str) -> list[dict[str, Any]]:
        rec = read_json(self.private_root / name / "installed.json", {}) or {}
        out = []
        for ver, info in sorted((rec.get("versions") or {}).items()):
            entry = self.private_root / name / ver / info["entry"]
            if entry.is_file():
                out.append({"path": str(entry), "node": bool(info.get("node")), "source": "private", "version": ver, "managed": True})
        return out

    def detect(self, name: str) -> list[dict[str, Any]]:
        s = self.spec(name)
        found: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add(path: Path, source: str, node: bool = False, plugin: str = "") -> None:
            try:
                real = str(path.resolve())
            except OSError:
                return
            if real in seen or not path.is_file() or not os.access(path, os.X_OK if not node else os.R_OK):
                return
            seen.add(real)
            argv = (["node", str(path)] if node else [str(path)]) + list(s.get("version_args") or ["--version"])
            found.append({"path": str(path), "node": node, "source": source, "plugin": plugin, "version": self._version(argv, path), "managed": False})

        for src in s.get("sources") or []:
            kind = src.get("kind")
            if kind == "desktop_app":
                add(self._expand(src["path"]), "desktop_app", plugin=src.get("plugin", ""))
            elif kind == "path":
                w = shutil.which(s["binary"])
                if w:
                    add(Path(w), "system")
            elif kind == "file":
                add(self._expand(src["path"]), "user")
            elif kind == "npm_global" and shutil.which("node"):
                add(self._expand(src["path"]), "npm", node=True)
        for p in self._private_installs(name):
            if p["path"] not in seen:
                found.append(p)
        lo = version_tuple(s.get("min_version"))
        for f in found:
            vt = version_tuple(f.get("version"))
            f["meets_minimum"] = bool(vt and (lo is None or vt >= lo)) if f.get("version") else False
        return found

    def overview(self) -> list[dict[str, Any]]:
        out = []
        for name, s in self.specs.items():
            installs = self.detect(name)
            best = self.pick(name, installs)
            priv = (s.get("private") or {}).get("platforms") or {}
            out.append({
                "name": name,
                "title": s.get("title", name),
                "adapter": s.get("adapter"),
                "min_version": s.get("min_version"),
                "installs": installs,
                "selected": best,
                "missing": not installs,
                "outdated": bool(installs) and not any(i["meets_minimum"] for i in installs),
                "private_version": (s.get("private") or {}).get("version"),
                "can_install_private": platform_key() in priv or "any" in priv,
                "market_plugin": s.get("market_plugin", ""),
                "modes": s.get("modes") or [],
                "default_mode": s.get("default_mode"),
                "terms_note": bool(s.get("terms_note")),
                "headless": s.get("adapter") is not None,
                "install": self._installs.get(name),
            })
        return out

    @staticmethod
    def pick(name: str, installs: list[dict[str, Any]]) -> dict[str, Any] | None:
        good = [i for i in installs if i.get("meets_minimum")]
        if good:
            shared = [i for i in good if not i.get("managed")]
            return (shared or good)[0]
        return installs[0] if installs else None

    def argv_for(self, name: str, cred: Credential) -> list[str]:
        override = str((cred.extra or {}).get("bin") or "")
        if override:
            return [override]
        best = self.pick(name, self.detect(name))
        if best is None:
            s = self.spec(name)
            hint = f"install the {s['market_plugin']} plugin from the market" if s.get("market_plugin") else "install Mesh's private copy in the panel"
            raise NotSupported(f"{s.get('title', name)} is not installed; {hint}")
        return ["node", best["path"]] if best.get("node") else [best["path"]]

    # ---- private install ----
    def _download(self, name: str, tb: dict[str, Any], cancel: threading.Event | None) -> bytes:
        """One pinned tarball: from its URL, else its mirrors, with progress for the panel
        and a stall timeout (a connection that sends nothing for 2 minutes is given up)."""
        prog = self._installs.setdefault(name, {})
        errors = []
        for url in [tb["url"]] + [str(m) for m in tb.get("mirrors") or []]:
            host = urlsplit(url).hostname or ""
            prog.update(phase="download", host=host, downloaded=0, total=int(tb.get("bytes") or 0))

            class Progress:
                keep_copy = True

                def head(self, status: int, headers: dict[str, str]) -> None:
                    try:
                        prog["total"] = int(headers.get("content-length") or prog.get("total") or 0)
                    except ValueError:
                        pass

                def write(self, data: bytes) -> None:
                    prog["downloaded"] = prog.get("downloaded", 0) + len(data)

                def end(self) -> None:
                    pass

            try:
                r = self.transport.request(HttpRequest("GET", url, {"Accept": "application/octet-stream"}, None, 120.0,
                                                       max_bytes=1024 * 1024 * 1024, sink=Progress()), None, cancel)
                if not r.ok:
                    raise IntegrityError(f"HTTP {r.status}")
                prog.update(phase="verify", downloaded=len(r.body))
                verify_integrity(r.body, tb["integrity"])
                return r.body
            except Cancelled:
                raise
            except MeshError as exc:
                if cancel is not None and cancel.is_set():
                    raise Cancelled("installation cancelled") from None
                errors.append(f"{host}: {exc}")
        raise IntegrityError("download failed: " + "; ".join(errors))

    def install_private(self, name: str, cancel: threading.Event | None = None) -> dict[str, Any]:
        s = self.spec(name)
        priv = s.get("private") or {}
        plat = (priv.get("platforms") or {}).get(platform_key()) or (priv.get("platforms") or {}).get("any")
        if not plat:
            raise NotSupported(f"no private build of {name} for {platform_key()}")
        if plat.get("node") and not shutil.which("node"):
            raise NotSupported(f"{name} needs node, which is not installed")
        ver = priv["version"]
        final = self.private_root / name / ver
        stage = self.private_root / name / f".{ver}.{new_id()}"
        try:
            for tb in plat["tarballs"]:
                body = self._download(name, tb, cancel)
                self._installs.setdefault(name, {})["phase"] = "extract"
                safe_extract(body, stage / tb["dir"])
            entry = stage / plat["entry"]
            if not entry.is_file():
                raise IntegrityError(f"package has no {plat['entry']}")
            os.chmod(entry, 0o755)
            if final.exists():
                shutil.rmtree(final)
            stage.rename(final)
        finally:
            if stage.exists():
                shutil.rmtree(stage, ignore_errors=True)
        rec = read_json(self.private_root / name / "installed.json", {}) or {}
        rec.setdefault("versions", {})[ver] = {"entry": plat["entry"], "node": bool(plat.get("node")), "installed_at": time.time()}
        write_json(self.private_root / name / "installed.json", rec)
        self._versions.clear()
        return {"ok": True, "name": name, "version": ver, "path": str(final / plat["entry"])}

    def install_async(self, name: str) -> dict[str, Any]:
        with self._lock:
            cur = self._installs.get(name)
            if cur and cur.get("state") == "running":
                return cur
            self._installs[name] = {"state": "running", "started": time.time(), "phase": "download", "downloaded": 0, "total": 0}
            self._cancels[name] = cancel = threading.Event()

        def run() -> None:
            try:
                res = self.install_private(name, cancel)
                self._installs[name] = {"state": "done", **res}
            except Cancelled:
                self._installs[name] = {"state": "cancelled"}
            except Exception as exc:  # reported to the panel
                self._installs[name] = {"state": "failed", "error": str(exc)}

        threading.Thread(target=run, daemon=True).start()
        return self._installs[name]

    def install_cancel(self, name: str) -> dict[str, Any]:
        ev = self._cancels.get(name)
        if ev is not None:
            ev.set()
        return {"ok": True}

    def remove_private(self, name: str, version: str) -> dict[str, Any]:
        rec = read_json(self.private_root / name / "installed.json", {}) or {}
        if version not in (rec.get("versions") or {}):
            raise InvalidRequest("only copies Mesh installed itself can be removed")
        shutil.rmtree(self.private_root / name / version, ignore_errors=True)
        rec["versions"].pop(version)
        write_json(self.private_root / name / "installed.json", rec)
        return {"ok": True}

    # ---- the tool's own sign-in (shared login, by the user's decision of 2026-12-01) ----
    @staticmethod
    def shares_login(cred: Credential) -> bool:
        """An account that uses the command-line tool's existing sign-in in the real HOME
        instead of a Mesh-owned one. Mesh never reads or copies that sign-in: it only starts
        the tool with the user's own HOME, as a shell would."""
        return cred.kind == "subscription" and bool((cred.extra or {}).get("shared_login"))

    def shared_env(self, name: str) -> dict[str, str]:
        """The tool's own configuration: the real HOME, plus the tool's config variables
        (CODEX_HOME, CLAUDE_CONFIG_DIR, ...) only when the user's environment sets them."""
        s = self.spec(name)
        env = {"HOME": str(self.real_home)}
        for k in ((s.get("home") or {}).get("env") or {}):
            if os.environ.get(k):
                env[k] = os.environ[k]
        return env

    def existing_login(self, name: str, refresh: bool = False) -> dict[str, Any]:
        """Is the installed tool signed in on its own (real HOME)? Answered by its status
        command, or by its sign-in file existing; cached for a minute. Only whether: the
        sign-in itself is never read."""
        now = time.time()
        hit = None if refresh else self._shared_cache.get(name)
        if hit and now - hit[0] < 60:
            return hit[1]
        s = self.spec(name)
        login = s.get("login") or {}
        res: dict[str, Any] = {"supported": bool(login.get("shared")), "logged_in": False, "known": False}
        best = self.pick(name, self.detect(name)) if res["supported"] else None
        if best and best.get("meets_minimum"):
            files = [self._expand(f) for f in login.get("shared_files") or []]
            if login.get("status"):
                argv = (["node", best["path"]] if best.get("node") else [best["path"]]) + list(login["status"])
                env = child_env({**self.shared_env(name), "NO_COLOR": "1"})
                try:
                    r = subprocess.run(argv, env=env, cwd=str(self.real_home), capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
                    out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", (r.stdout + r.stderr).decode("utf-8", "replace")).lower()
                    res.update(known=True, logged_in=r.returncode == 0 and "not logged in" not in out and "not signed in" not in out)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            elif files:
                res.update(known=True, logged_in=any(f.is_file() and f.stat().st_size > 0 for f in files))
        self._shared_cache[name] = (now, res)
        return res

    # ---- per-credential HOME ----
    def home_of(self, cred: Credential) -> Path:
        return self.real_home if self.shares_login(cred) else self.homes_root / cred.id

    def prepare_home(self, name: str, cred: Credential, register_search: bool) -> dict[str, str]:
        s = self.spec(name)
        if self.shares_login(cred):
            # the tool runs exactly as in the user's shell: nothing is created, linked or
            # written in the user's own configuration (no search-tool registration either)
            return self.shared_env(name)
        home = self.home_of(cred)
        real = self.real_home.resolve()
        for prot in PROTECTED:
            pr = (real / prot).resolve()
            if home.resolve() == pr or pr in home.resolve().parents:
                raise InvalidRequest(f"credential HOMEs may not live under ~/{prot}")
        home.mkdir(parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        for d in (s.get("home") or {}).get("dirs") or []:
            (home / d).mkdir(parents=True, exist_ok=True)
        for rel in PASSTHROUGH:
            if any(rel == p or rel.startswith(p + "/") or p.startswith(rel + "/") for p in PROTECTED):
                continue  # never link the host's or the clients' own folders
            src, dst = self.real_home / rel, home / rel
            if src.exists() and not dst.exists() and not dst.is_symlink():
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.symlink_to(src)
        env = {"HOME": str(home)}
        for k, v in ((s.get("home") or {}).get("env") or {}).items():
            env[k] = v.replace("{home}", str(home))
        if register_search and s.get("search_client"):
            self.register_search(home, s["search_client"])
        return env

    def apply_settings(self, name: str, cred: Credential, spec: dict[str, Any], model: str) -> None:
        """Merge catalog-declared settings into the CLI's own settings file in the
        credential's HOME, e.g. Gemini's model so its background calls use the member's model.
        ``spec``: {"file": "~/.gemini/settings.json", "set": {"model.name": "{model}"}}."""
        if not spec or not spec.get("file") or self.shares_login(cred):
            return
        path = self._home_file(self.home_of(cred), spec["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        data = read_json(path, {}) or {}
        for dotted, value in (spec.get("set") or {}).items():
            node = data
            keys = str(dotted).split(".")
            for k in keys[:-1]:
                if not isinstance(node.get(k), dict):
                    node[k] = {}
                node = node[k]
            node[keys[-1]] = value.replace("{model}", model) if isinstance(value, str) else value
        write_json(path, data, private=True)

    def _home_file(self, home: Path, rel: str) -> Path:
        if not rel.startswith("~/"):
            raise InvalidRequest(f"bad client path {rel!r}")
        p = (home / rel[2:]).resolve()
        if not p.is_relative_to(home.resolve()):
            raise InvalidRequest(f"client path {rel!r} leaves the credential HOME")
        return p

    def relay_entry(self) -> dict[str, Any] | None:
        relay = self.real_home / ".local/share/mcp-relay/relay.py"
        if not relay.is_file():
            return None
        return {"command": "/usr/bin/python3", "args": [str(relay), str(self.real_home / ".config/mcp-relay/computer.json")]}

    def search_block(self) -> str:
        status = self.real_home / ".local/share/mcp-relay/search.status.json"
        return "\n".join([
            BLOCK_BEGIN,
            "## Searching shared project folders",
            "Shared project folders are on another computer and slow to read file by file. To search them, use the tools of the `computer` MCP server: `search_files` (file contents), `find_files` (names or path globs) and `search_excludes` (exclude rules). Do not use your own grep, glob or file search tools, or shell `grep -r`, `rg`, `find`, `fd`, `ag` or `git grep`, on those folders.",
            f"Use your own tools only when those tools are missing or answer that they are unavailable, or for folders that are not shared projects. Their current state, with the shared folders under `roots`, is in `{status}`.",
            BLOCK_END,
        ])

    def register_search(self, home: Path, spec: dict[str, Any]) -> bool:
        entry = self.relay_entry()
        if entry is None:
            return False
        cfg = spec["mcpConfig"]
        path = self._home_file(home, cfg["file"])
        path.parent.mkdir(parents=True, exist_ok=True)
        if cfg["format"] == "json":
            data = read_json(path, {}) or {}
            node = data
            for k in cfg["key"]:
                node = node.setdefault(k, {})
            if node.get("computer") != entry:
                node["computer"] = entry
                write_json(path, data, private=True)
        else:
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            header = f"[{cfg['table']}.computer]"
            if header not in text:
                body = f"{header}\ncommand = {json.dumps(entry['command'])}\nargs = {json.dumps(entry['args'])}\n"
                text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + body
                path.write_text(text, encoding="utf-8")
                os.chmod(path, 0o600)
        ipath = self._home_file(home, spec["route"]["instructions"])
        ipath.parent.mkdir(parents=True, exist_ok=True)
        text = ipath.read_text(encoding="utf-8") if ipath.exists() else ""
        b, e = text.find(BLOCK_BEGIN), text.find(BLOCK_END)
        if b >= 0 and e > b:
            text = text[:b].rstrip("\n") + ("\n\n" if text[:b].strip() else "") + text[e + len(BLOCK_END):].lstrip("\n")
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + self.search_block() + "\n"
        ipath.write_text(text, encoding="utf-8")
        return True

    # ---- official-client login ----
    def login_start(self, name: str, cred: Credential, register_search: bool, on_open=None, env_browser: bool = False,
                    warning: str = "") -> dict[str, Any]:
        """Run the CLI's own login in the credential's HOME (and netns). Its browser
        is replaced by bin/mesh-open-url, which only writes the URL to this
        session's spool; ``on_open`` decides what happens to it."""
        s = self.spec(name)
        login = s.get("login") or {}
        if self.shares_login(cred):
            raise InvalidRequest(f"this account uses {s.get('title', name)}'s own sign-in; sign in or out with the tool itself")
        if not login.get("argv"):
            raise NotSupported(f"{s.get('title', name)}: {login.get('interactive_note') or 'no login command'}")
        home = self.home_of(cred)
        env = child_env(self.prepare_home(name, cred, register_search))
        env["NO_COLOR"] = "1"
        ldir = home / ".mesh-login" / new_id("s")
        shim = ldir / "bin"
        shim.mkdir(parents=True, exist_ok=True)
        for n in OPENER_NAMES:
            link = shim / n
            if not link.exists():
                link.symlink_to(HELPER)
        spool = ldir / "open.spool"
        env.update(BROWSER=str(HELPER), MESH_OPEN_SPOOL=str(spool), PATH=f"{shim}:{env.get('PATH', '/usr/bin:/bin')}")
        args = login.get("argv_browser") if env_browser and login.get("argv_browser") else login["argv"]
        argv = self.argv_for(name, cred) + list(args)
        launch = self.transport.prepare_cli(cred, argv, env, str(home))
        proc = subprocess.Popen(launch.argv, env=launch.env, cwd=launch.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        def cleanup() -> None:
            launch.cleanup()
            shutil.rmtree(ldir, ignore_errors=True)

        sess = LoginSession(proc, cleanup, spool, on_open, warning)
        self._logins[sess.id] = sess
        return sess.view()

    def session_of(self, sid: str) -> LoginSession:
        sess = self._logins.get(sid)
        if sess is None:
            raise NotFound("login session not found")
        return sess

    def login_view(self, sid: str) -> dict[str, Any]:
        sess = self._logins.get(sid)
        if sess is None:
            raise NotFound("login session not found")
        return sess.view()

    def login_input(self, sid: str, text: str) -> dict[str, Any]:
        sess = self._logins.get(sid)
        if sess is None or sess.proc.stdin is None or sess.proc.poll() is not None:
            raise NotFound("login session is not running")
        sess.proc.stdin.write((text.rstrip("\n") + "\n").encode("utf-8"))
        sess.proc.stdin.flush()
        return sess.view()

    def login_cancel(self, sid: str) -> dict[str, Any]:
        sess = self._logins.get(sid)
        if sess and sess.proc.poll() is None:
            sess.proc.terminate()
        return {"ok": True}

    def login_status(self, name: str, cred: Credential) -> dict[str, Any]:
        s = self.spec(name)
        login = s.get("login") or {}
        status = login.get("status")
        if not status:
            files = login.get("shared_files") or []
            if files:
                home = self.home_of(cred)
                found = False
                for rel in files:
                    p = (home / rel[2:]) if str(rel).startswith("~/") else Path(str(rel))
                    try:
                        if p.is_file() and p.stat().st_size > 0:
                            found = True
                            break
                    except OSError:
                        continue
                return {"known": True, "logged_in": found, "output": "" if found else "not signed in"}
            return {"known": False}
        env = child_env(self.prepare_home(name, cred, False))
        launch = self.transport.prepare_cli(cred, self.argv_for(name, cred) + list(status), env, str(self.home_of(cred)))
        try:
            r = subprocess.run(launch.argv, env=launch.env, cwd=launch.cwd, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        finally:
            launch.cleanup()
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out).strip()
        low = out.lower()
        return {"known": True, "logged_in": r.returncode == 0 and "not logged in" not in low and "not signed in" not in low, "output": out[-400:]}

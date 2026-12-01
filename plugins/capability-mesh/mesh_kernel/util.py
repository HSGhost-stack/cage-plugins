"""
Small stdlib helpers shared by kernel modules: atomic JSON files, JSON paths,
value templates and redaction.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
try:  # pragma: no cover - Windows only
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

_FILE_LOCKS: dict[str, threading.RLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def now() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:16]}" if prefix else str(uuid.uuid4())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def file_lock(path: Path) -> threading.RLock:
    key = str(Path(path).resolve())
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = _FILE_LOCKS[key] = threading.RLock()
        return lock


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any, private: bool = False) -> None:
    """Atomic write (tmp + replace). ``private`` creates the file 0600 on POSIX."""
    raw = (json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False) + "\n").encode("utf-8")
    write_bytes_atomic(Path(path), raw, private=private)


#: POSIX with openat-style calls: files are created under an open directory descriptor
_DIR_FD = os.open in os.supports_dir_fd and os.replace in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def open_dir_chain(root: Path, rel: "Path | str" = "", create: bool = True) -> int:
    """A descriptor for ``root/rel``, walked one component at a time with O_NOFOLLOW (and
    created when missing), so no component below ``root`` can be a symlink, now or later:
    everything written under the descriptor stays in that directory. The caller closes it."""
    parts = [x for x in Path(rel).parts if x not in ("", ".")]
    if any(x == ".." or "/" in x or "\\" in x for x in parts):
        raise ValueError("a relative folder without '..' is required")
    root = Path(root)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(root), os.O_RDONLY | _DIRECTORY)
    try:
        for part in parts:
            try:
                nfd = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                nfd = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def store_stream(path: Path, chunks: Any, private: bool = False, dir_fd: int | None = None,
                 max_bytes: int | None = None, too_big: Any = None) -> os.stat_result:
    """Write ``chunks`` (bytes pieces) to ``path`` through a fresh temporary file and rename
    it into place. The temporary name is random and opened O_CREAT|O_EXCL|O_NOFOLLOW at
    0600, under ``dir_fd`` (or the parent opened without following a link), so a planted
    symlink is never followed; the rename replaces whatever sits at the name, never
    writing through it. Returns the fstat of the file written (its identity)."""
    import secrets as _secrets

    path = Path(path)
    name = path.name
    tmp = f".{name}.{_secrets.token_hex(8)}.part"
    if not _DIR_FD:  # no openat: a path-based fallback (still O_EXCL on a random name)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(tmp)
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | _NOFOLLOW, 0o600)
        try:
            st = _write_fd(fd, chunks, private, max_bytes, too_big)
            for attempt in range(5):
                try:
                    os.replace(tmp_path, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return st
    own = dir_fd is None
    if own:
        path.parent.mkdir(parents=True, exist_ok=True)
        dir_fd = os.open(str(path.parent), os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600, dir_fd=dir_fd)
        try:
            st = _write_fd(fd, chunks, private, max_bytes, too_big)
            os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass
        return st
    finally:
        if own:
            os.close(dir_fd)


def _write_fd(fd: int, chunks: Any, private: bool, max_bytes: int | None, too_big: Any) -> os.stat_result:
    total = 0
    with os.fdopen(fd, "wb") as f:
        for chunk in chunks:
            if not chunk:
                continue
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise too_big() if too_big else ValueError(f"more than {max_bytes} bytes")
            f.write(chunk)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
        if not private and hasattr(os, "fchmod"):
            os.fchmod(f.fileno(), 0o644)
        return os.fstat(f.fileno())


def write_bytes_atomic(path: Path, raw: bytes, private: bool = False, dir_fd: int | None = None) -> os.stat_result:
    """Write through a temporary file and rename it into place (see ``store_stream``).
    Returns the written file's own fstat (identity taken from the open file, not from the
    path afterwards)."""
    return store_stream(path, [raw], private=private, dir_fd=dir_fd)


class CrossProcessLock:
    """Exclusive lock on ``<path>.lock`` shared by every process using the state folder
    (flock on POSIX, a locked byte on Windows). Re-entrant within a thread."""

    _held = threading.local()

    def __init__(self, path: Path) -> None:
        self.path = Path(str(path) + ".lock")
        self.key = str(self.path.resolve()) if self.path.parent.exists() else str(self.path)

    def __enter__(self) -> "CrossProcessLock":
        depth = getattr(self._held, self.key, 0)
        if depth == 0:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._f = open(self.path, "a+b")
            if fcntl is not None:
                fcntl.flock(self._f.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:  # pragma: no cover
                self._f.seek(0)
                while True:
                    try:
                        msvcrt.locking(self._f.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
            CrossProcessLock._files = getattr(CrossProcessLock, "_files", {})
            CrossProcessLock._files[(threading.get_ident(), self.key)] = self._f
        setattr(self._held, self.key, depth + 1)
        return self

    def __exit__(self, *exc: Any) -> None:
        depth = getattr(self._held, self.key, 1) - 1
        setattr(self._held, self.key, depth)
        if depth == 0:
            f = CrossProcessLock._files.pop((threading.get_ident(), self.key))
            try:
                if fcntl is not None:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:  # pragma: no cover
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            finally:
                f.close()


class JsonStore:
    """A JSON document on disk. ``update`` is a read-modify-write under an in-process
    lock plus a cross-process file lock, finished by an atomic write-and-rename, so
    two plugin processes sharing the state folder never lose each other's writes."""

    def __init__(self, path: Path, default: Any, private: bool = False) -> None:
        self.path = Path(path)
        self._default = default
        self.private = private
        self.lock = file_lock(self.path)
        self.xlock = CrossProcessLock(self.path)

    def load(self) -> Any:
        with self.lock:
            data = read_json(self.path, None)
            if data is None:
                return json.loads(json.dumps(self._default))
            return data

    def save(self, data: Any) -> None:
        with self.lock, self.xlock:
            write_json(self.path, data, private=self.private)

    def update(self, fn) -> Any:
        with self.lock, self.xlock:
            data = self.load()
            result = fn(data)
            write_json(self.path, data, private=self.private)
            return result


# ---- JSON paths: "$.a.b[0].c" or "a.b.0.c" ----
_PATH_TOKEN = re.compile(r"\.?([^.\[\]]+)|\[(\d+)\]")


def _path_parts(path: str) -> list[str | int]:
    p = (path or "").strip()
    if p.startswith("$"):
        p = p[1:]
    parts: list[str | int] = []
    for m in _PATH_TOKEN.finditer(p):
        if m.group(2) is not None:
            parts.append(int(m.group(2)))
        else:
            tok = m.group(1)
            parts.append(int(tok) if tok.isdigit() else tok)
    return parts


_MISSING = object()


def jget(obj: Any, path: str, default: Any = None) -> Any:
    cur = obj
    for part in _path_parts(path):
        if isinstance(part, int) and isinstance(cur, list):
            if -len(cur) <= part < len(cur):
                cur = cur[part]
                continue
            return default
        if isinstance(cur, dict) and str(part) in cur:
            cur = cur[str(part)]
            continue
        return default
    return cur


# ---- value templates ----
_WHOLE = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_INLINE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def render_template(tpl: Any, ctx: dict[str, Any]) -> Any:
    """
    Render a JSON-ish template. A string that is exactly ``{{ path }}`` becomes the
    raw value (keeping its type); dict keys whose value renders to ``None`` are
    dropped, so optional inputs disappear instead of being sent as null.
    ``{{ a | default }}`` gives a literal JSON default.
    """
    if isinstance(tpl, str):
        m = _WHOLE.match(tpl)
        if m:
            return _lookup(m.group(1), ctx)

        def _sub(mm: re.Match[str]) -> str:
            v = _lookup(mm.group(1), ctx)
            return "" if v is None else str(v)

        return _INLINE.sub(_sub, tpl)
    if isinstance(tpl, list):
        out = [render_template(v, ctx) for v in tpl]
        return [v for v in out if v is not None]
    if isinstance(tpl, dict):
        out: dict[str, Any] = {}
        for k, v in tpl.items():
            rv = render_template(v, ctx)
            if rv is not None:
                out[k] = rv
        return out
    return tpl


def _lookup(expr: str, ctx: dict[str, Any]) -> Any:
    name, _, default = expr.partition("|")
    v = jget(ctx, name.strip(), _MISSING)
    if v is _MISSING or v is None:
        d = default.strip()
        if not d:
            return None
        try:
            return json.loads(d)
        except ValueError:
            return d
    return v


# ---- misc ----
def norm_key(k: Any) -> str:
    """Compare keys the way a vendor's parser might: compatibility-normalised, trimmed, lower-case."""
    import unicodedata

    return unicodedata.normalize("NFKC", str(k)).strip().lower()


def checked_url(url: str, hosts: list[str], local_ports: "set[int] | tuple[int, ...]" = ()) -> str:
    """A URL safe to hand to a browser or ``ui/openUrl``: https on port 443 to one of
    ``hosts``, or http://localhost|127.0.0.1 on one of ``local_ports``. Backslashes,
    whitespace, control characters, userinfo and other ports are refused, and the URL is
    rebuilt from its parsed parts so the browser sees the same host Python checked."""
    from urllib.parse import urlsplit, urlunsplit

    from .errors import InvalidRequest
    from .transport.standalone import host_matches

    u = str(url or "")
    if not u or len(u) > 8192 or any(c == "\\" or c.isspace() or not c.isprintable() or ord(c) < 32 or ord(c) == 127 for c in u):
        raise InvalidRequest("URL has backslashes, spaces, invisible or control characters")
    p = urlsplit(u)
    if "@" in p.netloc or "%" in p.netloc or not p.netloc.isascii() or p.username is not None or p.password is not None:
        raise InvalidRequest("URL may not carry a user name or password, or an encoded host")
    host = (p.hostname or "").lower()
    try:
        port = p.port
    except ValueError:
        raise InvalidRequest("URL has a bad port") from None
    if not host or not host.isascii() or host.endswith("."):
        raise InvalidRequest("URL has no plain host name")
    if p.scheme == "https":
        if port not in (None, 443):
            raise InvalidRequest("https sign-in pages must use the default port")
        if not host_matches(host, hosts, 443):
            raise InvalidRequest(f"{host!r} is not one of the allowed hosts {hosts}")
        netloc = host
    elif p.scheme == "http" and host in ("localhost", "127.0.0.1") and port is not None and port in set(local_ports):
        netloc = f"{host}:{port}"
    else:
        raise InvalidRequest("only https sign-in pages (or this sign-in's own local callback) can be opened")
    return urlunsplit((p.scheme, netloc, p.path or "/", p.query, p.fragment))


def console_url_ok(url: str) -> str:
    """A vendor key-management page: https on the default port to a public name (no IP,
    no localhost or single label, no user name). Returned rebuilt from its parts."""
    import ipaddress
    from urllib.parse import urlsplit

    from .errors import InvalidRequest

    host = (urlsplit(str(url or "")).hostname or "").lower()
    if not host or "." not in host or host.endswith((".localhost", ".local", ".internal", ".test")) or host == "localhost":
        raise InvalidRequest("console_url must point at a public host name")
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise InvalidRequest("console_url may not be an IP address")
    except ValueError:
        pass
    return checked_url(url, [host])


CHILD_ENV_ALLOW = ("PATH", "LANG", "LANGUAGE", "TERM", "TZ", "USER", "LOGNAME", "TMPDIR",
                   "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for any child process, built from an allow-list (never os.environ
    minus a few names): PATH, locale, terminal, timezone, the environment's proxy
    settings, plus what the caller sets (HOME and per-credential variables)."""
    env = {k: v for k, v in os.environ.items() if k in CHILD_ENV_ALLOW or k.startswith("LC_")}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update(extra or {})
    return env


def guess_mime(name: str, fallback: str = "application/octet-stream") -> str:
    ext = Path(name).suffix.lower()
    special = {
        ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json",
        ".obj": "model/obj",
        ".fbx": "application/octet-stream",
        ".usdz": "model/vnd.usdz+zip",
        ".stl": "model/stl",
        ".webp": "image/webp",
    }
    if ext in special:
        return special[ext]
    return mimetypes.guess_type(name)[0] or fallback


def ext_for_mime(mime: str) -> str:
    table = {
        "model/gltf-binary": ".glb",
        "model/gltf+json": ".gltf",
        "model/obj": ".obj",
        "model/vnd.usdz+zip": ".usdz",
        "model/stl": ".stl",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "audio/mpeg": ".mp3",
        "audio/wav": ".wav",
        "audio/x-wav": ".wav",
        "video/mp4": ".mp4",
    }
    m = (mime or "").split(";")[0].strip().lower()
    return table.get(m) or mimetypes.guess_extension(m) or ".bin"


def data_uri(path: Path) -> str:
    raw = Path(path).read_bytes()
    return f"data:{guess_mime(str(path))};base64,{base64.b64encode(raw).decode('ascii')}"


def redact(text: str, secrets: Iterable[str]) -> str:
    out = text or ""
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "[redacted]")
    return out


def deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


#: upper bounds for numbers that drive a cost estimate (larger values are refused)
MAX_OUT_TOKENS = 2_000_000.0
MAX_SECONDS = 24 * 3600.0
MAX_COUNT = 1000.0


def cost_number(v: Any, name: str, maximum: float) -> float:
    """The one check for every number a spend estimate uses (contract options, vendor
    params, gateway request bodies): finite, not negative and at most ``maximum``, else
    InvalidRequest (an over-limit value is refused, never clamped under the estimate)."""
    import math

    from .errors import InvalidRequest

    if isinstance(v, bool):
        raise InvalidRequest(f"{name} must be a number")
    try:
        f = float(v)
    except OverflowError:  # an integer too large for a float (e.g. 400 digits)
        raise InvalidRequest(f"{name} is too large (at most {maximum:g})") from None
    except (TypeError, ValueError):
        raise InvalidRequest(f"{name} must be a number") from None
    if not math.isfinite(f) or f < 0:
        raise InvalidRequest(f"{name} must be a finite number, not negative")
    if f > float(maximum):
        raise InvalidRequest(f"{name} is too large (at most {maximum:g})")
    return f


def finite_usd(v: Any) -> bool:
    """A money amount the spend guard can compare: a finite number, not negative."""
    import math

    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0

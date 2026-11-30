"""
Standalone secret storage: OS keyring when available, otherwise a local
encrypted file. Python stdlib only.

Backends (``AGENT_MESH_SECRET_BACKEND`` = auto | keyring | file | memory):

  * Windows  – Credential Manager through ``advapi32`` (ctypes).
  * macOS    – login keychain through ``security -i`` (commands are written to
               stdin, so the value never shows up in a process listing).
  * Linux    – libsecret through ``secret-tool`` (value on stdin).
  * file     – ``<state>/vault.json``; see ``EncryptedFileBackend``.

Values are never logged and never returned through the kernel API.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import shutil
import subprocess
import sys
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from ..errors import IntegrityError
from ..util import JsonStore, write_bytes_atomic

SERVICE = "agent-mesh"


class SecretBackend(ABC):
    name = "abstract"

    @abstractmethod
    def get(self, ref: str) -> str | None: ...

    @abstractmethod
    def put(self, ref: str, value: str) -> None: ...

    @abstractmethod
    def delete(self, ref: str) -> None: ...

    def available(self) -> bool:
        return True


class MemoryBackend(SecretBackend):
    name = "memory"

    def __init__(self) -> None:
        self._d: dict[str, str] = {}

    def get(self, ref: str) -> str | None:
        return self._d.get(ref)

    def put(self, ref: str, value: str) -> None:
        self._d[ref] = value

    def delete(self, ref: str) -> None:
        self._d.pop(ref, None)


# ---------------------------------------------------------------------------
# Encrypted file
# ---------------------------------------------------------------------------
class EncryptedFileBackend(SecretBackend):
    """
    Encrypt-then-MAC with stdlib primitives:

      master   = scrypt(passphrase, salt)  if AGENT_MESH_VAULT_PASSPHRASE is set
                 else 32 random bytes in <state>/vault.key (0600)
      enc_key  = HMAC-SHA256(master, "agent-mesh/enc/v1")
      mac_key  = HMAC-SHA256(master, "agent-mesh/mac/v1")
      stream   = HMAC-SHA256(enc_key, nonce || counter) blocks   (PRF in CTR mode)
      tag      = HMAC-SHA256(mac_key, "v1" || ref || nonce || ciphertext)

    With the key file the protection is against copies of vault.json alone
    (backups, sync folders, pasted logs). A passphrase protects against anyone
    who can read the state folder but not the process environment.
    """

    name = "file"

    def __init__(self, state_dir: Path, passphrase: str | None = None) -> None:
        self.path = Path(state_dir) / "vault.json"
        self.key_path = Path(state_dir) / "vault.key"
        self._store = JsonStore(self.path, {"v": 1, "kdf": None, "entries": {}}, private=True)
        self._passphrase = passphrase if passphrase is not None else os.environ.get("AGENT_MESH_VAULT_PASSPHRASE") or None
        self._lock = threading.Lock()
        self._keys: tuple[bytes, bytes] | None = None

    def _master(self) -> bytes:
        data = self._store.load()
        if self._passphrase:
            kdf = data.get("kdf")
            if not kdf or kdf.get("type") != "scrypt":
                kdf = {"type": "scrypt", "salt": base64.b64encode(pysecrets.token_bytes(16)).decode(), "n": 2**14, "r": 8, "p": 1}
                data["kdf"] = kdf
                self._store.save(data)
            return hashlib.scrypt(
                self._passphrase.encode("utf-8"),
                salt=base64.b64decode(kdf["salt"]),
                n=int(kdf["n"]),
                r=int(kdf["r"]),
                p=int(kdf["p"]),
                dklen=32,
            )
        if not self.key_path.exists():
            write_bytes_atomic(self.key_path, base64.b64encode(pysecrets.token_bytes(32)) + b"\n", private=True)
        return base64.b64decode(self.key_path.read_bytes().strip())

    def _derive(self) -> tuple[bytes, bytes]:
        with self._lock:
            if self._keys is None:
                m = self._master()
                self._keys = (
                    hmac.new(m, b"agent-mesh/enc/v1", hashlib.sha256).digest(),
                    hmac.new(m, b"agent-mesh/mac/v1", hashlib.sha256).digest(),
                )
            return self._keys

    @staticmethod
    def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
        out = bytearray()
        ctr = 0
        while len(out) < n:
            out += hmac.new(key, nonce + ctr.to_bytes(8, "big"), hashlib.sha256).digest()
            ctr += 1
        return bytes(out[:n])

    def _aad(self, ref: str, nonce: bytes, ct: bytes) -> bytes:
        """Length-prefixed MAC input: version, secret name, KDF parameters, nonce, ciphertext."""
        kdf = json.dumps(self._store.load().get("kdf"), sort_keys=True).encode()
        parts = [b"v2", ref.encode("utf-8"), kdf, nonce, ct]
        return b"".join(len(p).to_bytes(4, "big") + p for p in parts)

    def _seal(self, ref: str, value: str) -> dict[str, str]:
        enc, mac = self._derive()
        pt = value.encode("utf-8")
        nonce = pysecrets.token_bytes(16)
        ct = bytes(a ^ b for a, b in zip(pt, self._stream(enc, nonce, len(pt))))
        tag = hmac.new(mac, self._aad(ref, nonce, ct), hashlib.sha256).digest()
        b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
        return {"v": 2, "n": b64(nonce), "c": b64(ct), "t": b64(tag)}

    def _open(self, ref: str, rec: dict[str, Any]) -> tuple[str, bool]:
        """(value, needs_rewrite). v2 entries carry "v": 2; entries without it are either
        early v2 ones or v1 (MAC over "v1"||name||nonce||ciphertext, not length-prefixed)."""
        enc, mac = self._derive()
        nonce, ct, tag = (base64.b64decode(rec[k]) for k in ("n", "c", "t"))
        plain = lambda: bytes(a ^ b for a, b in zip(ct, self._stream(enc, nonce, len(ct)))).decode("utf-8")  # noqa: E731
        if hmac.compare_digest(hmac.new(mac, self._aad(ref, nonce, ct), hashlib.sha256).digest(), tag):
            return plain(), rec.get("v") != 2
        if rec.get("v") != 2:
            legacy = hmac.new(mac, b"v1" + ref.encode() + nonce + ct, hashlib.sha256).digest()
            if hmac.compare_digest(legacy, tag):
                return plain(), True
        raise IntegrityError(f"secret {ref!r} failed authentication (wrong key or tampered vault)")

    def get(self, ref: str) -> str | None:
        rec = (self._store.load().get("entries") or {}).get(ref)
        if not rec:
            return None
        value, old = self._open(ref, rec)
        if old:
            self.put(ref, value)  # rewritten in the current format on first successful open
        return value

    def put(self, ref: str, value: str) -> None:
        sealed = self._seal(ref, value)
        self._store.update(lambda d: d.setdefault("entries", {}).__setitem__(ref, sealed))

    def delete(self, ref: str) -> None:
        self._store.update(lambda d: d.setdefault("entries", {}).pop(ref, None))


# ---------------------------------------------------------------------------
# OS keyrings
# ---------------------------------------------------------------------------
class SecretToolBackend(SecretBackend):
    name = "libsecret"

    def __init__(self) -> None:
        self.bin = shutil.which("secret-tool")

    def available(self) -> bool:
        if not self.bin or not (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("XDG_RUNTIME_DIR")):
            return False
        try:
            r = subprocess.run([self.bin, "search", "service", SERVICE], capture_output=True, timeout=5)
            return r.returncode in (0, 1)
        except Exception:
            return False

    def get(self, ref: str) -> str | None:
        r = subprocess.run([self.bin, "lookup", "service", SERVICE, "account", ref], capture_output=True, timeout=10)
        if r.returncode != 0:
            return None
        return r.stdout.decode("utf-8")

    def put(self, ref: str, value: str) -> None:
        r = subprocess.run(
            [self.bin, "store", f"--label={SERVICE}:{ref}", "service", SERVICE, "account", ref],
            input=value.encode("utf-8"),
            capture_output=True,
            timeout=10,
        )
        if r.returncode != 0:
            raise RuntimeError("secret-tool store failed")

    def delete(self, ref: str) -> None:
        subprocess.run([self.bin, "clear", "service", SERVICE, "account", ref], capture_output=True, timeout=10)


class MacKeychainBackend(SecretBackend):
    name = "keychain"

    def available(self) -> bool:
        return sys.platform == "darwin" and bool(shutil.which("security"))

    @staticmethod
    def _q(s: str) -> str:
        if any(ord(c) < 32 or ord(c) == 127 for c in s):
            raise ValueError("keychain values and names cannot contain control characters or line breaks")
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _interactive(self, command: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["security", "-i"], input=(command + "\n").encode("utf-8"), capture_output=True, timeout=15)

    def get(self, ref: str) -> str | None:
        r = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", ref, "-w"], capture_output=True, timeout=10)
        if r.returncode != 0:
            return None
        return r.stdout.decode("utf-8").rstrip("\n")

    def put(self, ref: str, value: str) -> None:
        r = self._interactive(f"add-generic-password -U -s {self._q(SERVICE)} -a {self._q(ref)} -w {self._q(value)}")
        if r.returncode != 0:
            raise RuntimeError("keychain store failed")

    def delete(self, ref: str) -> None:
        subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", ref], capture_output=True, timeout=10)


class WindowsCredBackend(SecretBackend):
    name = "wincred"

    def available(self) -> bool:
        return os.name == "nt"

    def _api(self):  # pragma: no cover - Windows only
        import ctypes
        from ctypes import wintypes

        class CREDENTIAL(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_char)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        return ctypes, CREDENTIAL, adv

    def _target(self, ref: str) -> str:
        return f"{SERVICE}:{ref}"

    def get(self, ref: str) -> str | None:  # pragma: no cover - Windows only
        ctypes, CREDENTIAL, adv = self._api()
        p = ctypes.POINTER(CREDENTIAL)()
        if not adv.CredReadW(self._target(ref), 1, 0, ctypes.byref(p)):
            return None
        try:
            c = p.contents
            return ctypes.string_at(c.CredentialBlob, c.CredentialBlobSize).decode("utf-16-le")
        finally:
            adv.CredFree(p)

    def put(self, ref: str, value: str) -> None:  # pragma: no cover - Windows only
        ctypes, CREDENTIAL, adv = self._api()
        blob = value.encode("utf-16-le")
        buf = ctypes.create_string_buffer(blob, len(blob))
        cred = CREDENTIAL()
        cred.Type = 1  # CRED_TYPE_GENERIC
        cred.TargetName = self._target(ref)
        cred.CredentialBlobSize = len(blob)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))
        cred.Persist = 2  # CRED_PERSIST_LOCAL_MACHINE
        cred.UserName = SERVICE
        if not adv.CredWriteW(ctypes.byref(cred), 0):
            raise RuntimeError("CredWriteW failed")

    def delete(self, ref: str) -> None:  # pragma: no cover - Windows only
        _, _, adv = self._api()
        adv.CredDeleteW(self._target(ref), 1, 0)


def select_backend(state_dir: Path, preference: str | None = None) -> SecretBackend:
    pref = (preference or os.environ.get("AGENT_MESH_SECRET_BACKEND") or "auto").strip().lower()
    if pref == "memory":
        return MemoryBackend()
    if pref == "file":
        return EncryptedFileBackend(state_dir)
    for cls in (WindowsCredBackend, MacKeychainBackend, SecretToolBackend):
        try:
            b = cls()
            if b.available():
                return b
        except Exception:
            continue
    if pref == "keyring":
        raise RuntimeError("no OS keyring is available")
    return EncryptedFileBackend(state_dir)


def describe_backend(b: SecretBackend) -> dict[str, Any]:
    out: dict[str, Any] = {"backend": b.name}
    if isinstance(b, EncryptedFileBackend):
        out["passphrase"] = bool(b._passphrase)
    return out

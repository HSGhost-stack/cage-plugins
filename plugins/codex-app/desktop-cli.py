#!/usr/bin/python3 -I
"""Codex Desktop CLI entry point. Keep its stdio API and give a paired
phone a second, independent connection to the same local app-server.
No TCP listener. The bridge and server live for the desktop's lifetime.
"""
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import threading
import time

CLI = "/usr/lib/chatgpt/resources/codex"


def relay(connection):
    # Keep the desktop's own initialize, replies and notifications intact.
    from websockets.exceptions import ConnectionClosed
    finished = threading.Event()

    def write():
        try:
            with os.fdopen(os.dup(0), "rb") as stream:
                for line in stream:
                    connection.send(line.decode().rstrip("\r\n"))
        except ConnectionClosed:
            pass
        finally:
            finished.set()
            connection.close()

    threading.Thread(target=write, daemon=True).start()
    try:
        for message in connection:
            sys.stdout.buffer.write((message.encode() if isinstance(message, str) else message) + b"\n")
            sys.stdout.buffer.flush()
    except ConnectionClosed:
        if not finished.is_set():
            raise


def connect(path):
    from websockets.sync.client import unix_connect
    return unix_connect(str(path.resolve(strict=True)), "ws://localhost/rpc", open_timeout=2, close_timeout=1,
                        compression=None, max_size=128 << 20, ping_interval=None)


def prepare_socket_dir(directory):
    """Codex requires the socket parent to disallow group and other writes."""
    directory.mkdir(mode=0o700, exist_ok=True)
    if not directory.stat().st_mode & 0o022:
        return
    # Only tighten the account's standard directory. A custom CODEX_HOME
    # or a symlink may refer to a shared folder managed by somebody else.
    if directory != Path.home() / ".codex":
        raise PermissionError("Shared CODEX_HOME cannot host the desktop socket")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid():
            raise PermissionError("Codex directory is not owned by this account")
        os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o022)
        if os.fstat(fd).st_mode & 0o022:
            raise PermissionError("Codex directory remains writable by others")
    finally:
        os.close(fd)


def desktop(args, path):
    # Never replace an existing listener. Pass other CLI operations,
    # including sign-in and version probes, straight through.
    if "app-server" not in args or any(a.startswith(("--startup-oauth", "--startup-sign-out",
            "--print-startup-config", "--help", "--version")) for a in args):
        return
    args = list(args)
    if "--listen" in args:
        i = args.index("--listen")
        if args[i+1:i+2] != ["stdio://"]:
            return
        del args[i:i+2]
    args = [a for a in args if a not in ("--stdio", "--listen=stdio://")]
    if any(a.startswith("--listen") for a in args):
        return
    tail = args[args.index("app-server") + 1:]
    if tail and not tail[0].startswith("-"):
        return
    try:
        from websockets.exceptions import WebSocketException
        import websockets.sync.client
        prepare_socket_dir(path.parent)
        lock = path.with_suffix(".lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ImportError):
        return
    if path.exists() and not path.is_socket():
        return
    child = subprocess.Popen([CLI, *args, "--listen", "unix://" + str(path)], stdin=subprocess.DEVNULL)
    connection = None
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        for _ in range(100):
            if child.poll() is not None:
                return
            try:
                connection = connect(path)
                break
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.05)
            except (OSError, WebSocketException, TypeError, RuntimeError):
                return
        if connection is None:
            return
        # Once stdio has been consumed never replay requests into a new server.
        with connection:
            relay(connection)
        sys.exit(0)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(4)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


def main():
    args = sys.argv[1:]
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    path = home / "mobile.sock"
    if args == ["--phone-client"]:
        with connect(path) as connection:
            relay(connection)
        return
    os.environ.pop("CODEX_CLI_PATH", None)
    desktop(args, path)
    os.execv(CLI, [CLI, *args])


if __name__ == "__main__":
    main()

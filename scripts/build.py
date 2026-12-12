#!/usr/bin/env python3
"""Check every plugin, pack each into dist/, and write index.json.

Run it after adding or changing a plugin. With --check it changes nothing and
fails if index.json or dist/ would differ, which is what the pull request
check runs.
"""
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import sys
import tarfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
BASE = "https://raw.githubusercontent.com/HSGhost-stack/cage-plugins/main/"
FIELDS = {"name", "displayName", "version", "description", "engines", "kind", "platforms", "permissions",
          "categories", "activationEvents", "command", "icon", "contributes", "roles"}
TARGETS = {"darwin-arm64", "darwin-x64", "linux-arm64", "linux-x64", "win32-arm64", "win32-x64"}
ENGINE = re.compile(r"^(>=|\^)\d+\.\d+\.\d+$")
SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*$")
COMMON_SCHEMES = {"http", "https", "file", "ftp", "mailto", "data", "javascript", "blob", "about", "chrome", "ws", "wss", "claude", "tailscale"}
HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
PORT = re.compile(r"^(\*|\d{1,5})$")
PERMISSIONS = {"files", "commands", "screen", "input", "network"}
# The market's sections. The application shows only those it knows, so add
# here only after the application knows the new one.
CATEGORIES = ("desktop", "developer", "system", "network", "files", "productivity", "example")
# Applications before 0.2.0 read plugin.json strictly and refuse categories, so
# a plugin that declares engines and categories needs engines.cage of at least
# this. The releases below were published with a lower floor before the check
# existed; they are kept as they are, and their next version must raise it.
CATEGORIES_SINCE = (0, 2, 0)
CATEGORIES_LOW_FLOOR_RELEASES = {
    ("blender", "0.1.1"), ("browser", "0.1.1"), ("documents-to-markdown", "0.1.2"),
    ("excel-workbooks", "0.2.1"), ("freecad", "0.1.0"), ("knowledge-memory", "0.1.2"),
    ("linux-desktop", "0.1.2"), ("local-preview", "0.1.1"), ("powerpoint-slides", "0.2.1"),
    ("sqlite", "0.1.1"), ("web-fetch", "0.1.2"), ("word-documents", "0.2.1"),
}
PLATFORMS = {"darwin", "linux", "windows"}
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
VERSION = re.compile(r"^[0-9]+(\.[0-9]+){0,2}([-+.][0-9A-Za-z.-]+)?$")
# Tools describe only what they do, never where the model runs. Latin words
# are matched whole, as the application does.
RESERVED = ("cage", "guest", "vm", "virtual machine", "虚拟机", "客机")
MAX_BYTES = 20 * 1024 * 1024
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_FILES = 2000
MAX_ICON_BYTES = 256 * 1024
MAX_I18N_BYTES = 256 * 1024
OFFICIAL_AUTHORS = {"Lee-xeo", "HSGhost-stack"}
GITHUB_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
# The interface languages Cage offers, matching internal/uilocale/languages.json.
REQUIRED_LOCALES = (
    "zh-CN", "zh-TW", "ru", "ar", "fa", "ko", "es", "my",
    "be", "ps", "prs", "am", "so", "ti", "fr",
)
# Desktop applications: the vendor's own source, never a pinned version.
DESKTOP_APPS_SINCE = (0, 2, 1)
# Roles: a plugin can fill one of the application's fixed parts. Older
# applications reject roles, so engines.cage must name one that reads them.
ROLES_SINCE = (0, 2, 2)
# searchClient.mcpConfig.fallbackFiles, where other versions of the app keep
# the same file, is read from 0.2.9; older applications reject the field.
FALLBACK_FILES_SINCE = (0, 2, 9)
# cli.resume, the arguments that continue a folder's last conversation, is
# read from 0.2.12; older applications reject the field.
CLI_RESUME_SINCE = (0, 2, 12)
CLI_APPS_SINCE = (0, 2, 14)
CLI_PACKAGE = re.compile(r"(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*@(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
ROLES = {"search": "host", "accounts": "guest", "conversations": "guest"}
# What a plugin adds to the phone (contributes.conversations and
# contributes.mobileViews) is read from 0.2.13; older applications reject it.
MOBILE_SINCE = (0, 2, 13)
DEB_PACKAGE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,62}$")
APT_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,62}$")
FINGERPRINT = re.compile(r"^[0-9A-F]{40}$")
LOCALE_TAG = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
I18N_FIELDS = {"displayName", "description"}


def fail(message):
    sys.exit("error: " + message)


def inside(folder, name, suffixes):
    """Whether name is a path of a file inside the plugin with one of the suffixes."""
    path = pathlib.PurePosixPath(str(name))
    return (isinstance(name, str) and name and not path.is_absolute() and ".." not in path.parts and "\\" not in name
            and path.as_posix() == name and path.suffix.lower() in suffixes
            and (folder / name).is_file() and not (folder / name).is_symlink())


def only(where, value, allowed):
    if not isinstance(value, dict) or set(value) - allowed:
        fail(f"{where}: must be an object with fields drawn from {sorted(allowed)}")


NPM_PINNED = re.compile(r"^(@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*@\d+\.\d+\.\d+([-+][0-9A-Za-z.-]+)?$")
PYPI_PINNED = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?==\d+(\.\d+)*([-+.][0-9A-Za-z.]+)?$")
CUTOFF = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?$")


def command_ok(command):
    return isinstance(command, list) and command and all(isinstance(part, str) and part for part in command)


def fetched_ok(command):
    """A command that has npx or uv fetch a package names one exact version,
    so every start runs the same published files: npm and PyPI never change
    the files of a version once published. uv also takes --exclude-newer, so
    the packages it depends on resolve as they did on that day."""
    program = command[0]
    if program == "npx":
        packages = [part for part in command[1:] if not part.startswith("-")][:1]
        return "--yes" in command and bool(packages) and bool(NPM_PINNED.match(packages[0]))
    if program in ("uv", "uvx"):
        if program == "uv" and command[1:3] != ["run", "--no-project"]:
            return False
        pairs = list(zip(command, command[1:]))
        wanted = [value for flag, value in pairs if flag in ("--from", "--with")]
        cutoffs = [value for flag, value in pairs if flag == "--exclude-newer"]
        return (bool(wanted) and all(PYPI_PINNED.match(value) for value in wanted)
                and len(cutoffs) == 1 and bool(CUTOFF.match(cutoffs[0])))
    return program not in ("bunx", "pipx", "pnpx", "pnpm", "yarn", "npm", "pip", "pip3")


SOURCE_FIELDS = {"project", "version", "license", "url"}
LICENSE = re.compile(r"^[A-Za-z0-9.+-]+( (AND|OR|WITH) [A-Za-z0-9.+-]+)*$")


HEX64 = re.compile(r"^[0-9a-f]{64}$")
WHEEL_HOST = "https://files.pythonhosted.org/"


def check_wording(where, text):
    lowered = text.lower()
    words = set(re.split(r"[^a-z0-9\u0080-\U0010ffff]+", lowered))
    for word in RESERVED:
        if (word in lowered) if (" " in word or not word.isascii()) else (word in words):
            fail(f"{where} mentions {word!r}")


def check_tools_file(folder):
    """If a plugin ships tools.json, check that none of its tool descriptions leak reserved words."""
    path = folder / "tools.json"
    if not path.is_file():
        return
    raw = json.loads(path.read_text(encoding="utf-8"))
    tools = raw["tools"] if isinstance(raw, dict) and isinstance(raw.get("tools"), list) else raw
    if not isinstance(tools, list) or not tools:
        fail(f"{folder.name}: tools.json must contain a non-empty list of tools")
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
            fail(f"{folder.name}: tools.json has an invalid tool entry")
        parts = [tool.get("name", ""), tool.get("title", ""), tool.get("description", "")]
        if isinstance(tool.get("annotations"), dict):
            parts.append(str(tool["annotations"].get("title", "")))
        for key in ("inputSchema", "outputSchema"):
            if tool.get(key) is not None:
                parts.append(json.dumps(tool[key], ensure_ascii=False))
        check_wording(f"{folder.name}: tools.json tool {tool['name']}", " ".join(parts))


VIEW_TEXT = (".html", ".htm", ".js", ".mjs", ".cjs", ".css", ".json", ".txt", ".svg", ".md", ".xml")


def check_view_files(folder, data):
    """What a plugin page shows is shown to people too: its files carry no reserved words."""
    pages = data.get("contributes", {}).get("views", []) + data.get("contributes", {}).get("mobileViews", [])
    entries = [v["entry"] for v in pages if v.get("entry")]
    roots = {pathlib.PurePosixPath(e).parent.as_posix() for e in entries}
    # a plugin ships as files: a symlink could pull in anything from outside it
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        for name in dirnames + filenames:
            if os.path.islink(os.path.join(dirpath, name)):
                fail(f"{folder.name}: {os.path.relpath(os.path.join(dirpath, name), folder)} is a symlink; plugins ship plain files")
    for root in sorted(roots):
        base = folder / root
        if not base.is_dir():
            continue
        # every file under the page's folder at any depth, a page at the plugin root included
        files = sorted(base.rglob("*"))
        for path in files:
            if root in ("", ".") and path.parent == folder and path.name in ("plugin.json", "i18n.json", "tools.json", "extension.json"):
                continue  # the plugin's own manifest and translations are checked on their own
            if path.is_file() and path.suffix.lower() in VIEW_TEXT:
                check_wording(f"{folder.name}: {path.relative_to(folder).as_posix()}", path.read_text(encoding="utf-8", errors="replace"))


def check_launch(folder, data):
    """Check a launcher-backed plugin's launch.json, launcher.py, lock file and tools.json."""
    path = folder / "launch.json"
    if not path.is_file():
        return None
    config = json.loads(path.read_text(encoding="utf-8"))
    only(f"{folder.name}: launch.json", config, {"name", "version", "server", "python", "env", "requires", "dataDirs", "toolPrefix"})
    if "toolPrefix" in config and not re.match(r"^[a-z][a-z0-9_]*_$", str(config["toolPrefix"])):
        fail(f"{folder.name}: launch.json toolPrefix must be lowercase letters, digits and underscores ending with _")
    if config.get("name") != data["name"] or config.get("version") != data["version"]:
        fail(f"{folder.name}: launch.json name and version must match plugin.json")
    launcher = folder / "launcher.py"
    canonical = ROOT / "scripts" / "launcher.py"
    if not launcher.is_file() or launcher.read_bytes() != canonical.read_bytes():
        fail(f"{folder.name}: launcher.py must match scripts/launcher.py")
    if not (folder / "tools.json").is_file():
        fail(f"{folder.name}: launch.json requires tools.json")
    server = config.get("server")
    if not isinstance(server, dict):
        fail(f"{folder.name}: launch.json server must be an object")
    if "entry" in server:
        only(f"{folder.name}: launch.json server", server, {"entry", "args"})
        if not isinstance(server["entry"], str) or ":" not in server["entry"]:
            fail(f"{folder.name}: launch.json server.entry must look like module:attr")
        if "args" in server and not (isinstance(server["args"], list) and all(isinstance(x, str) for x in server["args"])):
            fail(f"{folder.name}: launch.json server.args must be a list of strings")
        python = config.get("python")
        if not isinstance(python, dict):
            fail(f"{folder.name}: launch.json server.entry requires a python lock section")
        only(f"{folder.name}: launch.json python", python, {"requires", "pythons", "resolvedBefore", "lock"})
        reqs = python.get("requires")
        if not isinstance(reqs, list) or not reqs or not all(isinstance(r, str) and PYPI_PINNED.match(r) for r in reqs):
            fail(f"{folder.name}: launch.json python.requires must pin exact package==version entries")
        if "resolvedBefore" in python and not CUTOFF.match(str(python["resolvedBefore"])):
            fail(f"{folder.name}: launch.json python.resolvedBefore must be an ISO date")
        lock_name = python.get("lock")
        if not inside(folder, lock_name, (".json",)):
            fail(f"{folder.name}: launch.json python.lock must point to a JSON file inside the plugin")
        lock = json.loads((folder / lock_name).read_text(encoding="utf-8"))
        if lock.get("requires") != reqs:
            fail(f"{folder.name}: {lock_name} requires does not match launch.json python.requires")
        envs = lock.get("environments")
        if not isinstance(envs, dict) or not envs:
            fail(f"{folder.name}: {lock_name} environments must be a non-empty object")
        for env_key, items in envs.items():
            if not isinstance(items, list) or not items:
                fail(f"{folder.name}: {lock_name} environment {env_key} must be a non-empty list")
            for item in items:
                url = str(item.get("url", ""))
                if not url.startswith(WHEEL_HOST) or not str(item.get("file", "")).endswith(".whl"):
                    fail(f"{folder.name}: {lock_name} {env_key}: wheel must come from {WHEEL_HOST}")
                if not isinstance(item.get("size"), int) or item["size"] <= 0 or not HEX64.match(str(item.get("sha256", ""))):
                    fail(f"{folder.name}: {lock_name} {env_key}: wheel {item.get('file')!r} needs size and sha256")
    elif "command" in server:
        only(f"{folder.name}: launch.json server", server, {"command"})
        if not command_ok(server["command"]) or not fetched_ok(server["command"]):
            fail(f"{folder.name}: launch.json server.command is invalid or fetches an unpinned package")
        if server["command"][0] == "node" and (folder / "package.json").is_file():
            if not (folder / "package-lock.json").is_file() or not (folder / "node_modules").is_dir():
                fail(f"{folder.name}: a Node.js launcher plugin must include package-lock.json and vendored node_modules")
    else:
        fail(f"{folder.name}: launch.json server needs entry or command")
    return config


def runtime_of(folder, data, launch_config):
    """The runtime program a plugin needs, for the market's index."""
    if launch_config:
        if "python" in launch_config:
            return "python3"
        program = launch_config["server"]["command"][0]
    else:
        servers = data.get("contributes", {}).get("mcpServers", [])
        command = servers[0]["command"] if servers else data.get("command", [])
        if not command:
            return "node" if any(app.get("npm") for app in data.get("contributes", {}).get("cliApps", [])) else ""
        program = command[0]
    base = pathlib.PurePosixPath(program.replace("\\", "/")).name.lower()
    if base in ("powershell.exe", "powershell", "pwsh"):
        return "powershell"
    if base in ("uv", "uvx"):
        return "uv"
    if base == "npx":
        return "npx"
    if base == "node":
        return "node"
    if base in ("python3", "python"):
        return "python3"
    return ""


def source(folder):
    """The open-source project a plugin builds on, from its source.json. It
    stays out of plugin.json, which older applications read strictly."""
    path = folder / "source.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    only(f"{folder.name}: source.json", data, SOURCE_FIELDS)
    plain = lambda text, limit: isinstance(text, str) and len(text) <= limit and not re.search(r"[\x00-\x1f\x7f]", text)
    if not plain(data.get("project"), 100) or not data["project"].strip():
        fail(f"{folder.name}: source.json needs a project")
    if not plain(data.get("version", ""), 40) or not LICENSE.match(str(data.get("license", "MIT"))):
        fail(f"{folder.name}: source.json version must be short and license an SPDX expression")
    if "url" in data and not (plain(data["url"], 300) and re.match(r"^https://[a-z0-9.-]+\.[a-z]{2,}(/[^\s]*)?$", data["url"])):
        fail(f"{folder.name}: source.json url must be https")
    if data.get("license") and not (folder / "LICENSE").is_file():
        fail(f"{folder.name}: a plugin built on another project keeps that project's LICENSE beside it")
    return data


def load_authors(plugin_names):
    """Plugin attribution from authors.json: either an official maintainer or
    the contributor's GitHub username. Kept out of plugin.json so older apps
    read manifests strictly and contributors cannot self-declare official."""
    path = ROOT / "authors.json"
    if not path.is_file() or path.is_symlink():
        fail("authors.json is missing at the repository root")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        fail("authors.json must be an object mapping plugin name to GitHub username")
    missing = sorted(set(plugin_names) - set(data))
    if missing:
        fail(f"authors.json is missing entries for: {', '.join(missing)}")
    extra = sorted(set(data) - set(plugin_names))
    if extra:
        fail(f"authors.json lists unknown plugins: {', '.join(extra)}")
    out = {}
    for name, login in data.items():
        if not isinstance(login, str) or not GITHUB_LOGIN.match(login):
            fail(f"authors.json {name}: author must be a valid GitHub username")
        entry = {"name": login}
        if login in OFFICIAL_AUTHORS:
            entry["official"] = True
        out[name] = entry
    return out


def load_i18n(folder, target_name):
    """Localized displayName and description from i18n.json inside the plugin.
    Kept out of plugin.json so older apps read manifests strictly; packed into
    each archive and published in index.json so Cage displays the plugin in its
    active interface language."""
    path = folder / "i18n.json"
    if not path.is_file() or path.is_symlink():
        fail(f"{folder.name}: i18n.json is missing; provide translations for all {len(REQUIRED_LOCALES)} Cage languages")
    if path.stat().st_size > MAX_I18N_BYTES:
        fail(f"{folder.name}: i18n.json is over {MAX_I18N_BYTES // 1024} KB")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        fail(f"{folder.name}: i18n.json must be an object keyed by language code")
    missing = [code for code in REQUIRED_LOCALES if code not in data]
    if missing:
        fail(f"{folder.name}: i18n.json is missing required Cage locales: {', '.join(missing)}")
    plain = lambda text, limit: isinstance(text, str) and bool(text.strip()) and len(text) <= limit and not re.search(r"[\x00-\x1f\x7f]", text)
    normalized = {}
    for code, entry in data.items():
        if not isinstance(code, str) or not LOCALE_TAG.match(code):
            fail(f"{folder.name}: i18n.json has invalid language code {code!r}")
        only(f"{folder.name}: i18n.json[{code}]", entry, I18N_FIELDS)
        if not plain(entry.get("description"), 600):
            fail(f"{folder.name}: i18n.json[{code}].description must be non-empty plain text (<= 600 chars)")
        item = {}
        if "displayName" in entry:
            if not plain(entry["displayName"], 80):
                fail(f"{folder.name}: i18n.json[{code}].displayName must be non-empty plain text (<= 80 chars)")
            item["displayName"] = entry["displayName"].strip()
        item["description"] = entry["description"].strip()
        check_wording(f"{folder.name}: i18n.json[{code}]", json.dumps(item, ensure_ascii=False))
        normalized[code] = item
    if target_name:
        base = ROOT / "plugins" / folder.name / "i18n.json"
        if base.is_file() and base.read_bytes() != path.read_bytes():
            fail(f"targets/{target_name}/{folder.name}: i18n.json must match plugins/{folder.name}/i18n.json")
    return normalized


def open_url_ok(pattern):
    scheme, found, rest = str(pattern).partition("://")
    authority, slash, route = rest.partition("/")
    if not found or not slash or re.search(r"[\s?#@\\]", pattern):
        return False
    host, colon, port = authority.partition(":")
    if colon and not PORT.match(port):
        return False
    if scheme == "https":
        if not HOST.match(host):
            return False
    elif scheme != "http" or host not in ("127.0.0.1", "localhost"):
        return False
    return "*" not in route.removesuffix("*")


SETTING_TYPES = {"string", "secret", "boolean", "choice"}
SETTING_ENV = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
RESERVED_ENV = {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "LC_ALL", "TZ"}
SETTING_VALUE_LIMIT = 8192


def valid_setting_value(value):
    return isinstance(value, str) and len(value.encode("utf-8")) <= SETTING_VALUE_LIMIT and not re.search(r"[\x00\r\n]", value)


def contributes(folder, data):
    """Check the second manifest format: what the plugin adds."""
    name, c = folder.name, data["contributes"]
    only(f"{name}: contributes", c, {"mcpServers", "views", "uriHandlers", "settings", "desktopApps", "accounts", "platform",
                                     "conversations", "mobileViews", "cliApps"})
    if "command" in data:
        fail(f"{name}: command belongs in contributes.mcpServers")
    engines = data.get("engines")
    if not isinstance(engines, dict) or set(engines) != {"cage"} or not ENGINE.match(str(engines["cage"])):
        fail(f"{name}: engines.cage must be >=X.Y.Z or ^X.Y.Z")
    floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", engines["cage"]).split("."))
    if (data.get("categories") and floor < CATEGORIES_SINCE
            and (data["name"], data["version"]) not in CATEGORIES_LOW_FLOOR_RELEASES):
        fail(f"{name}: categories need engines.cage of at least {'.'.join(map(str, CATEGORIES_SINCE))}; "
             "older applications refuse the field")
    if data.get("kind") not in ("host", "guest"):
        fail(f"{name}: kind must be host or guest")
    if data["kind"] == "guest" and data.get("platforms"):
        fail(f"{name}: platforms is for host plugins")
    servers, views, schemes = [], [], []
    for server in c.get("mcpServers", []):
        only(f"{name}: mcpServers", server, {"id", "command"})
        if not NAME.match(str(server.get("id", ""))) or server["id"] in servers or not command_ok(server.get("command")):
            fail(f"{name}: mcpServers needs a unique id and a command")
        if not fetched_ok(server["command"]):
            fail(f"{name}: mcpServers {server['id']}: a package fetched at start must name one exact version "
                 "(npx --yes pkg@1.2.3, or uv with --from/--with pkg==1.2.3 and --exclude-newer)")
        servers.append(server["id"])
    for view in c.get("views", []):
        only(f"{name}: views", view, {"id", "title", "icon", "entry", "server", "openUrls", "presentation", "width", "height"})
        if not NAME.match(str(view.get("id", ""))) or view["id"] in views:
            fail(f"{name}: views needs a unique id")
        if not isinstance(view.get("title"), str) or not 0 < len(view["title"]) <= 80:
            fail(f"{name}: view {view['id']} needs a title")
        if not inside(folder, view.get("entry"), (".html",)):
            fail(f"{name}: view {view['id']}: entry must be an HTML file inside the plugin")
        if "icon" in view and not inside(folder, view["icon"], (".png", ".svg")):
            fail(f"{name}: view {view['id']}: icon must be a PNG or SVG file inside the plugin")
        if "server" in view and view["server"] not in servers:
            fail(f"{name}: view {view['id']}: server is not one of mcpServers")
        presentation = view.get("presentation")
        if presentation is not None and presentation not in ("page", "floating"):
            fail(f"{name}: view {view['id']}: presentation must be 'page' or 'floating'")
        for dim, lo, hi in (("width", 220, 720), ("height", 100, 720)):
            if dim in view:
                if presentation != "floating":
                    fail(f"{name}: view {view['id']}: {dim} is only allowed when presentation is 'floating'")
                if not isinstance(view[dim], int) or isinstance(view[dim], bool) or not (lo <= view[dim] <= hi):
                    fail(f"{name}: view {view['id']}: {dim} must be an integer between {lo} and {hi}")
        if any(k in view for k in ("presentation", "width", "height")):
            m = re.match(r"^(?:>=|\^)(\d+)\.(\d+)\.(\d+)$", str(engines["cage"]))
            if not m or tuple(int(p) for p in m.groups()) < (0, 2, 1):
                fail(f"{name}: view {view['id']}: presentation needs engines.cage >= 0.2.1")
        for pattern in view.get("openUrls", []):
            if not open_url_ok(pattern):
                fail(f"{name}: view {view['id']}: openUrls {pattern!r} must be https to a named host, or http to "
                     "127.0.0.1 or localhost, with a path that may end in *")
        views.append(view["id"])
    for handler in c.get("uriHandlers", []):
        only(f"{name}: uriHandlers", handler, {"scheme", "server", "tool", "reveal"})
        scheme = str(handler.get("scheme", ""))
        if not SCHEME.match(scheme) or len(scheme) > 40 or scheme in COMMON_SCHEMES or scheme in schemes:
            fail(f"{name}: uriHandlers scheme {scheme!r} is not valid, reserved or repeated")
        if handler.get("server") not in servers or not handler.get("tool"):
            fail(f"{name}: uriHandlers {scheme}: server must be one of mcpServers, and tool is required")
        if "reveal" in handler and handler["reveal"] not in views:
            fail(f"{name}: uriHandlers {scheme}: reveal is not one of views")
        schemes.append(scheme)
    settings_list = c.get("settings", [])
    if not isinstance(settings_list, list):
        fail(f"{name}: contributes.settings must be a list")
    if settings_list:
        m = re.match(r"^(?:>=|\^)(\d+)\.(\d+)\.(\d+)$", str(engines["cage"]))
        if not m or tuple(int(p) for p in m.groups()) < (0, 2, 0):
            fail(f"{name}: settings need engines.cage >= 0.2.0")
        if len(settings_list) > 20:
            fail(f"{name}: at most twenty settings")
    seen_setting_ids, seen_setting_envs = [], []
    for st in settings_list:
        only(f"{name}: settings", st, {"id", "title", "description", "type", "env", "required", "default", "choices"})
        sid = str(st.get("id", ""))
        if not NAME.match(sid) or len(sid) > 40 or sid in seen_setting_ids:
            fail(f"{name}: settings id {sid!r} is not valid or is repeated")
        title = st.get("title")
        if not isinstance(title, str) or not 0 < len(title) <= 80:
            fail(f"{name}: settings {sid}: title is missing or too long")
        desc = st.get("description", "")
        if not isinstance(desc, str) or len(desc) > 500:
            fail(f"{name}: settings {sid}: description is too long")
        stype = st.get("type")
        if stype not in SETTING_TYPES:
            fail(f"{name}: settings {sid}: type must be string, secret, boolean or choice")
        env_name = str(st.get("env", ""))
        if (not SETTING_ENV.match(env_name) or env_name in RESERVED_ENV or env_name.startswith(("LD_", "DYLD_"))
                or env_name in seen_setting_envs):
            fail(f"{name}: settings {sid}: env {env_name!r} is invalid, reserved or repeated")
        if "required" in st and not isinstance(st["required"], bool):
            fail(f"{name}: settings {sid}: required must be a boolean")
        default_val = st.get("default", "")
        if not valid_setting_value(default_val):
            fail(f"{name}: settings {sid}: default is too long or has a line break")
        if stype == "secret" and default_val != "":
            fail(f"{name}: settings {sid}: a secret has no default")
        if stype == "boolean" and default_val not in ("", "true", "false"):
            fail(f"{name}: settings {sid}: the default of a boolean is true or false")
        choices = st.get("choices")
        if stype != "choice" and choices is not None:
            fail(f"{name}: settings {sid}: choices are for type choice")
        if stype == "choice":
            if not isinstance(choices, list) or not 0 < len(choices) <= 20:
                fail(f"{name}: settings {sid}: a choice needs one to twenty choices")
            for idx, choice in enumerate(choices):
                if not valid_setting_value(choice) or not 0 < len(choice) <= 80 or choice in choices[:idx]:
                    fail(f"{name}: settings {sid}: choice {choice!r} is empty, too long or repeated")
            if default_val != "" and default_val not in choices:
                fail(f"{name}: settings {sid}: default is not one of choices")
        seen_setting_ids.append(sid)
        seen_setting_envs.append(env_name)
    if c.get("desktopApps"):
        desktop_apps(folder, data, schemes)
    if "accounts" in c or "accounts" in data.get("roles", []):
        accounts(data)
    if "cliApps" in c:
        cli_apps(data, floor)
    if "platform" in c:
        platform(data)
    if "conversations" in c or "mobileViews" in c or "conversations" in data.get("roles", []):
        mobile(folder, data, servers)
    for event in data.get("activationEvents", []):
        kind, _, target = str(event).partition(":")
        if not (event == "onStartupFinished" or kind == "onView" and target in views or kind == "onUri" and target in schemes):
            fail(f"{name}: unknown activation event {event!r}")


def mobile(folder, data, servers):
    """Check what the plugin adds to the phone as the application does
    (internal/hostbridge/mobile_manifest.go): where an application's
    conversations come from, and pages, cards and quick actions."""
    name, c = data["name"], data["contributes"]
    apps, views = c.get("conversations", []), c.get("mobileViews", [])
    floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", data["engines"]["cage"]).split("."))
    if (apps or views) and floor < MOBILE_SINCE:
        fail(f"{name}: conversations and mobileViews need engines.cage of at least {'.'.join(map(str, MOBILE_SINCE))}")
    if not isinstance(apps, list) or not isinstance(views, list):
        fail(f"{name}: conversations and mobileViews must be lists")
    if ("conversations" in data.get("roles", [])) != bool(apps):
        fail(f"{name}: contributes.conversations and roles [\"conversations\"] go together")
    if apps and not servers:
        fail(f"{name}: contributes.conversations needs an mcpServers program that answers the conversations tools")
    if len(apps) > 4:
        fail(f"{name}: conversations: at most four applications")
    seen_apps = []
    for app in apps:
        only(f"{name}: conversations", app, {"app", "sources"})
        app_id = app.get("app")
        if not isinstance(app_id, str) or not NAME.match(app_id) or len(app_id) > 40 or app_id in seen_apps:
            fail(f"{name}: conversations: app {app_id!r} is not valid or is repeated")
        seen_apps.append(app_id)
        sources = app.get("sources")
        if not isinstance(sources, list) or not 0 < len(sources) <= 4:
            fail(f"{name}: conversations {app_id}: one to four sources")
        ids = []
        for item in sources:
            only(f"{name}: conversations {app_id}: sources", item, {"id", "kind", "title", "continue", "actions"})
            sid = item.get("id")
            where = f"{name}: conversations {app_id}/{sid}"
            if not isinstance(sid, str) or not NAME.match(sid) or len(sid) > 40 or sid in ids:
                fail(f"{name}: conversations {app_id}: source id {sid!r} is not valid or is repeated")
            if item.get("kind") not in ("cli", "desktop"):
                fail(f"{where}: kind must be cli or desktop")
            title = item.get("title", "")
            if not isinstance(title, str) or len(title.encode()) > 40:
                fail(f"{where}: title is too long")
            ids.append(sid)
            actions = item.get("actions", [])
            if not isinstance(actions, list) or len(actions) > 8 or actions and floor < (0, 2, 15):
                fail(f"{where}: up to eight actions need engines.cage >=0.2.15")
            action_ids = set()
            for action in actions:
                only(f"{where}: action", action, {"id", "title", "confirm", "input"})
                key = action.get("id")
                if not isinstance(key, str) or not NAME.fullmatch(key) or len(key) > 40 or key in action_ids:
                    fail(f"{where}: invalid or repeated action id")
                action_ids.add(key)
                for field, limit in (("title", 80), ("confirm", 200), ("input", 80)):
                    value = action.get(field, "")
                    if field == "input" and value == "":
                        continue
                    if not plain(value) or value.strip() != value or len(value.encode()) > limit:
                        fail(f"{where}: invalid action {field}")
            if "continue" in item:
                go_on = item["continue"]
                only(f"{where}: continue", go_on, {"send", "terminal", "desktop"})
                if any(not isinstance(go_on.get(key, False), bool) for key in ("send", "desktop")):
                    fail(f"{where}: continue.send and continue.desktop are true or false")
                terminal = go_on.get("terminal", [])
                if not isinstance(terminal, list) or len(terminal) > 8:
                    fail(f"{where}: at most eight terminal arguments")
                for argument in terminal:
                    if not plain(argument) or len(argument.encode()) > 200 or "${" in argument:
                        fail(f"{where}: terminal argument {argument!r} is not valid")
                if terminal and (terminal.count("{id}") != 1 or any("{id}" in arg and arg != "{id}" for arg in terminal)):
                    fail(f"{where}: terminal requires exactly one standalone {{id}} argument")
    if len(views) > 16:
        fail(f"{name}: mobileViews: at most sixteen")
    seen_views = []
    for view in views:
        only(f"{name}: mobileViews", view, {"id", "title", "icon", "kind", "entry", "server", "openUrls", "height", "tool",
                                            "arguments", "confirm", "workspace", "agent"})
        vid = view.get("id")
        kind = view.get("kind") or "page"
        where = f"{name}: mobileViews {vid}"
        if not isinstance(vid, str) or not NAME.match(vid) or len(vid) > 40 or vid in seen_views:
            fail(f"{name}: mobileViews: id {vid!r} is not valid or is repeated")
        if not isinstance(view.get("title"), str) or not 0 < len(view["title"].encode()) <= 80:
            fail(f"{where}: title is missing or too long")
        if kind not in ("page", "card", "action"):
            fail(f"{where}: kind must be page, card or action")
        if "icon" in view and not inside(folder, view["icon"], (".png", ".svg")):
            fail(f"{where}: icon must be a PNG or SVG file inside the plugin")
        if "server" in view and view["server"] not in servers:
            fail(f"{where}: server {view['server']!r} is not one of mcpServers")
        if kind != "action" and not inside(folder, view.get("entry"), (".html",)):
            fail(f"{where}: entry must be an HTML file inside the plugin")
        tool = view.get("tool", "")
        if kind == "action" and ("entry" in view or not view.get("server") or not isinstance(tool, str) or not 0 < len(tool) <= 64):
            fail(f"{where}: an action names a server and a tool, and no entry")
        if kind != "action" and any(key in view for key in ("tool", "arguments", "confirm", "workspace")):
            fail(f"{where}: tool, arguments, confirm and workspace are for actions")
        height = view.get("height")
        if kind == "card" and (not isinstance(height, int) or isinstance(height, bool) or not 60 <= height <= 400):
            fail(f"{where}: a card's height is between 60 and 400")
        if kind != "card" and "height" in view:
            fail(f"{where}: height is for cards")
        if "agent" in view and (kind != "page" or not isinstance(view["agent"], str) or not NAME.match(view["agent"])
                                or len(view["agent"]) > 40):
            fail(f"{where}: agent is for pages and names an application")
        if not isinstance(view.get("confirm", ""), str) or len(view.get("confirm", "").encode()) > 200:
            fail(f"{where}: confirm is too long")
        if not isinstance(view.get("workspace", False), bool):
            fail(f"{where}: workspace is true or false")
        if "arguments" in view:
            arguments = view["arguments"]
            if not isinstance(arguments, dict) or len(json.dumps(arguments, separators=(",", ":")).encode()) > 4096:
                fail(f"{where}: arguments must be a JSON object")
        for pattern in view.get("openUrls", []):
            if not open_url_ok(pattern):
                fail(f"{where}: openUrls pattern {pattern!r} is not valid")
        seen_views.append(vid)


# The host platform's vault and node egress (plugin platform contract v1).
PLATFORM_SINCE = (0, 2, 5)
HOST_PATTERN = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{1,5})?$")


def platform(data):
    """Check contributes.platform as the application does: a ceiling of hosts
    secrets may be sent to, optional release, optional node egress."""
    name, p = data["name"], data["contributes"]["platform"]
    only(f"{name}: platform", p, {"secrets", "egress", "oauth"})
    floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", data["engines"]["cage"]).split("."))
    if floor < PLATFORM_SINCE:
        fail(f"{name}: platform needs engines.cage of at least {'.'.join(map(str, PLATFORM_SINCE))}")
    if "secrets" in p:
        only(f"{name}: platform.secrets", p["secrets"], {"hosts", "release"})
        hosts = p["secrets"].get("hosts")
        if not isinstance(hosts, list) or not 0 < len(hosts) <= 64 or len(set(hosts)) != len(hosts):
            fail(f"{name}: platform.secrets.hosts must list one to sixty-four distinct host patterns")
        for host in hosts:
            bare = str(host).split(":")[0].removeprefix("*.")
            if (not isinstance(host, str) or not HOST_PATTERN.match(host) or bare == "localhost"
                    or re.fullmatch(r"[0-9.]+", bare)):
                fail(f"{name}: platform.secrets.hosts {host!r} must be a named host or *.domain, not an address or localhost")
        if "release" in p["secrets"] and not isinstance(p["secrets"]["release"], bool):
            fail(f"{name}: platform.secrets.release must be true or false")
    if "egress" in p and not isinstance(p["egress"], bool):
        fail(f"{name}: platform.egress must be true or false")
    if "oauth" in p:
        recipes = p["oauth"]
        if "secrets" not in p or not isinstance(recipes, list) or not 0 < len(recipes) <= 8:
            fail(f"{name}: platform.oauth must list one to eight recipes and needs platform.secrets")
        ids = []
        for r in recipes:
            only(f"{name}: platform.oauth", r, {"id", "title", "authorizeUrl", "tokenUrl", "clientId", "clientSecret", "scopes",
                                                "redirect", "authorizeParams", "tokenFormat", "pkce"})
            rid = str(r.get("id", ""))
            if not NAME.match(rid) or rid in ids or not isinstance(r.get("clientId"), str) or not r["clientId"]:
                fail(f"{name}: platform.oauth needs a unique id and a clientId")
            for key in ("authorizeUrl", "tokenUrl"):
                if not https_ok(str(r.get(key, "")).split("?")[0]):
                    fail(f"{name}: platform.oauth {rid}: {key} must be https on a public name")
            red = r.get("redirect", {})
            only(f"{name}: platform.oauth {rid}: redirect", red, {"host", "port", "path"})
            port = red.get("port", 0)
            if (red.get("host") not in ("localhost", "127.0.0.1") or not isinstance(port, int) or isinstance(port, bool)
                    or not (port == 0 or 1024 <= port <= 65535) or not str(red.get("path", "")).startswith("/")):
                fail(f"{name}: platform.oauth {rid}: redirect must be localhost/127.0.0.1, port 0 or 1024-65535, and a /path")
            params = r.get("authorizeParams", {})
            reserved = {"response_type", "client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "scope"}
            if not isinstance(params, dict) or len(params) > 8 or set(params) & reserved or not all(isinstance(v, str) for v in params.values()):
                fail(f"{name}: platform.oauth {rid}: authorizeParams takes up to eight string values and cannot override the protocol's own")
            if r.get("tokenFormat", "form") not in ("form", "json"):
                fail(f"{name}: platform.oauth {rid}: tokenFormat must be form or json")
            ids.append(rid)


def https_ok(address):
    """Whether address is https to a named host on the default port."""
    if not isinstance(address, str) or len(address) > 400 or not address.startswith("https://"):
        return False
    rest = address[len("https://"):]
    host = rest.split("/", 1)[0]
    return HOST.match(host) is not None and not re.search(r"[\s?#@\\]", rest)


def plain(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and not re.search(r"[\x00\r\n]", value)


def desktop_apps(folder, data, schemes):
    """Check desktop applications, as the application does: a guest plugin
    names the vendor's source and how to start the app, never a version."""
    name, apps = folder.name, data["contributes"]["desktopApps"]
    if data["kind"] != "guest":
        fail(f"{name}: desktopApps are for guest plugins")
    floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", data["engines"]["cage"]).split("."))
    if floor < DESKTOP_APPS_SINCE:
        fail(f"{name}: desktopApps need engines.cage of at least {'.'.join(map(str, DESKTOP_APPS_SINCE))}")
    if not isinstance(apps, list) or not 0 < len(apps) <= 4:
        fail(f"{name}: desktopApps must list one to four applications")
    ids, taken = [], list(schemes)
    for app in apps:
        only(f"{name}: desktopApps", app, {"id", "title", "icon", "source", "command", "schemes", "packages", "cliPathEnv"})
        app_id = str(app.get("id", ""))
        where = f"{name}: desktopApps {app_id}"
        if "cliPathEnv" in app:
            if (not re.fullmatch(r"[A-Z][A-Z0-9_]{0,53}_CLI_PATH", str(app["cliPathEnv"]))
                    or "conversations" not in data.get("roles", []) or floor < (0, 2, 14)
                    or not inside(folder, "desktop-cli.py", (".py",))):
                fail(f"{where}: cliPathEnv needs a *_CLI_PATH name, desktop-cli.py, conversations role and engines.cage >=0.2.14")
        if not NAME.match(app_id) or len(app_id) > 40 or app_id in ids:
            fail(f"{name}: desktopApps needs a unique id")
        if not isinstance(app.get("title"), str) or not 0 < len(app["title"].strip()) <= 80:
            fail(f"{where}: needs a title")
        if "icon" in app and not inside(folder, app["icon"], (".png", ".svg")):
            fail(f"{where}: icon must be a PNG or SVG file inside the plugin")
        source = app.get("source")
        if not isinstance(source, dict):
            fail(f"{where}: source is missing")
        command = app.get("command")
        if not isinstance(command, list) or not 0 < len(command) <= 16 or not all(plain(part) for part in command):
            fail(f"{where}: command is missing or not valid")
        if source.get("type") == "apt":
            only(f"{where}: source", source, {"type", "repository", "suite", "components", "key", "fingerprint", "package"})
            components = source.get("components")
            if not (https_ok(source.get("repository")) and https_ok(source.get("key"))
                    and APT_WORD.match(str(source.get("suite", ""))) and FINGERPRINT.match(str(source.get("fingerprint", "")))
                    and DEB_PACKAGE.match(str(source.get("package", "")))
                    and isinstance(components, list) and 0 < len(components) <= 4
                    and all(APT_WORD.match(str(part)) and "/" not in str(part) for part in components)):
                fail(f"{where}: an apt source needs an https repository and key, a suite, components, "
                     "the key's full uppercase fingerprint and a package")
        elif source.get("type") in ("deb", "archive"):
            only(f"{where}: source", source, {"type", "resolve", "hosts"})
            resolve, hosts = source.get("resolve"), source.get("hosts")
            if (not isinstance(resolve, list) or not 0 < len(resolve) <= 8 or not inside(folder, resolve[0], (".py", ".sh"))
                    or not all(plain(part) for part in resolve[1:])):
                fail(f"{where}: source.resolve must start with a self-contained .py or .sh file inside the plugin")
            if not isinstance(hosts, list) or not 0 < len(hosts) <= 8 or not all(HOST.match(str(host)) for host in hosts):
                fail(f"{where}: source.hosts must list one to eight download hosts")
        else:
            fail(f"{where}: source.type must be apt, deb or archive")
        program = command[0]
        path = pathlib.PurePosixPath(program)
        if source["type"] == "archive":
            if path.is_absolute() or ".." in path.parts or "\\" in program or path.as_posix() != program:
                fail(f"{where}: command must start with a program inside the release")
        elif not (program.startswith("/usr/") or program.startswith("/opt/")) or "/../" in program or program.endswith("/"):
            fail(f"{where}: command must start with an absolute path under /usr or /opt")
        app_schemes = app.get("schemes", [])
        if not isinstance(app_schemes, list) or len(app_schemes) > 4:
            fail(f"{where}: at most four schemes")
        for scheme in app_schemes:
            scheme = str(scheme)
            if not SCHEME.match(scheme) or len(scheme) > 40 or scheme in COMMON_SCHEMES or scheme == "x-scheme-handler" or scheme in taken:
                fail(f"{where}: scheme {scheme!r} is not valid, reserved or repeated")
            taken.append(scheme)
        packages = app.get("packages", [])
        if not isinstance(packages, list) or len(packages) > 40 or not all(DEB_PACKAGE.match(str(p)) for p in packages):
            fail(f"{where}: packages must be Debian package names")
        ids.append(app_id)


ACCOUNT_FIELDS = {"app", "title", "command", "desktopApp", "cli", "login", "home", "launch", "quota", "extensions",
                  "searchClient"}
ACCOUNT_EXTENSIONS = {"handoff", "token_stats"}
# What an account's home never shares or links: the application's and the
# assistant's own folders, and the keyring.
PROTECTED_HOME = (".local/share/workbench", ".local/share/cage", ".local/share/desktop-profiles", ".local/share/desktop-apps",
                  ".local/share/keyrings", ".local/share/mcp-relay", ".local/share/plugins",
                  ".local/share/plugin-drafts", ".config/mcp-relay", ".config/Claude", ".claude", ".claude.json")
DEFAULT_PASSTHROUGH = ("~/.gitconfig", "~/.config/git", "~/.ssh")
CLI_PROGRAM = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
CONFIG_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
CONFIG_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}(\.[A-Za-z_][A-Za-z0-9_-]{0,63}){0,3}$")
APP_REF = re.compile(r"^(?:([a-z0-9]+(?:-[a-z0-9]+)*)/)?([a-z0-9]+(?:-[a-z0-9]+)*)$")
# The application's own terminal words (cagecmd.IsCommand), which no app's
# command may take, and "auto", which picks an account.
CAGE_WORDS = {"auto", "help", "version", "licenses", "agent", "verify-web-assets", "verify-vm-assets", "guest-os",
              "interface-language", "container-runtime", "container-configure", "container-install-script",
              "container-network", "container-tap", "server-entry", "diagnostic-event", "diagnostics", "log-relay",
              "app-update", "clipboard-files", "upload-files", "browser-file", "desktop-file", "share-project",
              "serve-desktop", "serve", "desktop", "prepare-update", "init", "stop", "list", "info", "proxy-start",
              "proxy-stop", "vm-start", "up", "login", "shell", "run", "claude", "doctor", "access", "name", "check",
              "setup", "update", "update-tools", "hostagent", "start", "restart", "status", "install-cli", "account"}


def overlap(a, b):
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def home_path(value):
    """A path inside the home folder, written ~/..., that is not the application's own."""
    if not isinstance(value, str) or not value.startswith("~/") or len(value) > 200:
        return False
    rel = value[2:]
    path = pathlib.PurePosixPath(rel)
    if (not rel or rel == "." or path.is_absolute() or ".." in path.parts or "\\" in rel or path.as_posix() != rel
            or re.search(r"[\x00\r\n]", rel)):
        return False
    return not any(overlap(rel, protected) for protected in PROTECTED_HOME)


def program_ok(command):
    if not isinstance(command, list) or not 0 < len(command) <= 16 or not all(plain(part) for part in command):
        return False
    first = command[0]
    if first.startswith("/"):
        if not first.startswith(("/usr/", "/opt/")) or str(pathlib.PurePosixPath(first)) != first or "/../" in first:
            return False
    elif not CLI_PROGRAM.match(first):
        return False
    return not any("${" in part for part in command[1:])


def search_client(data, client, where):
    if not isinstance(client, dict):
        fail(f"{where}: searchClient is required, so that the application uses the project search tools")
    only(f"{where}: searchClient", client, {"mcpConfig", "route"})
    config = client.get("mcpConfig")
    only(f"{where}: searchClient.mcpConfig", config, {"format", "file", "fallbackFiles", "key", "table"})
    if not home_path(config.get("file")):
        fail(f"{where}: searchClient.mcpConfig.file must be a path in the home folder, written ~/...")
    if "fallbackFiles" in config:
        fallbacks = config["fallbackFiles"]
        if (not isinstance(fallbacks, list) or not 0 < len(fallbacks) <= 3 or not all(home_path(f) for f in fallbacks)
                or len({config["file"], *fallbacks}) != len(fallbacks) + 1):
            fail(f"{where}: searchClient.mcpConfig.fallbackFiles must be up to three other paths in the home folder, written ~/...")
        floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", data["engines"]["cage"]).split("."))
        if floor < FALLBACK_FILES_SINCE:
            fail(f"{where}: fallbackFiles need engines.cage of at least {'.'.join(map(str, FALLBACK_FILES_SINCE))}")
    if config.get("format") == "json":
        keys = config.get("key")
        if "table" in config or not isinstance(keys, list) or not 0 < len(keys) <= 4 or not all(CONFIG_KEY.match(str(k)) for k in keys):
            fail(f"{where}: a json mcpConfig names the servers object by key, one to four names")
    elif config.get("format") == "toml":
        if "key" in config or not CONFIG_TABLE.match(str(config.get("table", ""))):
            fail(f"{where}: a toml mcpConfig names the servers table, such as mcp_servers")
    else:
        fail(f"{where}: searchClient.mcpConfig.format must be json or toml")
    route = client.get("route")
    only(f"{where}: searchClient.route", route, {"instructions", "disableTools"})
    if not home_path(route.get("instructions")):
        fail(f"{where}: searchClient.route.instructions must be the application's global instructions file, written ~/...")
    if "disableTools" in route:
        switch = route["disableTools"]
        only(f"{where}: searchClient.route.disableTools", switch, {"format", "file", "key", "value"})
        keys = switch.get("key")
        if (switch.get("format") not in ("json", "toml") or not home_path(switch.get("file")) or not isinstance(keys, list)
                or not 0 < len(keys) <= 4 or switch.get("format") == "toml" and len(keys) < 2
                or not all(CONFIG_KEY.match(str(k)) for k in keys)
                or not isinstance(switch.get("value"), (bool, int, float, str))
                or isinstance(switch.get("value"), str) and len(switch["value"]) > 200):
            fail(f"{where}: searchClient.route.disableTools must name one short value of a json or toml file")



def cli_apps(data, floor):
    """Keep standalone terminal declarations in step with hostbridge.CLIApp."""
    name, c = data["name"], data["contributes"]
    apps = c["cliApps"]
    if data["kind"] != "guest" or floor < CLI_APPS_SINCE:
        fail(f"{name}: cliApps requires a guest plugin and engines.cage >= {'.'.join(map(str, CLI_APPS_SINCE))}")
    if not isinstance(apps, list) or not 1 <= len(apps) <= 4:
        fail(f"{name}: cliApps needs one to four entries")
    taken = {k for a in c.get("accounts", []) for k in (a["app"], a.get("command", a["app"]))}
    for app in apps:
        only(f"{name}: cliApps", app, {"app", "title", "command", "resume", "npm", "searchClient"})
        ident, title = app.get("app"), app.get("title")
        if (not isinstance(ident, str) or not NAME.fullmatch(ident) or len(ident) > 40
                or ident in CAGE_WORDS or ident in taken or ident.isdigit() or re.fullmatch("[a-f0-9]{24}", ident)):
            fail(f"{name}: invalid, repeated or reserved cliApps id {ident!r}")
        taken.add(ident)
        if not plain(title) or title != title.strip() or len(title.encode()) > 80:
            fail(f"{name}: cliApps {ident} needs a short title")
        command, resume = app.get("command"), app.get("resume", [])
        if (not program_ok(command) or not fetched_ok(command) or not isinstance(resume, list)
                or len(resume) > 8 or any(not plain(p) or "${" in p for p in resume)
                or any(len(p.encode()) > 200 for p in command + resume)):
            fail(f"{name}: cliApps {ident} needs a valid command and up to eight resume arguments")
        if "searchClient" in app:
            search_client(data, app["searchClient"], f"{name}: cliApps {ident}")
        spec = app.get("npm", "")
        if spec != "" and (not isinstance(spec, str) or not CLI_PACKAGE.fullmatch(spec)
                            or len(spec) > 240 or "/" in command[0]):
            fail(f"{name}: cliApps {ident} needs a pinned npm package@x.y.z and a program name")


def accounts(data):
    """Check an account adapter as the application does: the plugin only
    describes an application whose accounts the user keeps several of, and
    one program of its own answers who is signed in and what quota is left."""
    name, c = data["name"], data["contributes"]
    apps = c.get("accounts")
    if "accounts" not in data.get("roles", []) or not apps:
        fail(f"{name}: contributes.accounts and roles [\"accounts\"] go together")
    if data["kind"] != "guest":
        fail(f"{name}: contributes.accounts is for guest plugins")
    if not isinstance(apps, list) or not 0 < len(apps) <= 4:
        fail(f"{name}: contributes.accounts must list one to four applications")
    if len(c.get("mcpServers", [])) != 1:
        fail(f"{name}: contributes.accounts needs one mcpServers program that answers the accounts tools")
    local_apps = [app.get("id") for app in c.get("desktopApps", [])]
    ids, commands = [], []
    for app in apps:
        only(f"{name}: accounts", app, ACCOUNT_FIELDS)
        app_id = str(app.get("app", ""))
        where = f"{name}: accounts {app_id}"
        command = app.get("command", app_id)
        if not NAME.match(app_id) or len(app_id) > 40 or app_id in ids:
            fail(f"{name}: accounts needs a unique app: lowercase letters, digits and hyphens")
        if not isinstance(app.get("title"), str) or not 0 < len(app["title"].strip()) <= 80:
            fail(f"{where}: needs a title")
        if not isinstance(command, str) or not NAME.match(command) or len(command) > 40 or command in CAGE_WORDS or command in commands:
            fail(f"{where}: command {command!r} must be lowercase letters, digits and hyphens, unique, and not one of the application's own")
        if "desktopApp" not in app and "cli" not in app:
            fail(f"{where}: name a desktopApp, a cli, or both")
        if "desktopApp" in app:
            match = APP_REF.match(str(app["desktopApp"]))
            if not match or len(app["desktopApp"]) > 81 or not match.group(1) and match.group(2) not in local_apps:
                fail(f"{where}: desktopApp must be one of this plugin's desktopApps, or <plugin>/<id>")
        if "cli" in app:
            only(f"{where}: cli", app["cli"], {"command", "resume"})
            if not program_ok(app["cli"].get("command")):
                fail(f"{where}: cli.command must start with a program name or an absolute path under /usr or /opt")
            if "resume" in app["cli"]:
                resume = app["cli"]["resume"]
                if not isinstance(resume, list) or not 0 < len(resume) <= 8 or not all(plain(part) for part in resume):
                    fail(f"{where}: cli.resume must be one to eight arguments")
                floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", data["engines"]["cage"]).split("."))
                if floor < CLI_RESUME_SINCE:
                    fail(f"{where}: cli.resume needs engines.cage of at least {'.'.join(map(str, CLI_RESUME_SINCE))}")
        login = app.get("login")
        only(f"{where}: login", login, {"kind", "command"})
        if login.get("kind") == "desktop":
            if "desktopApp" not in app or "command" in login:
                fail(f"{where}: a desktop sign-in needs a desktopApp and no command")
        elif login.get("kind") == "cli":
            if not program_ok(login.get("command")):
                fail(f"{where}: login.command must start with a program name or an absolute path under /usr or /opt")
        else:
            fail(f"{where}: login.kind must be desktop or cli")
        linked = list(DEFAULT_PASSTHROUGH)
        home = app.get("home", {})
        only(f"{where}: home", home, {"shared", "passthrough"})
        for field in ("shared", "passthrough"):
            entries = home.get(field, [])
            if not isinstance(entries, list) or len(entries) > 32:
                fail(f"{where}: home.{field} must list at most thirty-two paths")
            for entry in entries:
                if field == "shared":
                    only(f"{where}: home.shared", entry, {"path", "kind"})
                    if entry.get("kind") not in ("file", "dir"):
                        fail(f"{where}: home.shared {entry.get('path')!r}: kind must be file or dir")
                    entry = entry.get("path")
                if not home_path(entry):
                    fail(f"{where}: home.{field} {entry!r} must be a path in the home folder, written ~/..., and not one the application keeps")
                if field == "passthrough" and entry in DEFAULT_PASSTHROUGH:
                    continue
                if any(overlap(entry, other) for other in linked):
                    fail(f"{where}: home.{field} {entry!r} overlaps another linked path")
                linked.append(entry)
        if "launch" in app:
            launch = app["launch"]
            only(f"{where}: launch", launch, {"args", "env"})
            values = list(launch.get("args", [])) + list(launch.get("env", {}).values())
            for key in launch.get("env", {}):
                if not SETTING_ENV.match(key) or key in RESERVED_ENV or key.startswith(("LD_", "XDG_", "CAGE_")):
                    fail(f"{where}: launch env {key!r} is not valid or is one the application sets")
            if len(values) > 32 or not all(plain(v) and "${" not in v.replace("${ACCOUNT_HOME}", "") for v in values):
                fail(f"{where}: launch values are not valid; the only variable is ${{ACCOUNT_HOME}}")
        if "quota" in app:
            kinds = (app["quota"] or {}).get("kinds")
            if not isinstance(kinds, list) or not 0 < len(kinds) <= 2 or len(set(kinds)) != len(kinds) or set(kinds) - {"window", "model"}:
                fail(f"{where}: quota.kinds lists window, model or both")
        extensions = app.get("extensions", [])
        if not isinstance(extensions, list) or len(set(extensions)) != len(extensions) or set(extensions) - ACCOUNT_EXTENSIONS:
            fail(f"{where}: extensions must be drawn from {sorted(ACCOUNT_EXTENSIONS)}")
        search_client(data, app.get("searchClient"), where)
        ids.append(app_id)
        commands.append(command)


def manifest(folder):
    path = folder / "plugin.json"
    if not path.is_file():
        fail(f"{folder.name}: plugin.json is missing")
    data = json.loads(path.read_text(encoding="utf-8"))
    extra = set(data) - FIELDS
    if extra:
        fail(f"{folder.name}: unknown fields {sorted(extra)}")
    if data.get("name") != folder.name or not NAME.match(folder.name) or len(folder.name) > 40:
        fail(f"{folder.name}: name must equal the folder name: lowercase letters, digits and hyphens")
    if not VERSION.match(str(data.get("version", ""))):
        fail(f"{folder.name}: version must look like 1.2.3")
    if not isinstance(data.get("description"), str) or not data["description"].strip():
        fail(f"{folder.name}: description is missing")
    if not isinstance(data.get("permissions"), list) or set(data["permissions"]) - PERMISSIONS:
        fail(f"{folder.name}: permissions must be a list drawn from {sorted(PERMISSIONS)}")
    if set(data.get("platforms", [])) - PLATFORMS:
        fail(f"{folder.name}: platforms must be drawn from {sorted(PLATFORMS)}")
    if "displayName" in data and (not isinstance(data["displayName"], str) or not 0 < len(data["displayName"]) <= 80):
        fail(f"{folder.name}: displayName must be a short name")
    categories = data.get("categories", [])
    if (not isinstance(categories, list) or not 0 < len(categories) <= 3 or len(set(categories)) != len(categories)
            or set(categories) - set(CATEGORIES)):
        fail(f"{folder.name}: categories must name one to three of {list(CATEGORIES)}")
    roles = data.get("roles", [])
    if not isinstance(roles, list) or len(set(roles)) != len(roles) or set(roles) - set(ROLES):
        fail(f"{folder.name}: roles must be drawn from {sorted(ROLES)}")
    if roles:
        if "contributes" not in data:
            fail(f"{folder.name}: roles need contributes")
        floor = tuple(int(part) for part in re.sub(r"^(>=|\^)", "", str(data.get("engines", {}).get("cage", "0.0.0"))).split(".")[:3])
        if floor < ROLES_SINCE:
            fail(f"{folder.name}: roles need engines.cage of at least {'.'.join(map(str, ROLES_SINCE))}")
        for role in roles:
            if data.get("kind") != ROLES[role]:
                fail(f"{folder.name}: the {role} role is for {ROLES[role]} plugins")
    if "contributes" in data:
        contributes(folder, data)
    else:
        # The first format: one command, and nothing the second format added.
        if not command_ok(data.get("command")) or not fetched_ok(data["command"]):
            fail(f"{folder.name}: command is missing, or fetches a package without an exact version")
        if data.get("kind", "host") != "host" or "engines" in data or "activationEvents" in data:
            fail(f"{folder.name}: kind, engines and activationEvents need contributes")
    icon = data.get("icon")
    if icon is not None:
        if not inside(folder, icon, (".png", ".svg")):
            fail(f"{folder.name}: icon must be a PNG or SVG file inside the plugin")
        if (folder / icon).stat().st_size > MAX_ICON_BYTES:
            fail(f"{folder.name}: icon is over {MAX_ICON_BYTES // 1024} KB")
    # Only what is shown to people and models; kind and engines are structure.
    shown = [data["name"], data.get("displayName", ""), data["description"]]
    shown += [view["title"] for view in data.get("contributes", {}).get("views", [])]
    shown += [view["title"] for view in data.get("contributes", {}).get("mobileViews", [])]
    shown += [s.get("title", "") for app in data.get("contributes", {}).get("conversations", []) for s in app.get("sources", [])]
    shown += [a.get(k, "") for app in data.get("contributes", {}).get("conversations", [])
              for source in app["sources"] for a in source.get("actions", []) for k in ("title", "confirm", "input")]
    for st in data.get("contributes", {}).get("settings", []):
        shown.extend([st.get("title", ""), st.get("description", "")])
    shown += [app["title"] for app in data.get("contributes", {}).get("desktopApps", [])]
    shown += [app["title"] for app in data.get("contributes", {}).get("cliApps", [])]
    shown += [app["title"] for app in data.get("contributes", {}).get("accounts", [])]
    check_wording(f"{folder.name}: the manifest", json.dumps(shown, ensure_ascii=False))
    check_tools_file(folder)
    check_view_files(folder, data)
    return data


def pack(folder):
    """A tar.gz whose bytes depend only on the files' paths and contents."""
    raw = io.BytesIO()
    file_count, unpacked = 0, 0
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder).as_posix()
            if path.is_symlink():
                fail(f"{folder.name}: {relative} is a link; plugins contain only files and folders")
            if any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(folder).parts):
                continue
            info = tarfile.TarInfo(folder.name + "/" + relative)
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if path.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(info)
            elif path.is_file():
                data = path.read_bytes()
                file_count += 1
                unpacked += len(data)
                if file_count > MAX_FILES or unpacked > MAX_UNPACKED_BYTES:
                    fail(f"{folder.name}: unpacked plugin exceeds {MAX_FILES} files or {MAX_UNPACKED_BYTES // 1024 // 1024} MB")
                info.size, info.mode = len(data), 0o755
                archive.addfile(info, io.BytesIO(data))
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0, filename="") as out:
        out.write(raw.getvalue())
    if len(packed.getvalue()) > MAX_BYTES:
        fail(f"{folder.name}: the packed plugin is over {MAX_BYTES // 1024 // 1024} MB")
    return packed.getvalue()


def folders():
    """Each plugin folder with its target: plugins/<name> runs anywhere,
    targets/<target>/<name> holds a build for one system and processor."""
    found = [(folder, "") for folder in sorted((ROOT / "plugins").iterdir()) if folder.is_dir()]
    for group in sorted((ROOT / "targets").iterdir()) if (ROOT / "targets").is_dir() else []:
        if not group.is_dir():
            continue
        if group.name not in TARGETS:
            fail(f"targets/{group.name}: target must be one of {sorted(TARGETS)}")
        found += [(folder, group.name) for folder in sorted(group.iterdir()) if folder.is_dir()]
    return found


def main():
    check = "--check" in sys.argv[1:]
    plugin_folders = folders()
    authors = load_authors({folder.name for folder, _ in plugin_folders})
    entries, wanted, seen_tools = [], {}, {}
    for folder, target_name in plugin_folders:
        data = manifest(folder)
        i18n = load_i18n(folder, target_name)
        launch_config = check_launch(folder, data)
        if not target_name and (folder / "tools.json").is_file() and data["name"] != "linux-desktop":
            raw = json.loads((folder / "tools.json").read_text(encoding="utf-8"))
            tools = raw["tools"] if isinstance(raw, dict) and isinstance(raw.get("tools"), list) else raw
            for tool in tools:
                tname = tool["name"]
                if tname in seen_tools:
                    fail(f"{folder.name}: tool name {tname!r} collides with plugin {seen_tools[tname]!r}")
                seen_tools[tname] = folder.name
        name = f"{data['name']}-{data['version']}{'-' + target_name if target_name else ''}.tar.gz"
        target = ROOT / "dist" / name
        packed = pack(folder)
        if target.exists() and target.read_bytes() != packed:
            fail(f"{folder.name}: its files changed but its version did not; raise the version in plugin.json")
        wanted[target] = packed
        entry = {key: data[key] for key in ("name", "version", "description", "permissions")}
        entry["author"] = authors[data["name"]]
        entry["i18n"] = i18n
        for key in ("displayName", "platforms", "categories", "kind", "engines", "contributes"):
            if data.get(key):
                entry[key] = data[key]
        if target_name:
            entry["target"] = target_name
        runtime = runtime_of(folder, data, launch_config)
        if runtime:
            entry["runtime"] = runtime
        upstream = source(folder)
        if upstream:
            entry["source"] = upstream
        # The application takes pictures only from plugins/<name>/; a build
        # for one target shows the picture of the plugin's folder there.
        if data.get("icon") and (not target_name or (ROOT / "plugins" / data["name"] / data["icon"]).is_file()):
            entry["icon"] = BASE + "plugins/" + data["name"] + "/" + data["icon"]
        entry["archive"] = BASE + "dist/" + name
        entry["sha256"] = hashlib.sha256(packed).hexdigest()
        entry["bytes"] = len(packed)
        entries.append(entry)
    index = json.dumps({"version": 1, "plugins": entries}, ensure_ascii=False, indent=2) + "\n"
    path = ROOT / "index.json"
    if check:
        stale = [str(target.relative_to(ROOT)) for target in wanted if not target.exists()]
        if stale or not path.exists() or path.read_text(encoding="utf-8") != index:
            fail("index.json or dist/ is out of date; run python3 scripts/build.py and commit the result")
        print(f"ok: {len(entries)} plugins")
        return
    (ROOT / "dist").mkdir(exist_ok=True)
    for target, packed in wanted.items():
        if not target.exists():
            target.write_bytes(packed)
    path.write_text(index, encoding="utf-8")
    print(f"wrote index.json with {len(entries)} plugins")


if __name__ == "__main__":
    main()

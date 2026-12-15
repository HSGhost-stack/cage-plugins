"""Register an explicitly selected local conversations provider."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("client")
parser.add_argument("alias")
parser.add_argument("workspace", nargs="+", type=Path)
parser.add_argument("--account-home", type=Path)
parser.add_argument("--adapter", type=Path)
parser.add_argument("--home", type=Path, default=Path.home() / ".cage-agent-link")
parser.add_argument("--add-workspace", action="store_true",
                    help="Add workspace directories to an existing client/alias route.")
args = parser.parse_args()
if not all(p.is_dir() for p in args.workspace):
    parser.error("Workspace directories must exist")
if args.account_home is not None and not args.account_home.is_dir():
    parser.error("Account home directory must exist")

args.home.mkdir(mode=0o700, exist_ok=True, parents=True)
path = args.home / "routes.json"
raw = json.loads(path.read_text(encoding="utf8")) if path.exists() else []
if isinstance(raw, dict):
    routes = raw.get("routes")
    if not isinstance(routes, list):
        parser.error("Invalid routes.json: expected 'routes' list")
    doc_wrapper = raw
elif isinstance(raw, list):
    routes = raw
    doc_wrapper = None
else:
    parser.error("Invalid routes.json: expected JSON list or object")
new_workspaces = [str(p.resolve()) for p in args.workspace]
existing = next((r for r in routes if r["client"] == args.client and r["account"]["id"] == args.alias), None)

if existing is not None:
    if not args.add_workspace:
        parser.error("Alias already registered for this client. Use --add-workspace or edit routes.json to change it.")
    if args.account_home is not None:
        existing["account"]["home"] = str(args.account_home.resolve())
    if args.adapter is not None:
        if not args.adapter.is_file():
            parser.error("Specify --adapter /absolute/path/to/trusted/server.py")
        existing["command"] = [sys.executable, "-u", str(args.adapter.resolve())]
    merged = list(existing.get("workspaces", []))
    for ws in new_workspaces:
        if ws not in merged:
            merged.append(ws)
    existing["workspaces"] = merged
else:
    account_home = args.account_home or Path.home()
    if not account_home.is_dir():
        parser.error("Account home directory must exist")
    adapter = args.adapter or Path(__file__).resolve().parents[1] / (args.client + "-app") / "server.py"
    if not adapter.is_file():
        parser.error("Specify --adapter /absolute/path/to/trusted/server.py")
    routes.append(dict(client=args.client, account=dict(id=args.alias, home=str(account_home.resolve())),
                       workspaces=new_workspaces,
                       command=[sys.executable, "-u", str(adapter.resolve())]))

payload = doc_wrapper if doc_wrapper is not None else routes
fd, tmp_name = tempfile.mkstemp(dir=args.home, prefix=".routes.", suffix=".tmp")
tmp = Path(tmp_name)
try:
    with os.fdopen(fd, "w", encoding="utf8") as out:
        json.dump(payload, out, indent=2, ensure_ascii=False)
        out.write("\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
except BaseException:
    tmp.unlink(missing_ok=True)
    raise
print(path)

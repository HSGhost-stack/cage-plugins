"""Register an explicitly selected local conversations provider."""
import argparse
import json
from pathlib import Path
import sys

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("client")
parser.add_argument("alias")
parser.add_argument("workspace", nargs="+", type=Path)
parser.add_argument("--account-home", type=Path, default=Path.home())
parser.add_argument("--adapter", type=Path)
parser.add_argument("--home", type=Path, default=Path.home() / ".cage-agent-link")
args = parser.parse_args()
adapter = args.adapter or Path(__file__).resolve().parents[1] / (args.client + "-app") / "server.py"
if not adapter.is_file():
    parser.error("Specify --adapter /absolute/path/to/trusted/server.py")
if not args.account_home.is_dir() or not all(p.is_dir() for p in args.workspace):
    parser.error("Account home and workspace directories must exist")
args.home.mkdir(mode=0o700, exist_ok=True, parents=True)
path = args.home / "routes.json"
routes = json.loads(path.read_text(encoding="utf8")) if path.exists() else []
if any(r["client"] == args.client and r["account"]["id"] == args.alias for r in routes):
    parser.error("Alias already registered for this client. Edit routes.json to change it.")
routes.append(dict(client=args.client, account=dict(id=args.alias, home=str(args.account_home.resolve())),
                   workspaces=[str(p.resolve()) for p in args.workspace],
                   command=[sys.executable, "-u", str(adapter.resolve())]))
tmp = path.with_suffix(".tmp")
with tmp.open("x", encoding="utf8") as out:
    json.dump(routes, out, indent=2, ensure_ascii=False)
    out.write("\n")
tmp.replace(path)
print(path)

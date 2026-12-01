"""Dev-only harness for the panel page: serves view/ top-level with shim.js standing in
for the workbench, backed by an in-process kernel on recorded fixtures (no network, no keys).
Run: python3 tests/capability_mesh/dev_view/serve.py [--empty] [--port N]  then open http://127.0.0.1:8765/
--empty starts with no accounts (the first-run screens); ?scheme=dark on the page URL shows the dark theme."""
import json, sys, time, tempfile
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "tests/capability_mesh"))
from helpers import standalone_kernel, add_fal, fal_rodin_routes, RODIN  # noqa
from mesh_kernel.api import call_model_tool, call_panel
from mesh_kernel.errors import MeshError
HERE = Path(__file__).resolve().parent
VIEW = REPO / "plugins/capability-mesh/view"
project = Path(tempfile.mkdtemp(prefix="demo-proj-"))
import io, math, struct, wave
_buf = io.BytesIO()
with wave.open(_buf, "wb") as w:
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
    w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * 440 * i / 8000))) for i in range(8000)))
WAV = _buf.getvalue()
routes = fal_rodin_routes() + [{"method": "POST", "url": "https://api.example-llm.test/v1/audio/speech", "body_bytes": WAV, "headers": {"Content-Type": "audio/wav"}},{"method": "POST", "url": "https://api.example-llm.test/v1/chat/completions", "json": {"choices": [{"message": {"content": "你好！"}}]}}]
EMPTY = "--empty" in sys.argv
PORT = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else 8765
routes += [  # a DeepSeek account for the add-model wizard (recorded shapes, no network)
    {"method": "GET", "url": "https://api.deepseek.com/v1/models", "json": {"data": [{"id": "deepseek-chat"}, {"id": "deepseek-reasoner"}]}},
    {"method": "GET", "url": "https://api.deepseek.com/user/balance", "json": {"balance_infos": [{"currency": "CNY", "total_balance": "42.50"}]}},
    {"method": "GET", "url": "https://api.example-llm.test/v1/models", "json": {"data": [{"id": "some-model"}, {"id": "tts-demo"}]}},
]
DEMO_HOME = Path(tempfile.mkdtemp(prefix='demo-home-'))
k, _ = standalone_kernel(routes, project=project, real_home=DEMO_HOME)
# a fake, signed-in Codex CLI in the demo HOME: shows "use this account" (the tool's own sign-in)
_tool = DEMO_HOME / "bin/codex"
_tool.parent.mkdir(parents=True)
_tool.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo "codex-cli 0.172.0"; exit 0; fi\n'
                 'if [ "$1" = "login" ] && [ "$2" = "status" ]; then echo "Logged in using ChatGPT"; exit 0; fi\n')
_tool.chmod(0o755)
k.clis.specs["codex"] = {**k.clis.specs["codex"], "sources": [{"kind": "file", "path": "~/bin/codex"}]}
k.schemas.seed("models.dev", "api", "https://models.dev/api.json", {"deepseek": {"models": {
    "deepseek-chat": {"cost": {"input": 0.27, "output": 1.1}, "modalities": {"input": ["text"], "output": ["text"]}},
    "deepseek-reasoner": {"cost": {"input": 0.55, "output": 2.19}, "modalities": {"input": ["text"], "output": ["text"]}}}}})
if EMPTY:
    print("empty", flush=True)
else:
    add_fal(k)
if not EMPTY:
    k.put_credential({"id": "relay", "label": "OpenAI 兼容中转", "adapter": "openai", "kind": "api_key_base_url", "base_url": "https://api.example-llm.test"})
    k.put_route({"id": "think", "title": "推理", "capability": "chat", "members": [{"credential": "relay", "model": "some-model"}]})
    k.put_credential({"id": "codex-sub", "label": "Codex 订阅 1", "adapter": "codex_cli", "kind": "subscription"})
    k.set_spend_guard(enabled=False)
    j = k.submit_job("3d.generate", {"prompt": "一个带铁角的旧木箱", "format": "glb"}, output_dir="Assets/Props/Crate")
    print(k.job_status(j["job_id"], wait_seconds=20)["status"], flush=True)
    k.set_secret("relay", "sk-demo-not-real")
    k.put_route({"id": "voice", "title": "配音", "capability": "audio.speech", "members": [{"credential": "relay", "model": "tts-demo"}]})
    sj = k.submit_job("audio.speech", {"text": "你好", "format": "wav"}, output_dir="Audio")
    print(k.job_status(sj["job_id"], wait_seconds=20)["status"], flush=True)
    k.set_spend_guard(enabled=True, per_call_usd=0.1)
    k.submit_job("3d.generate", {"prompt": "一个木桶"})
    k.propose_adapter({"id": "acme3d", "version": "1.0.0", "base_url": "https://api.acme3d.example", "hosts": ["api.acme3d.example"],
      "capabilities": {"chat": {"request": {"method": "POST", "path": "/chat", "body": {"q": "{{inputs.prompt}}"}}, "result": {"text": "$.answer"}}}}, "来自 acme 文档")
if not EMPTY:
    import time as _time
    for n in (1, 2):
        k.accounts.add("deepseek", f"DeepSeek · 账号 {n}")
        k.set_secret(f"deepseek-{n}", "sk-demo-not-real")
        k.accounts.enable_models(f"deepseek-{n}", [{"model": "deepseek-chat", "capability": "chat"}])
    k.routes.log_switch({"at": _time.time() - 1800, "capability": "chat", "group": "think", "from": "deepseek-1", "from_model": "deepseek-chat",
                         "to": "deepseek-2", "to_model": "deepseek-chat", "kind": "quota", "reason": "quota used up"})
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/": p = "/devview/index.html"
        if p == "/devview/index.html":
            html = (VIEW / "index.html").read_text().replace('<script type="module"', '<script src="/shim.js"></script>\n<script type="module"').replace('href="style.css"', 'href="/view/style.css"').replace('src="js/app.js"', 'src="/view/js/app.js"')
            data = html.encode(); self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers(); self.wfile.write(data); return
        f = (VIEW / p[len("/view/"):]) if p.startswith("/view/") else HERE / p.lstrip("/")
        if not f.is_file(): self.send_response(404); self.end_headers(); return
        data = f.read_bytes(); self.send_response(200)
        self.send_header("Content-Type", TYPES.get(f.suffix, "application/octet-stream"))
        if p.startswith("/view/"):
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src data: blob:; connect-src 'none'; worker-src 'none'; sandbox allow-scripts")
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers(); self.wfile.write(data)
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        try:
            a = req.get("arguments") or {}
            res = call_panel(k, a["method"], a.get("params")) if req["name"] == "panel" else call_model_tool(k, req["name"], a)
            out = {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": False}
        except MeshError as e:
            out = {"content": [{"type": "text", "text": json.dumps({"error": e.to_dict()})}], "isError": True}
        raw = json.dumps(out).encode(); self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(raw)
ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

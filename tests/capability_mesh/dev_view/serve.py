"""Dev-only harness for the panel page: serves view/ top-level with shim.js standing in
for the workbench, backed by an in-process kernel on recorded fixtures (no network, no keys).
Run: python3 tests/capability_mesh/dev_view/serve.py  then open http://127.0.0.1:8765/"""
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
k, _ = standalone_kernel(routes, project=project, real_home=Path(tempfile.mkdtemp(prefix='demo-home-')))
add_fal(k)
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
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src http://127.0.0.1:8765/view/; style-src http://127.0.0.1:8765/view/ 'unsafe-inline'; img-src http://127.0.0.1:8765/view/ data:; media-src data: blob:; connect-src 'none'; worker-src 'none'; sandbox allow-scripts")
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
ThreadingHTTPServer(("127.0.0.1", 8765), H).serve_forever()

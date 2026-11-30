// Page ⇄ workbench JSON-RPC over postMessage (page protocol 1).
const waiting = new Map();
let nextId = 1;
const listeners = {};

window.addEventListener("message", (event) => {
  const m = event.data;
  if (event.source !== window.parent || !m || m.jsonrpc !== "2.0") return;
  if (m.id !== undefined && waiting.has(m.id)) {
    const p = waiting.get(m.id);
    waiting.delete(m.id);
    if (m.error) {
      const err = new Error(m.error.message || "RPC error");
      err.code = m.error.code;
      err.data = m.error.data;
      p.reject(err);
    } else p.resolve(m.result);
    return;
  }
  if (m.method && listeners[m.method]) listeners[m.method].forEach((fn) => fn(m.params || {}));
});

export function on(method, fn) {
  (listeners[method] = listeners[method] || []).push(fn);
}

export function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    waiting.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params: params || {} }, "*");
  });
}

export async function tool(name, args) {
  const res = await request("tools/call", { name, arguments: args || {} });
  const text = (res && res.content && res.content[0] && res.content[0].text) || "null";
  let data;
  try { data = JSON.parse(text); } catch (_e) { data = text; }
  if (res && res.isError) {
    const msg = data && data.error ? data.error.message : String(data);
    const err = new Error(msg);
    err.code = data && data.error ? data.error.code : "error";
    throw err;
  }
  return data;
}

export const panel = (method, params) => tool("panel", { method, params: params || {} });

export async function notify(message, tone = "info") {
  try { await request("ui/notify", { message: String(message).slice(0, 500), tone }); } catch (_e) { console.log(message); }
}

export async function confirm(title, message, confirmLabel, danger = false) {
  try {
    const r = await request("ui/confirm", { title, message: String(message).slice(0, 2000), confirmLabel, danger });
    return !!(r && r.confirmed);
  } catch (_e) { return false; }
}

export async function copy(text) {
  try { await request("ui/copy", { text }); return true; } catch (_e) { return false; }
}

export async function saveState(state) {
  try { await request("ui/setState", { state }); } catch (_e) { /* not essential */ }
}

export function applyTheme(theme) {
  if (!theme) return;
  const root = document.documentElement;
  if (theme.scheme) root.dataset.scheme = theme.scheme;
  for (const [k, v] of Object.entries(theme.tokens || {})) if (typeof v === "string") root.style.setProperty("--" + k, v);
}

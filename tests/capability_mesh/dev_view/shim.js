// Dev-only stand-in for the workbench page protocol, for top-level loading.
window.devlog = [];
const answer = (id, payload) => window.dispatchEvent(new MessageEvent("message", { data: { jsonrpc: "2.0", id, ...payload }, source: window }));
window.postMessage = async (m) => {
  if (!m || m.jsonrpc !== "2.0" || m.id === undefined) return;
  try {
    let result;
    if (m.method === "ui/initialize") result = { protocolVersion: 1, theme: { scheme: new URLSearchParams(location.search).get("scheme") === "dark" ? "dark" : "light", tokens: {} }, locale: "zh-CN", state: null,
      capabilities: { media: new URLSearchParams(location.search).get("media") === "1" } };
    else if (m.method === "tools/call") result = await (await fetch("/rpc", { method: "POST", body: JSON.stringify(m.params) })).json();
    else if (m.method === "ui/notify") { window.devlog.push(m.params); result = {}; }
    else if (m.method === "ui/confirm") result = { confirmed: true };
    else if (m.method === "ui/requestSecret") return answer(m.id, { error: { code: -32601, message: "Method not found" } });
    else result = {};
    answer(m.id, { result });
  } catch (e) { answer(m.id, { error: { code: -32005, message: String(e) } }); }
};

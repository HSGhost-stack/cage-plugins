const pending = new Map();
let nextId = 1;

function sendRequest(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function applyTheme(theme) {
  const tokens = theme?.tokens;
  if (!tokens || typeof tokens !== "object") return;
  const root = document.documentElement;
  for (const [key, value] of Object.entries(tokens)) {
    if (typeof value === "string") {
      root.style.setProperty(`--${key}`, value);
    }
  }
}

window.addEventListener("message", (event) => {
  const msg = event.data;
  if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;
  if (Object.prototype.hasOwnProperty.call(msg, "id")) {
    const entry = pending.get(msg.id);
    if (!entry) return;
    pending.delete(msg.id);
    if (msg.error) entry.reject(new Error(msg.error.message || "Request failed"));
    else entry.resolve(msg.result);
    return;
  }
  if (msg.method === "ui/themeChanged") {
    applyTheme(msg.params);
  } else if (msg.method === "ui/visibilityChanged" && msg.params?.visible) {
    void refreshStatus();
  }
});

const statusBadge = document.getElementById("statusBadge");
const quickLocalesEl = document.getElementById("quickLocales");
const localeSelect = document.getElementById("localeSelect");
const windowCountEl = document.getElementById("windowCount");
const windowListEl = document.getElementById("windowList");
const emptyHintEl = document.getElementById("emptyHint");
const rescanBtn = document.getElementById("rescanBtn");
const errorBox = document.getElementById("errorBox");

const QUICK_OPTIONS = [
  { code: "zh-CN", label: "简体中文" },
  { code: "zh-SG", label: "中文（保留术语）" },
  { code: "zh-TW", label: "繁體中文" },
  { code: "en", label: "English（原版）" }
];

let busy = false;
let currentState = null;

function setError(message) {
  if (!message) {
    errorBox.hidden = true;
    errorBox.textContent = "";
  } else {
    errorBox.hidden = false;
    errorBox.textContent = message;
  }
}

function setBusy(flag) {
  busy = flag;
  rescanBtn.disabled = flag;
  localeSelect.disabled = flag;
  for (const btn of quickLocalesEl.querySelectorAll("button")) {
    btn.disabled = flag;
  }
}

function parseToolResult(res) {
  if (res?.structuredContent && typeof res.structuredContent === "object") {
    return res.structuredContent;
  }
  const text = res?.content?.find((c) => c?.type === "text")?.text;
  if (text) return JSON.parse(text);
  return null;
}

function render(state) {
  currentState = state;
  if (!state) return;

  statusBadge.textContent = state.enabled ? `${state.languageName} · ${state.dictCount} 词条` : "原版英文";
  statusBadge.classList.toggle("off", !state.enabled);

  quickLocalesEl.replaceChildren();
  for (const opt of QUICK_OPTIONS) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `btn${state.locale === opt.code ? " active" : ""}`;
    btn.textContent = opt.label;
    btn.disabled = busy;
    btn.addEventListener("click", () => void switchLocale(opt.code));
    quickLocalesEl.appendChild(btn);
  }

  localeSelect.replaceChildren();
  const options = Array.isArray(state.locales) && state.locales.length
    ? state.locales
    : QUICK_OPTIONS.map((o) => ({ value: o.code, label: o.label }));
  for (const opt of options) {
    const code = opt.value || opt.code;
    const el = document.createElement("option");
    el.value = code;
    el.textContent = opt.label || code;
    if (code === state.locale) el.selected = true;
    localeSelect.appendChild(el);
  }

  const windows = Array.isArray(state.windows) ? state.windows : [];
  windowCountEl.textContent = `${windows.length} 个窗口 · ${state.attachedCount || 0} 个页面已挂载`;
  windowListEl.replaceChildren();
  emptyHintEl.hidden = windows.length > 0;

  for (const win of windows) {
    const li = document.createElement("li");
    li.className = "window-item";

    const left = document.createElement("div");
    const title = document.createElement("div");
    title.className = "window-title";
    const dot = document.createElement("span");
    dot.className = `dot${win.attachedTargets > 0 ? "" : " idle"}`;
    title.appendChild(dot);
    title.appendChild(document.createTextNode(win.label || "Antigravity"));

    const meta = document.createElement("div");
    meta.className = "window-meta";
    const pageTitle = Array.isArray(win.titles) && win.titles.length ? ` · ${win.titles[0]}` : "";
    meta.textContent = `127.0.0.1:${win.port}${pageTitle}`;
    left.appendChild(title);
    left.appendChild(meta);

    const right = document.createElement("span");
    right.className = "muted";
    right.textContent = win.attachedTargets > 0 ? `已挂载 (${win.attachedTargets})` : "等待窗口就绪";

    li.appendChild(left);
    li.appendChild(right);
    windowListEl.appendChild(li);
  }
}

async function refreshStatus() {
  setBusy(true);
  setError("");
  try {
    const res = await sendRequest("tools/call", { name: "langpack_status", arguments: {} });
    render(parseToolResult(res));
  } catch (err) {
    setError(err?.message || "读取状态失败");
  } finally {
    setBusy(false);
  }
}

async function switchLocale(locale) {
  if (!locale || busy) return;
  setBusy(true);
  setError("");
  try {
    const res = await sendRequest("tools/call", { name: "langpack_set_locale", arguments: { locale } });
    const next = parseToolResult(res);
    render(next);
    void sendRequest("ui/notify", {
      message: next?.enabled ? `已切换为 ${next.languageName}` : "已恢复为原版英文",
      tone: "info"
    }).catch(() => {});
  } catch (err) {
    setError(err?.message || "切换语言失败");
  } finally {
    setBusy(false);
  }
}

rescanBtn.addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  setError("");
  try {
    const res = await sendRequest("tools/call", { name: "langpack_rescan", arguments: {} });
    render(parseToolResult(res));
  } catch (err) {
    setError(err?.message || "重新扫描失败");
  } finally {
    setBusy(false);
  }
});

localeSelect.addEventListener("change", () => {
  if (localeSelect.value && localeSelect.value !== currentState?.locale) {
    void switchLocale(localeSelect.value);
  }
});

async function boot() {
  try {
    const init = await sendRequest("ui/initialize", { protocolVersion: 1 });
    applyTheme(init?.theme);
    await refreshStatus();
  } catch (err) {
    setError(err?.message || "初始化失败");
  }
}

void boot();

#!/usr/bin/env node
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";
import { LOCALE_MENU_OPTIONS, SUPPORTED_LOCALES, getLocaleSpec, normalizeLocaleCode } from "./langpack/locales.mjs";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const LANGPACK_DIR = path.join(__dirname, "langpack");
const DICT_DIR = path.join(LANGPACK_DIR, "dict");
const INJECTOR_PATH = path.join(LANGPACK_DIR, "injector.js");
const CUSTOM_CSS_PATH = path.join(DICT_DIR, "custom.css");

const SYNC_INTERVAL_MS = 3000;
const BINDING_NAME = "__agi18n_switch_locale";

const existingNoProxy = process.env.NO_PROXY || process.env.no_proxy || "";
if (!existingNoProxy.includes("127.0.0.1")) {
  process.env.NO_PROXY = existingNoProxy ? `${existingNoProxy},127.0.0.1,localhost` : "127.0.0.1,localhost";
}

function resolveRealHome() {
  const home = os.homedir();
  const match = home.match(/^(.+)\/\.local\/share\/cage\/apps\/[^/]+\/accounts\/[^/]+\/home$/);
  return match ? match[1] : home;
}

const REAL_HOME = resolveRealHome();
const STATE_PATH = path.join(REAL_HOME, ".config", "antigravity-langpack-plugin.json");

function readJsonFile(filePath, fallback = {}) {
  try {
    if (!fs.existsSync(filePath)) return fallback;
    const raw = fs.readFileSync(filePath, "utf8").replace(/^\uFEFF/, "").trim();
    if (!raw) return fallback;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : fallback;
  } catch {
    return fallback;
  }
}

function readState() {
  const raw = readJsonFile(STATE_PATH, {});
  const locale = normalizeLocaleCode(raw.locale || "zh-CN");
  const enabled = locale !== "en" && raw.enabled !== false;
  return { locale, enabled };
}

function writeState(patch = {}) {
  const current = readState();
  const locale = normalizeLocaleCode(patch.locale !== undefined ? patch.locale : current.locale);
  const enabled = patch.enabled !== undefined ? Boolean(patch.enabled) : locale !== "en";
  const next = { locale: enabled ? locale : "en", enabled };
  try {
    fs.mkdirSync(path.dirname(STATE_PATH), { recursive: true });
    fs.writeFileSync(STATE_PATH, `${JSON.stringify(next, null, 2)}\n`, "utf8");
  } catch (err) {
    process.stderr.write(`[antigravity-langpack] write state error: ${err?.message || err}\n`);
  }
  return next;
}

function sanitizeFlatDictionary(obj) {
  const clean = Object.create(null);
  if (!obj || typeof obj !== "object" || Array.isArray(obj)) return clean;
  for (const [k, v] of Object.entries(obj)) {
    if (!k || k.startsWith("_") || typeof v !== "string" || !v.trim()) continue;
    clean[k] = v;
  }
  return clean;
}

function loadMergedDictionary(localeCode) {
  const norm = normalizeLocaleCode(localeCode);
  if (norm === "en") {
    return { spec: getLocaleSpec("zh-CN"), merged: Object.create(null) };
  }
  const spec = getLocaleSpec(norm);
  const fb = spec.fallbackLocale
    ? sanitizeFlatDictionary(readJsonFile(path.join(DICT_DIR, `base.${spec.fallbackLocale}.json`), {}))
    : {};
  const base = sanitizeFlatDictionary(readJsonFile(path.join(DICT_DIR, `base.${spec.code}.json`), {}));
  return { spec, merged: Object.assign(Object.create(null), fb, base) };
}

let cachedLocaleKey = "";
let cachedBundle = null;

function getBundle(state = readState()) {
  const key = `${state.locale}:${state.enabled}`;
  if (cachedBundle && cachedLocaleKey === key) return cachedBundle;

  const { spec, merged } = loadMergedDictionary(state.enabled ? state.locale : "en");
  const customCss = fs.existsSync(CUSTOM_CSS_PATH) ? fs.readFileSync(CUSTOM_CSS_PATH, "utf8") : "";
  const injectorTemplate = fs.readFileSync(INJECTOR_PATH, "utf8");
  const digest = crypto
    .createHash("sha256")
    .update(key)
    .update(JSON.stringify(merged))
    .update(customCss)
    .update(injectorTemplate)
    .digest("hex")
    .slice(0, 10);

  const buildId = `agi18n-${state.enabled ? state.locale : "en"}-${digest}`;
  const payload = {
    buildId,
    locale: state.enabled ? state.locale : "en",
    enabled: state.enabled,
    syncAiOutputLang: false,
    collectUntranslated: false,
    customCss,
    localeOptions: LOCALE_MENU_OPTIONS,
    contextOverrides: spec.contextOverrides,
    patterns: spec.patterns,
    dict: merged
  };

  cachedLocaleKey = key;
  cachedBundle = {
    buildId,
    locale: payload.locale,
    enabled: payload.enabled,
    dictCount: Object.keys(merged).length,
    script: `${injectorTemplate}\nwindow.__AGI18N_BOOT__ && window.__AGI18N_BOOT__(${JSON.stringify(payload)});`
  };
  return cachedBundle;
}

function readDevToolsPort(portFile) {
  try {
    if (!fs.existsSync(portFile)) return 0;
    const firstLine = fs.readFileSync(portFile, "utf8").split(/\r?\n/)[0]?.trim() || "";
    const port = Number.parseInt(firstLine, 10);
    return Number.isInteger(port) && port > 0 && port <= 65535 ? port : 0;
  } catch {
    return 0;
  }
}

function discoverPortSources() {
  const sources = [];
  const seenFiles = new Set();
  const pushSource = (id, label, portFile) => {
    const resolved = path.resolve(portFile);
    if (seenFiles.has(resolved)) return;
    seenFiles.add(resolved);
    const port = readDevToolsPort(resolved);
    if (port > 0) sources.push({ id, label, portFile: resolved, port });
  };

  const homes = new Set([REAL_HOME, os.homedir()]);
  for (const home of homes) {
    const isReal = path.resolve(home) === path.resolve(REAL_HOME);
    const prefix = isReal ? "default" : "current";
    const labelBase = isReal ? "默认窗口" : "当前窗口";
    for (const [suffix, dirName] of [
      ["stable", "Antigravity"],
      ["insiders", "Antigravity - Insiders"],
      ["ide", "Antigravity IDE"]
    ]) {
      pushSource(
        `${prefix}:${suffix}`,
        suffix === "stable" ? labelBase : `${labelBase} (${dirName})`,
        path.join(home, ".config", dirName, "DevToolsActivePort")
      );
    }
  }

  // Scan isolated account home folders under ~/.local/share/cage/apps/*/accounts/*/home
  const appsRoot = path.join(REAL_HOME, ".local", "share", "cage", "apps");
  try {
    if (fs.existsSync(appsRoot)) {
      for (const appEntry of fs.readdirSync(appsRoot, { withFileTypes: true })) {
        if (!appEntry.isDirectory()) continue;
        const accountsDir = path.join(appsRoot, appEntry.name, "accounts");
        if (!fs.existsSync(accountsDir)) continue;
        for (const accEntry of fs.readdirSync(accountsDir, { withFileTypes: true })) {
          if (!accEntry.isDirectory()) continue;
          const accHome = path.join(accountsDir, accEntry.name, "home");
          for (const [suffix, dirName] of [
            ["stable", "Antigravity"],
            ["insiders", "Antigravity - Insiders"],
            ["ide", "Antigravity IDE"]
          ]) {
            pushSource(
              `account:${appEntry.name}:${accEntry.name}:${suffix}`,
              `账号 ${accEntry.name.slice(0, 8)}`,
              path.join(accHome, ".config", dirName, "DevToolsActivePort")
            );
          }
        }
      }
    }
  } catch {}

  // Deduplicate by port (keep first label)
  const byPort = new Map();
  for (const src of sources) {
    if (!byPort.has(src.port)) byPort.set(src.port, src);
  }
  return Array.from(byPort.values());
}

async function fetchDevToolsPages(port) {
  if (!port) return [];
  try {
    const res = await fetch(`http://127.0.0.1:${port}/json/list`, { signal: AbortSignal.timeout(1500) });
    if (!res.ok) return [];
    const list = await res.json();
    if (!Array.isArray(list)) return [];
    return list.filter((item) => {
      if (!item?.id || !item?.webSocketDebuggerUrl) return false;
      const url = String(item.url || "");
      if (url.startsWith("devtools://") || url.startsWith("data:") || url.startsWith("about:")) return false;
      if (String(item.title || "").includes("Launchpad")) return false;
      if (item.type === "iframe" || item.type === "webview") {
        return (
          url.startsWith("plugin://swarm--") ||
          /^https?:\/\/(?:127\.0\.0\.1|localhost):\d+\//i.test(url) ||
          url.startsWith("vscode-webview://")
        );
      }
      return item.type === "page";
    });
  } catch {
    return [];
  }
}

const sessions = new Map();
let syncPromise = null;
let syncTimer = null;
let lastSources = [];

function createPersistentSession(target, source, onLocaleRequested, onSubTargetCreated) {
  return new Promise((resolveConn) => {
    let resolved = false;
    const complete = (entry) => {
      if (!resolved) {
        resolved = true;
        resolveConn(entry);
      }
    };
    const openTimer = setTimeout(() => complete(null), 2500);
    openTimer.unref?.();

    try {
      const ws = new WebSocket(target.webSocketDebuggerUrl);
      let seq = 1;
      let docScriptId = "";
      let isWorkbench = target.type === "iframe" || target.type === "webview";
      const callbacks = new Map();

      const callCdp = (method, params = {}) =>
        new Promise((res) => {
          if (ws.readyState !== WebSocket.OPEN) return res(null);
          const id = seq++;
          const t = setTimeout(() => {
            callbacks.delete(id);
            res(null);
          }, 2200);
          t.unref?.();
          callbacks.set(id, (payload) => {
            clearTimeout(t);
            res(payload);
          });
          try {
            ws.send(JSON.stringify({ id, method, params }));
          } catch {
            clearTimeout(t);
            callbacks.delete(id);
            res(null);
          }
        });

      const applyBundle = async () => {
        if (!isWorkbench) return false;
        const { script } = getBundle();
        if (docScriptId) {
          await callCdp("Page.removeScriptToEvaluateOnNewDocument", { identifier: docScriptId });
          docScriptId = "";
        }
        const added = await callCdp("Page.addScriptToEvaluateOnNewDocument", { source: script });
        if (added?.result?.identifier) docScriptId = added.result.identifier;
        const evalRes = await callCdp("Runtime.evaluate", { expression: script, returnByValue: true });
        return Boolean(evalRes && !evalRes.error && !evalRes.result?.exceptionDetails);
      };

      const ensureMounted = async () => {
        if (!isWorkbench) return;
        const { buildId } = getBundle();
        const probe = await callCdp("Runtime.evaluate", {
          expression: '({ b: window.__AGI18N_RUNTIME__ ? window.__AGI18N_RUNTIME__.buildId : "", p: window.__AGI18N_PENDING_LOCALE__ || "" })',
          returnByValue: true
        });
        const val = probe?.result?.result?.value;
        if (val?.p) {
          await callCdp("Runtime.evaluate", { expression: 'window.__AGI18N_PENDING_LOCALE__ = ""' });
          onLocaleRequested?.(val.p);
          return;
        }
        if (val?.b !== buildId) {
          await applyBundle();
        }
      };

      const sessionObj = {
        id: target.id,
        port: source.port,
        sourceId: source.id,
        label: source.label,
        title: target.title || "Workbench",
        type: target.type,
        close() {
          try {
            ws.close();
          } catch {}
        },
        applyBundle,
        ensureMounted
      };

      ws.addEventListener("message", (ev) => {
        try {
          const msg = JSON.parse(String(ev.data));
          if (msg.id && callbacks.has(msg.id)) {
            const fn = callbacks.get(msg.id);
            callbacks.delete(msg.id);
            fn(msg);
          } else if (msg.method === "Runtime.bindingCalled" && msg.params?.name === BINDING_NAME) {
            const requested = String(msg.params.payload || "").trim();
            if (requested) onLocaleRequested?.(requested);
          } else if (msg.method === "Page.frameNavigated" && !msg.params?.frame?.parentId) {
            const t = setTimeout(() => ensureMounted().catch(() => {}), 150);
            t.unref?.();
          } else if (
            msg.method === "Target.targetCreated" &&
            (msg.params?.targetInfo?.type === "iframe" || msg.params?.targetInfo?.type === "webview")
          ) {
            onSubTargetCreated?.();
          }
        } catch {}
      });

      ws.addEventListener("open", async () => {
        clearTimeout(openTimer);
        try {
          await callCdp("Page.enable");
          await callCdp("Runtime.enable");
          if (!isWorkbench) {
            const check = await callCdp("Runtime.evaluate", {
              expression:
                "Boolean(window.location?.protocol === 'vscode-file:' || /^https?:\\/\\/(?:127\\.0\\.0\\.1|localhost):\\d+\\//i.test(window.location?.href || '') || window.electronNative || document.querySelector('[id=\"antigravity.agentSidePanelInputBox\"], body[data-agy-theme], body[data-newux-theme]'))",
              returnByValue: true
            });
            isWorkbench = check?.result?.result?.value === true;
          }
          if (!isWorkbench) {
            ws.close();
            return complete(null);
          }
          if (target.type === "page") {
            callCdp("Target.setDiscoverTargets", { discover: true }).catch(() => {});
          }
          await callCdp("Runtime.addBinding", { name: BINDING_NAME });
          await applyBundle();
          complete(sessionObj);
        } catch {
          try {
            ws.close();
          } catch {}
          complete(null);
        }
      });

      ws.addEventListener("close", () => {
        clearTimeout(openTimer);
        for (const [, fn] of callbacks) fn(null);
        callbacks.clear();
        sessions.delete(target.webSocketDebuggerUrl);
        complete(null);
      });
      ws.addEventListener("error", () => {
        clearTimeout(openTimer);
        complete(null);
      });
    } catch {
      clearTimeout(openTimer);
      complete(null);
    }
  });
}

async function applyLocaleToAll(nextLocale) {
  const updated = writeState({ locale: nextLocale });
  getBundle(updated);
  await Promise.all(Array.from(sessions.values()).map((s) => s.applyBundle().catch(() => {})));
  return updated;
}

async function runSync() {
  const sources = discoverPortSources();
  lastSources = sources;
  const aliveUrls = new Set();

  for (const src of sources) {
    const pages = await fetchDevToolsPages(src.port);
    for (const page of pages) {
      aliveUrls.add(page.webSocketDebuggerUrl);
      const existing = sessions.get(page.webSocketDebuggerUrl);
      if (existing) {
        await existing.ensureMounted().catch(() => {});
        continue;
      }
      const created = await createPersistentSession(
        page,
        src,
        (requested) => {
          void applyLocaleToAll(requested);
        },
        () => {
          const t = setTimeout(() => void syncOnce(), 250);
          t.unref?.();
        }
      );
      if (created) {
        sessions.set(page.webSocketDebuggerUrl, created);
      }
    }
  }

  for (const [url, sess] of Array.from(sessions.entries())) {
    if (!aliveUrls.has(url)) {
      sess.close();
      sessions.delete(url);
    }
  }
}

function syncOnce() {
  if (syncPromise) return syncPromise;
  syncPromise = runSync().finally(() => {
    syncPromise = null;
  });
  return syncPromise;
}

function startSyncLoop() {
  if (syncTimer) return;
  void syncOnce();
  syncTimer = setInterval(() => {
    void syncOnce();
  }, SYNC_INTERVAL_MS);
  syncTimer.unref?.();
}

function stopSyncLoop() {
  if (syncTimer) {
    clearInterval(syncTimer);
    syncTimer = null;
  }
  for (const sess of sessions.values()) sess.close();
  sessions.clear();
}

function buildStatusSnapshot() {
  const state = readState();
  const bundle = getBundle(state);
  const byPort = new Map();
  for (const src of lastSources) {
    byPort.set(src.port, { id: src.id, label: src.label, port: src.port, attachedTargets: 0, titles: [] });
  }
  for (const sess of sessions.values()) {
    const entry = byPort.get(sess.port) || { id: sess.sourceId, label: sess.label, port: sess.port, attachedTargets: 0, titles: [] };
    entry.attachedTargets += 1;
    if (sess.type === "page" && sess.title && !entry.titles.includes(sess.title)) {
      entry.titles.push(sess.title);
    }
    byPort.set(sess.port, entry);
  }
  return {
    locale: state.enabled ? state.locale : "en",
    enabled: state.enabled,
    languageName: state.enabled ? SUPPORTED_LOCALES[state.locale]?.name || state.locale : "English (Default)",
    dictCount: bundle.dictCount,
    windows: Array.from(byPort.values()),
    attachedCount: sessions.size,
    locales: LOCALE_MENU_OPTIONS
  };
}

const TOOLS = [
  {
    name: "langpack_status",
    description: "Show the active display language and detected Antigravity desktop windows.",
    inputSchema: { type: "object", properties: {} },
    _meta: { ui: { visibility: ["model", "app"] } }
  },
  {
    name: "langpack_set_locale",
    description: "Switch the Antigravity UI display language across all open windows immediately.",
    inputSchema: {
      type: "object",
      properties: {
        locale: {
          type: "string",
          description: "Target locale code such as zh-CN, zh-SG, zh-TW, ja, ko, or en."
        }
      },
      required: ["locale"]
    },
    _meta: { ui: { visibility: ["model", "app"] } }
  },
  {
    name: "langpack_rescan",
    description: "Scan for newly opened Antigravity windows and apply the active display language.",
    inputSchema: { type: "object", properties: {} },
    _meta: { ui: { visibility: ["model", "app"] } }
  }
];

async function handleRequest(msg) {
  const params = msg.params || {};
  if (msg.method === "initialize") {
    startSyncLoop();
    return {
      protocolVersion: params.protocolVersion || "2024-11-05",
      capabilities: { tools: {} },
      serverInfo: { name: "antigravity-langpack", version: "0.1.1" }
    };
  }
  if (msg.method === "tools/list") {
    return { tools: TOOLS };
  }
  if (msg.method === "ping") {
    return {};
  }
  if (msg.method === "tools/call") {
    const args = params.arguments || {};
    if (params.name === "langpack_status") {
      await syncOnce();
      const snap = buildStatusSnapshot();
      return { content: [{ type: "text", text: JSON.stringify(snap) }], structuredContent: snap };
    }
    if (params.name === "langpack_set_locale") {
      const targetLocale = String(args.locale || "").trim();
      if (!targetLocale) {
        return { isError: true, content: [{ type: "text", text: "locale is required" }] };
      }
      await applyLocaleToAll(targetLocale);
      await syncOnce();
      const snap = buildStatusSnapshot();
      return { content: [{ type: "text", text: JSON.stringify(snap) }], structuredContent: snap };
    }
    if (params.name === "langpack_rescan") {
      await syncOnce();
      const snap = buildStatusSnapshot();
      return { content: [{ type: "text", text: JSON.stringify(snap) }], structuredContent: snap };
    }
    return { isError: true, content: [{ type: "text", text: `unknown tool: ${params.name}` }] };
  }
  return null;
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", async (line) => {
  const trimmed = line.trim();
  if (!trimmed) return;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    return;
  }
  if (!Object.prototype.hasOwnProperty.call(req, "id")) return;
  try {
    const result = await handleRequest(req);
    const reply =
      result === null
        ? { jsonrpc: "2.0", id: req.id, error: { code: -32601, message: "method not found" } }
        : { jsonrpc: "2.0", id: req.id, result };
    process.stdout.write(`${JSON.stringify(reply)}\n`);
  } catch (err) {
    process.stdout.write(
      `${JSON.stringify({ jsonrpc: "2.0", id: req.id, error: { code: -32000, message: err?.message || "internal error" } })}\n`
    );
  }
});

rl.on("close", () => {
  stopSyncLoop();
  process.exit(0);
});
process.on("SIGTERM", () => {
  stopSyncLoop();
  process.exit(0);
});
process.on("SIGINT", () => {
  stopSyncLoop();
  process.exit(0);
});

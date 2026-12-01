// Small UI kit for the panel: DOM builder, icons and the shared components (buttons,
// switches, badges, empty states, modals, sortable lists, a searchable picker).
import { notify } from "./rpc.js";
import { t } from "./i18n.js";

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else if (k === "html") el.innerHTML = v; // only ever used with the static icon markup below
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

// ---------- icons (inline SVG paths, no external files) ----------
const PATHS = {
  chat: '<path d="M4 5h16v11H8l-4 3z"/>',
  code: '<path d="m9 8-4 4 4 4M15 8l4 4-4 4"/>',
  image: '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 4 4 3-3 4 4"/>',
  edit: '<path d="M4 20h4l10-10-4-4L4 16z"/><path d="m13 7 4 4"/>',
  eye: '<path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="2.8"/>',
  speaker: '<path d="M4 9.5h3.5L12 6v12l-4.5-3.5H4z"/><path d="M15.5 9a4 4 0 0 1 0 6M18 6.5a7.5 7.5 0 0 1 0 11"/>',
  mic: '<rect x="9" y="3.5" width="6" height="11" rx="3"/><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3"/>',
  music: '<path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/>',
  video: '<rect x="3" y="6" width="13" height="12" rx="2"/><path d="m16 10 5-3v10l-5-3z"/>',
  cube: '<path d="m12 3 8 4.5v9L12 21l-8-4.5v-9z"/><path d="m4 7.5 8 4.5 8-4.5M12 12v9"/>',
  layers: '<path d="m12 4 9 5-9 5-9-5z"/><path d="m3 14 9 5 9-5"/>',
  key: '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M16 7l3 3"/>',
  user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>',
  wallet: '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M16 12.5h2M3 9.5h18"/>',
  list: '<path d="M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01"/>',
  inbox: '<path d="M3 13h5l1.5 3h5L16 13h5"/><path d="M5 5h14l2 8v6H3v-6z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  grip: '<circle cx="9" cy="6" r="1"/><circle cx="15" cy="6" r="1"/><circle cx="9" cy="12" r="1"/><circle cx="15" cy="12" r="1"/><circle cx="9" cy="18" r="1"/><circle cx="15" cy="18" r="1"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  check: '<path d="m5 12.5 4.5 4.5L19 7.5"/>',
  alert: '<path d="M12 4 2.5 20h19z"/><path d="M12 10v4M12 17h.01"/>',
  search: '<circle cx="11" cy="11" r="6.5"/><path d="m16 16 4.5 4.5"/>',
  terminal: '<rect x="3" y="4.5" width="18" height="15" rx="2"/><path d="m7 9 3 3-3 3M12.5 15H17"/>',
  globe: '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c2.5 2.6 2.5 14.4 0 17M12 3.5c-2.5 2.6-2.5 14.4 0 17"/>',
  server: '<rect x="4" y="4" width="16" height="7" rx="1.5"/><rect x="4" y="13" width="16" height="7" rx="1.5"/><path d="M8 7.5h.01M8 16.5h.01"/>',
  plug: '<path d="M9 3v5M15 3v5M6 8h12v3a6 6 0 0 1-12 0zM12 17v4"/>',
  refresh: '<path d="M20 11a8 8 0 0 0-14-5l-2 2M4 13a8 8 0 0 0 14 5l2-2"/><path d="M4 4v4h4M20 20v-4h-4"/>',
  trash: '<path d="M4 7h16M9 7V4.5h6V7M6.5 7l1 13h9l1-13"/>',
  swap: '<path d="M7 7h12l-3-3M17 17H5l3 3"/>',
  sparkle: '<path d="M12 3v4M12 17v4M3 12h4M17 12h4M6 6l2.5 2.5M15.5 15.5 18 18M6 18l2.5-2.5M15.5 8.5 18 6"/>',
  arrowUp: '<path d="M12 19V5M6 11l6-6 6 6"/>',
  arrowDown: '<path d="M12 5v14M6 13l6 6 6-6"/>',
};
export function icon(name, cls = "") {
  return h("span", { class: "iwrap " + cls, html: `<svg class="i" viewBox="0 0 24 24" aria-hidden="true">${PATHS[name] || ""}</svg>` });
}
export const CAP_ICON = { chat: "chat", code: "code", "image.generate": "image", "image.edit": "edit", vision: "eye", "audio.speech": "speaker",
  "audio.transcribe": "mic", "audio.music": "music", "video.generate": "video", "3d.generate": "cube" };

// ---------- components ----------
export function btn(label, onclick, opts = {}) {
  const b = h("button", { class: "btn " + (opts.kind || "") + (opts.size ? " " + opts.size : ""), type: "button", title: opts.title, disabled: opts.disabled || null,
    onclick: async (e) => {
      if (b.disabled) return;
      if (opts.busy !== false) b.disabled = true;
      try { await onclick(e); } finally { if (b.isConnected) b.disabled = !!opts.disabled; }
    } }, opts.icon ? icon(opts.icon) : null, label);
  return b;
}
export function switchEl(checked, onchange, label, opts = {}) {
  const input = h("input", { type: "checkbox", checked, disabled: opts.disabled || null, onchange: () => onchange(input.checked, input) });
  return h("label", { class: "switch", title: opts.title }, input, h("span", { class: "track" }), label ? h("span", {}, label) : null);
}
export function help(text) {
  return h("span", { class: "help", tabindex: "0", "data-tip": text, "aria-label": text }, "?");
}
export function badge(kind, text, cls = "") {
  return h("span", { class: `badge ${kind} ${cls}` }, text);
}
export function field(label, input, hint) {
  return h("label", { class: "field" }, h("span", { class: "lbl" }, label), input, hint ? h("small", {}, hint) : null);
}
export function select(options, value, onchange) {
  const s = h("select", { onchange: () => onchange && onchange(s.value) },
    options.map(([v, l]) => h("option", { value: v, selected: v === value ? true : null }, l)));
  return s;
}
export function empty(art, title, text, actions, compact = false) {
  if (compact) return h("div", { class: "empty compact" }, icon(art), h("p", {}, text), actions || null);
  return h("div", { class: "empty" }, h("div", { class: "art" }, icon(art)), h("h2", {}, title), text ? h("p", {}, text) : null,
    actions ? h("div", { class: "row", style: "justify-content:center;gap:8px" }, actions) : null);
}
export function pageHead(title, sub, actions) {
  return h("div", { class: "head" }, h("div", {}, h("h1", {}, title), sub ? h("p", {}, sub) : null), actions ? h("div", { class: "row" }, actions) : null);
}
export async function guard(fn) {
  try { return await fn(); } catch (e) { notify(e.message || String(e), "error"); return undefined; }
}
export const usd = (n) => {
  const v = Number(n) || 0;
  return v > 0 && v < 0.01 ? v.toFixed(4) : v.toFixed(2);
};
export function priceText(p) {
  if (!p) return "";
  if (p.usd !== undefined) return t("price.perUnit", { usd: usd(p.usd), unit: t("unit." + (p.unit || "call")) });
  if (p.in_mtok !== undefined) return t("price.tokens", { i: trimNum(p.in_mtok), o: trimNum(p.out_mtok) });
  return "";
}
function trimNum(n) { const v = Number(n) || 0; return v >= 10 ? v.toFixed(0) : String(Number(v.toFixed(3))); }

// ---------- modal ----------
export function modal({ title, wide, body, foot, onClose, steps }) {
  const close = () => { back.remove(); document.removeEventListener("keydown", esc); if (onClose) onClose(); };
  const esc = (e) => { if (e.key === "Escape") close(); };
  const mbody = h("div", { class: "mbody" });
  const mfoot = h("div", { class: "mfoot" });
  const titleEl = h("h2", {}, title);
  const stepsEl = h("div", { class: "steps" });
  const box = h("div", { class: "modal" + (wide ? " wide" : ""), role: "dialog", "aria-modal": "true" },
    h("div", { class: "mhead" }, titleEl, h("button", { class: "btn ghost icon", type: "button", "aria-label": t("common.close"), onclick: close }, icon("x"))),
    steps ? stepsEl : null, mbody, mfoot);
  const back = h("div", { class: "modal-back", onmousedown: (e) => { if (e.target === back) close(); } }, box);
  document.body.append(back);
  document.addEventListener("keydown", esc);
  const api = {
    close, box, body: mbody, foot: mfoot,
    set(content, actions) {
      mbody.textContent = ""; mbody.append(...[content].flat().filter(Boolean));
      mfoot.textContent = ""; mfoot.append(...[actions].flat().filter(Boolean));
      mfoot.style.display = mfoot.childNodes.length ? "" : "none";
    },
    title(text) { titleEl.textContent = text; },
    steps(list, at) {
      stepsEl.textContent = "";
      list.forEach((s, i) => stepsEl.append(h("div", { class: "step" + (i === at ? " on" : i < at ? " done" : "") },
        h("span", { class: "n" }, i < at ? "✓" : String(i + 1)), h("span", { class: "ellipsis" }, s))));
    },
  };
  if (body) api.set(body, foot);
  return api;
}

// ---------- sortable list (drag by the handle; the arrow buttons do the same) ----------
export function sortable(container, items, render, onorder) {
  let dragFrom = -1;
  const draw = () => {
    container.textContent = "";
    items.forEach((it, i) => {
      const handle = h("span", { class: "handle", title: t("common.drag") }, icon("grip"));
      const el = render(it, i, {
        handle,
        up: i > 0 ? () => move(i, i - 1) : null,
        down: i < items.length - 1 ? () => move(i, i + 1) : null,
      });
      el.draggable = false;
      handle.addEventListener("mousedown", () => { el.draggable = true; });
      el.addEventListener("dragstart", (e) => { dragFrom = i; el.classList.add("drag"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", String(i)); });
      el.addEventListener("dragend", () => { el.draggable = false; el.classList.remove("drag"); });
      el.addEventListener("dragover", (e) => { if (dragFrom < 0) return; e.preventDefault(); el.classList.add("over"); });
      el.addEventListener("dragleave", () => el.classList.remove("over"));
      el.addEventListener("drop", (e) => { e.preventDefault(); el.classList.remove("over"); if (dragFrom >= 0 && dragFrom !== i) move(dragFrom, i); dragFrom = -1; });
      container.append(el);
    });
  };
  const move = (from, to) => {
    const [x] = items.splice(from, 1);
    items.splice(to, 0, x);
    draw();
    onorder(items.slice());
  };
  draw();
  return { redraw: draw };
}

// ---------- searchable picker ----------
export function combo(placeholder, options, onpick) {
  // options: [{label, sub, value, right}]
  const input = h("input", { type: "search", placeholder, autocomplete: "off" });
  const pop = h("div", { class: "pop", style: "display:none" });
  const wrap = h("div", { class: "combo" }, input, pop);
  const draw = () => {
    const q = input.value.trim().toLowerCase();
    const hits = options.filter((o) => !q || (o.label + " " + (o.sub || "")).toLowerCase().includes(q)).slice(0, 80);
    pop.textContent = "";
    if (!hits.length) pop.append(h("div", { class: "opt muted" }, t("common.noMatch")));
    for (const o of hits) {
      pop.append(h("div", { class: "opt", onmousedown: (e) => { e.preventDefault(); pop.style.display = "none"; input.value = ""; onpick(o.value); } },
        h("span", { class: "grow ellipsis" }, h("b", {}, o.label), o.sub ? h("span", { class: "muted" }, "  " + o.sub) : null),
        o.right ? h("span", { class: "muted small" }, o.right) : null));
    }
  };
  input.addEventListener("focus", () => { draw(); pop.style.display = ""; });
  input.addEventListener("input", draw);
  input.addEventListener("blur", () => setTimeout(() => { pop.style.display = "none"; }, 120));
  return wrap;
}

export function flash(el) {
  el.classList.remove("hl");
  void el.offsetWidth;
  el.classList.add("hl");
  el.scrollIntoView({ block: "center", behavior: "smooth" });
}

export function savedMark() {
  const el = h("span", { class: "saved" }, icon("check"), " ", t("common.saved"));
  let timer = 0;
  el.show = () => { el.classList.add("show"); clearTimeout(timer); timer = setTimeout(() => el.classList.remove("show"), 1400); };
  return el;
}

export function vendorMark(id, title) {
  // a coloured initial per vendor: recognisable without shipping any logo files
  const colors = ["#3a6fe2", "#7c4dff", "#0f9d8a", "#e0762b", "#d6336c", "#2f9e44", "#1c7ed6", "#9c6644", "#5f3dc4", "#c2255c"];
  let hsh = 0;
  for (const ch of String(id)) hsh = (hsh * 31 + ch.charCodeAt(0)) >>> 0;
  const letter = (String(title || id).match(/[A-Za-z0-9一-鿿]/) || ["?"])[0].toUpperCase();
  return h("span", { class: "vmark", style: `background:${colors[hsh % colors.length]}` }, letter);
}

export function when(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const now = new Date();
  const hm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  if (d.toDateString() === now.toDateString()) return t("time.today", { t: hm });
  return `${d.toLocaleDateString([], { month: "numeric", day: "numeric" })} ${hm}`;
}

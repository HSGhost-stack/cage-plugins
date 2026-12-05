import { applyTheme, confirm, copy, notify, on, panel, request, saveState } from "./rpc.js";
import { isZh, setLocale, t } from "./i18n.js";
import { CAP_ICON, badge, btn, empty, field, flash, guard, h, help, icon, pageHead, priceText, select, sortable, switchEl, usd, vendorMark, when } from "./ui.js";
import { openConnect, openWizard } from "./wizard.js";
import { orderEditor } from "./order.js";
import { dataUrlToBytes, mountViewer } from "./viewer3d.js";

const PAGES = ["models", "accounts", "spend", "jobs", "review"];
const LEGACY_PAGE = { caps: "models", routes: "models", creds: "accounts" };
const NAV_ICON = { models: "layers", accounts: "user", spend: "wallet", jobs: "list", review: "inbox" };
const VIEWABLE_3D = ["glb", "gltf", "obj"];
export const S = { page: "models", jobFilter: "all", selectedJob: null, timer: null, media: false, status: null, vendors: null,
  hostVisible: true, docVisible: true, onVisible: null, reviewCount: 0, heldCount: 0, openOrder: new Set(), tests: {}, focus: null };
const visible = () => S.hostVisible && S.docVisible;
export const capName = (c) => t("cap." + c);
export const platform = () => (S.status && S.status.transport && S.status.transport.name) === "platform";

export async function loadVendors(force) {
  if (!S.vendors || force) S.vendors = await panel("vendors", force ? { refresh: true } : {});
  return S.vendors;
}
export function vendorTitle(v) {
  if (!v) return "";
  return (isZh() && v.title_zh) || v.title || v.id;
}
export async function loadStatus() {
  if (!S.status) S.status = await panel("status");
  return S.status;
}

// ---------- navigation ----------
function renderNav() {
  const nav = document.getElementById("nav");
  nav.textContent = "";
  nav.append(h("div", { class: "brand" }, h("span", { class: "logo" }, icon("layers")), h("span", {}, "Capability Mesh")));
  for (const p of PAGES) {
    if (p === "review" && !S.reviewCount && S.page !== "review") continue; // only shown while something waits for review
    const count = p === "jobs" ? S.heldCount : p === "review" ? S.reviewCount : 0;
    nav.append(h("button", { class: p === S.page ? "active" : "", type: "button", onclick: () => go(p), title: t("nav." + p) },
      icon(NAV_ICON[p]), h("span", { class: "grow lbl" }, t("nav." + p)), h("span", { class: "count" }, count ? String(count) : "")));
  }
}

// Blob URLs of played media: revoked once their element has left the page
function sweepBlobs() {
  S.blobs = (S.blobs || []).filter((b) => {
    if (b.el.isConnected) return true;
    URL.revokeObjectURL(b.url);
    return false;
  });
}
setInterval(sweepBlobs, 10000);

export async function go(page, opts = {}) {
  page = LEGACY_PAGE[page] || page;
  if (!PAGES.includes(page)) page = "models";
  S.page = page;
  S.focus = opts.focus || null;
  saveState({ page });
  clearInterval(S.timer);
  renderNav();
  const main = document.getElementById("main");
  main.textContent = "";
  sweepBlobs();
  S.onVisible = null;
  const box = h("div", { class: "page" }, h("p", { class: "muted" }, t("common.loading")));
  main.append(box);
  await guard(() => RENDER[page](box));
}
export const refresh = () => go(S.page, { focus: S.focus });

function setHeld(n) { if (S.heldCount !== n) { S.heldCount = n; renderNav(); } }
function setReview(cat) {
  const n = cat ? (cat.drafts || []).length + (cat.pending_hosts || []).length : 0;
  if (S.reviewCount !== n) { S.reviewCount = n; renderNav(); }
}
async function refreshCounts() {
  const held = await guard(() => panel("jobs.list", { status: "needs_confirmation", limit: 50 }));
  if (held) setHeld(held.length);
  const cat = await guard(() => panel("catalog.status"));
  if (cat) setReview(cat);
}
function setVisibility(hostVisible, docVisible) {
  const was = visible();
  if (hostVisible !== undefined) S.hostVisible = hostVisible;
  if (docVisible !== undefined) S.docVisible = docVisible;
  if (!was && visible()) {
    if (S.onVisible) S.onVisible();
    else refreshCounts();
  }
}

// ---------- page: models ----------
async function renderModels(page) {
  const [view] = await Promise.all([panel("models.view"), loadVendors(true), loadStatus()]);
  page.textContent = "";
  const add = (cap) => openWizard({ capability: cap, onFinish: refresh });
  page.append(pageHead(t("models.title"), t("models.sub"), [btn(t("models.add"), () => add(), { kind: "primary", icon: "plus" })]));
  const used = view.capabilities.filter((c) => c.members.length || c.plans.length);
  if (!used.length) {
    const box = empty("layers", view.accounts ? t("models.emptyAccounts") : t("models.emptyTitle"), t("models.emptyText"),
      [btn(view.accounts ? t("models.pickModels") : t("models.add"), () => (view.accounts ? go("accounts") : add()), { kind: "primary", size: "lg", icon: view.accounts ? "user" : "plus" })]);
    const ways = h("div", { class: "ways" },
      [["key", "way.key"], ["user", "way.sub"], ["terminal", "way.cli"]].map(([ic, k]) => h("div", { class: "way" }, h("b", {}, icon(ic), t(k + ".t")), h("span", {}, t(k + ".d")))));
    box.insertBefore(h("div", { class: "ways-wrap" }, h("div", { class: "muted small" }, t("models.ways")), ways), box.lastChild); // the three ways first, then the button
    page.append(box);
    return;
  }
  const list = h("div", { class: "stack" });
  for (const c of used) list.append(capCard(c, add));
  const rest = view.capabilities.filter((c) => !used.includes(c));
  if (rest.length) {
    const more = h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", { class: "grow" }, t("models.more")), h("span", { class: "muted small" }, t("models.moreSub"))),
      h("div", { class: "card-body" }, h("div", { class: "mrows" }, rest.map((c) => h("div", { class: "mrow" },
        h("span", { class: "capicon" }, icon(CAP_ICON[c.capability])), h("div", { class: "grow" }, h("div", { class: "name" }, capName(c.capability)), h("div", { class: "muted small" }, t("capd." + c.capability))),
        btn(t("models.addFor"), () => add(c.capability), { size: "sm", icon: "plus" }))))));
    list.append(more);
  }
  page.append(list);
}

function capCard(c, add) {
  const cap = c.capability;
  const rows = h("div", { class: "mrows" });
  c.members.forEach((m, i) => {
    const st = m.state && m.state !== "ok" ? stateBadge({ state: m.state, until: m.until, detail: m.detail }) : null;
    rows.append(h("div", { class: "mrow" + (m.state && !["ok", "cooling"].includes(m.state) ? " off" : "") },
      h("span", { class: "rank" + (i ? " backup" : "") }, i ? t("models.backup", { n: i }) : t("models.preferred")),
      h("span", { class: "name ellipsis" }, m.model || t("models.cliDefault")),
      h("button", { class: "chip btnish", type: "button", title: t("models.toAccount"), onclick: () => go("accounts", { focus: m.credential }) }, icon("user"), m.label),
      h("span", { class: "grow" }),
      st, h("span", { class: "price" }, priceText(m.price))));
  });
  if (!c.members.length) rows.append(empty("alert", "", t("models.noneFor", { cap: capName(cap) }), btn(t("models.add"), () => add(cap), { size: "sm", kind: "primary", icon: "plus" }), true));
  const card = h("div", { class: "card", id: "cap-" + cap });
  const open = S.openOrder.has(cap);
  const toggle = h("button", { class: "disclosure" + (open ? " open" : ""), type: "button" }, icon("chevron"), t("order.toggle"));
  const holder = h("div");
  const body = h("div", { class: "card-body" }, rows);
  const draw = () => {
    holder.textContent = "";
    const open = S.openOrder.has(cap);
    if (open) holder.append(orderEditor(c, { onChanged: refresh, onAdd: () => add(cap) }));
    body.style.display = open ? "none" : ""; // the editor's own list replaces the rows while it is open
    toggle.classList.toggle("open", open);
  };
  toggle.addEventListener("click", () => { if (S.openOrder.has(cap)) S.openOrder.delete(cap); else S.openOrder.add(cap); draw(); });
  const plan = c.group && c.plans.length > 1 ? h("span", { class: "chip" }, t("order.plan"), ": ", c.group.title || c.group.id) : null;
  card.append(
    h("div", { class: "card-head" }, h("span", { class: "capicon" }, icon(CAP_ICON[cap])),
      h("div", { class: "grow" }, h("h2", {}, capName(cap)), h("div", { class: "muted small" }, t("capd." + cap))),
      plan, h("span", { class: "muted small" }, c.members.length ? t("models.count", { n: c.members.length }) : ""),
      c.group ? h("span", { class: "chip" }, t("mode." + c.group.mode)) : null),
    body,
    h("div", { class: "card-foot" }, toggle, h("span", { class: "grow" }), btn(t("models.addFor"), () => add(cap), { kind: "ghost", size: "sm", icon: "plus" })),
    holder);
  draw();
  return card;
}

export function stateBadge(a) {
  const s = a.state;
  if (s === "ok") return badge("ok", t("state.ok"));
  if (s === "disabled") return badge("", t("state.disabled"));
  if (s === "quota_exhausted") return badge("warn", a.until ? t("state.quotaUntil", { t: when(a.until) }) : t("state.quota_exhausted"));
  if (s === "cooling") return badge("warn", t("state.cooling"));
  if (["node_pending", "login_expired", "untested", "unknown", "unchecked"].includes(s)) return badge("warn", t("state." + s));
  return badge("err", t("state." + s) || s);
}

// ---------- page: accounts ----------
async function renderAccounts(page) {
  const [data, clis] = await Promise.all([panel("accounts.list"), panel("clis.list"), loadVendors(true), loadStatus()]);
  const nodes = platform() ? (await guard(() => panel("egress.nodes"))) || [] : [];
  page.textContent = "";
  page.append(pageHead(t("acct.title"), t("acct.sub"), [btn(t("models.add"), () => openWizard({ onFinish: refresh }), { kind: "primary", icon: "plus" })]));
  page.append(cliSection(clis, data.accounts));
  page.append(h("div", { class: "spacer" }));
  if (!data.accounts.length) {
    page.append(empty("user", t("acct.emptyTitle"), t("acct.emptyText"), [btn(t("models.add"), () => openWizard({ onFinish: refresh }), { kind: "primary", icon: "plus" })]));
    return;
  }
  const byVendor = new Map();
  for (const a of data.accounts) {
    if (!byVendor.has(a.vendor)) byVendor.set(a.vendor, []);
    byVendor.get(a.vendor).push(a);
  }
  const list = h("div", { class: "stack" });
  for (const [vid, accts] of byVendor) {
    const v = (S.vendors || []).find((x) => x.id === vid) || { id: vid, ...(data.vendors[vid] || { title: vid }) };
    const box = h("div", { class: "vendor" });
    box.append(h("div", { class: "vhead" }, vendorMark(vid, vendorTitle(v)), h("h2", {}, vendorTitle(v)), h("span", { class: "muted small" }, t("vgroup." + (v.group || "other"))),
      accts.length > 1 ? h("span", { class: "muted small" }, "· " + t("acct.inOrder")) : null));
    const holder = h("div", { class: "stack tight" });
    sortable(holder, accts, (a, i, ctl) => accountCard(a, v, i, ctl, nodes), async (ordered) => {
      await guard(() => panel("accounts.reorder", { ids: ordered.map((a) => a.id) }));
      notify(t("acct.reordered"));
    });
    box.append(holder);
    list.append(box);
  }
  page.append(list);
  // balances the vendor reports (DeepSeek, OpenRouter, SiliconFlow): read when missing or
  // older than 10 minutes, in the background
  for (const a of data.accounts) {
    const b = (a.usage || {}).balance;
    if (!a.balance_supported || a.enabled === false || a.state !== "ok" || (b && Date.now() / 1000 - (b.read_at || 0) < 600)) continue;
    panel("credentials.balance", { id: a.id }).then((r) => {
      const el = document.querySelector(`#acct-${CSS.escape(a.id)} .bal`);
      if (r && el) el.textContent = balanceText(r);
    }).catch(() => {});
  }
  if (S.focus) {
    const el = document.getElementById("acct-" + S.focus);
    if (el) setTimeout(() => flash(el), 50);
  }
}

function cliSection(clis, accounts) {
  const box = h("div", { class: "stack tight" });
  const shown = clis.filter((c) => c.headless);
  if (!shown.length) return box;
  box.append(h("div", { class: "row" }, h("h2", {}, t("cli.section")), help(t("cli.sectionHelp"))));
  const grid = h("div", { class: "clis" });
  let polling = false;
  for (const c of shown) {
    const vendor = (S.vendors || []).find((v) => v.cli && v.cli.name === c.name);
    const added = accounts.filter((a) => a.cli === c.name).length;
    const best = c.selected;
    const ok = best && best.meets_minimum;
    const inst = c.install || {};
    const card = h("div", { class: "cli" });
    card.append(h("div", { class: "row" }, icon("terminal"), h("b", { class: "grow" }, c.title),
      inst.state === "running" ? badge("info", t("cli.installingShort"))
        : ok ? badge("ok", t("cli.installed", { v: best.version || "?" }))
          : c.outdated ? badge("warn", t("cli.tooOld", { v: (best && best.version) || "?" })) : badge("", t("cli.missing"))));
    if (inst.state === "running") {
      polling = true;
      const total = inst.total || 0, done = inst.downloaded || 0;
      const pct = total ? Math.min(100, Math.round((done / total) * 100)) : 0;
      card.append(h("div", { class: "bar" + (total ? "" : " indet") }, h("div", { style: `width:${pct}%` })),
        h("div", { class: "row small muted" }, h("span", { class: "grow" },
          inst.phase === "verify" ? t("cli.verifying") : inst.phase === "extract" ? t("cli.extracting")
            : t("cli.downloading", { host: inst.host || "", mb: (done / 1048576).toFixed(1), total: total ? (total / 1048576).toFixed(1) + " MB" : t("cli.unknownSize") })),
        btn(t("common.cancel"), async () => { await guard(() => panel("clis.install_cancel", { name: c.name })); }, { size: "sm", kind: "ghost" })));
    } else if (inst.state === "failed") {
      card.append(h("div", { class: "note err small" }, t("cli.failed", { e: inst.error || "" })));
    } else if (inst.state === "cancelled") {
      card.append(h("div", { class: "muted small" }, t("cli.cancelled")));
    }
    const vc = vendor && vendor.cli;
    if (ok && vc && vc.shared_account) card.append(h("div", { class: "small" }, badge("info", t("cli.sharedInUse"))));
    else if (ok && vc && vc.existing_login) card.append(h("div", { class: "small" }, badge("ok", t("cli.loggedIn"))));
    if (ok) card.append(h("div", { class: "muted small" }, added ? t("cli.addedN", { n: added }) : t("cli.notAdded")));
    else if (!c.missing && c.outdated) card.append(h("div", { class: "muted small" }, t("cli.needVersion", { v: c.min_version })));
    else card.append(h("div", { class: "muted small" }, t("cli.missingHint")));
    const actions = h("div", { class: "row wrap" });
    if (ok && vendor && vc && vc.existing_login && !vc.shared_account) {
      actions.append(btn(t("wiz.useThis"), () => openWizard({ vendor: vendor.id, onFinish: refresh }), { kind: "primary", size: "sm", icon: "check" }));
    } else if (ok && vendor) {
      actions.append(btn(added ? t("cli.addAnother") : t("cli.addAsAccount"), () => openWizard({ vendor: vendor.id, onFinish: refresh }), { kind: added ? "" : "primary", size: "sm", icon: "plus" }));
    }
    if (!ok && c.can_install_private && inst.state !== "running") {
      actions.append(btn(inst.state === "failed" ? t("cli.retry") : t("cli.install", { v: c.private_version }), async () => {
        await guard(() => panel("clis.install", { name: c.name }));
        refresh();
      }, { kind: "primary", size: "sm" }));
    }
    if (!ok && c.market_plugin) actions.append(h("span", { class: "muted small" }, t("cli.marketHint", { p: c.market_plugin })));
    if (actions.childNodes.length) card.append(actions);
    grid.append(card);
  }
  box.append(grid);
  if (polling) {
    // install progress: re-read every 1.5 s while the page is visible
    S.timer = setInterval(async () => {
      if (!visible() || S.page !== "accounts") return;
      const fresh = await guard(() => panel("clis.list"));
      if (!fresh) return;
      if (!fresh.some((c) => c.install && c.install.state === "running")) { clearInterval(S.timer); refresh(); return; }
      const acc = await guard(() => panel("accounts.list"));
      box.replaceWith(cliSection(fresh, acc ? acc.accounts : accounts));
    }, 1500);
    S.onVisible = refresh;
  }
  return box;
}

function egressText(a, nodes) {
  const eg = a.egress || {};
  if (eg.mode === "node") {
    const n = nodes.find((x) => x.id === eg.node);
    return n ? `${n.name}${n.region ? " · " + n.region : ""}` : eg.node;
  }
  if (eg.mode === "proxy") return eg.url || t("acct.proxy");
  return t("acct.egressEnv");
}

function accountState(a) {
  const test = S.tests[a.id];
  if (a.state === "ok" && test && test.ok === false) return { state: test.state };
  if (a.state === "ok" && a.oauth && a.oauth.relogin) return { state: "login_expired" };
  return { state: a.state, until: a.state_until, detail: a.state_detail };
}

function accountCard(a, vendor, index, ctl, nodes) {
  const card = h("div", { class: "acct" + (a.enabled === false ? " off" : ""), id: "acct-" + a.id });
  const way = a.shared_login ? t("way.sharedShort") : a.kind === "subscription" ? t("way.subShort") : a.kind === "local" ? t("way.localShort") : t("way.keyShort");
  const nameEl = h("b", {}, a.label || a.id);
  const rename = h("button", { class: "btn ghost icon", type: "button", title: t("acct.rename"), onclick: async () => {
    const input = h("input", { value: a.label || "", style: "width:220px" });
    const done = async (save) => {
      if (save && input.value.trim() && input.value.trim() !== a.label) {
        const r = await guard(() => panel("credentials.put", { credential: { id: a.id, label: input.value.trim() } }));
        if (r) { a.label = input.value.trim(); notify(t("common.saved")); }
      }
      nameEl.textContent = a.label || a.id;
      input.replaceWith(nameEl);
    };
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") done(true); if (e.key === "Escape") done(false); });
    input.addEventListener("blur", () => done(true));
    nameEl.replaceWith(input);
    input.focus(); input.select();
  } }, icon("edit"));
  const st = accountState(a);
  const models = h("div", { class: "chips" }, (a.models_enabled || []).length
    ? a.models_enabled.map((m) => h("button", { class: "chip btnish", type: "button", title: t("acct.toModels"), onclick: () => { S.openOrder.add(m.capability); go("models").then(() => { const el = document.getElementById("cap-" + m.capability); if (el) flash(el); }); } },
      capName(m.capability), " · ", m.model || t("models.cliDefault")))
    : h("span", { class: "muted small" }, t("acct.noModels")));
  const meta = h("div", { class: "meta" },
    h("span", {}, t("acct.egress"), ": ", h("b", {}, egressText(a, nodes))),
    h("span", {}, t("acct.spendToday"), ": ", h("b", {}, "$" + usd(a.spend_today_usd)), " · ", t("acct.spend30"), ": ", h("b", {}, "$" + usd(a.spend_30d_usd))));
  if (a.balance_supported) {
    const bal = (a.usage || {}).balance;
    const balEl = h("span", {}, t("acct.balance"), ": ", h("b", { class: "bal" }, balanceText(bal)), " ");
    balEl.append(h("button", { class: "linkish small", type: "button", onclick: async () => {
      const r = await guard(() => panel("credentials.balance", { id: a.id }));
      if (r) { a.usage = { ...(a.usage || {}), balance: r }; balEl.querySelector("b").textContent = balanceText(r); }
    } }, t("common.refresh")));
    meta.append(balEl);
  }
  const sw = a.last_switch ? h("div", { class: "switchlog" }, icon("swap"), switchText(a)) : null;
  const test = S.tests[a.id];
  const testEl = test ? h("div", { class: "small " + (test.ok ? "ok" : test.ok === false ? "err" : "muted") }, testText(test)) : null;
  const actions = h("div", { class: "actions" },
    switchEl(a.enabled !== false, async (on, input) => {
      const r = await guard(() => panel("credentials.put", { credential: { id: a.id, enabled: on } }));
      if (!r) { input.checked = !on; return; }
      refresh();
    }, t("acct.enabled")),
    btn(t("acct.test"), async () => {
      const r = await guard(() => panel("accounts.test", { id: a.id }));
      if (r) { S.tests[a.id] = r; refresh(); }
    }, { size: "sm", icon: "plug" }),
    btn(t("acct.manageModels"), () => openWizard({ account: a, onFinish: refresh }), { size: "sm", icon: "layers" }),
    a.shared_login ? null : btn(a.kind === "subscription" ? t("acct.relogin") : a.kind === "local" ? t("acct.address") : t("acct.rekey"), () => openConnect(a, { onFinish: refresh }), { size: "sm", icon: a.kind === "subscription" ? "user" : "key" }),
    platform() ? egressPicker(a, nodes) : null,
    h("span", { class: "grow" }),
    btn(t("common.delete"), () => deleteAccount(a), { size: "sm", kind: "ghost danger", icon: "trash" }));
  card.append(
    h("div", { class: "row", style: "align-items:flex-start;gap:4px;flex-direction:column" }, ctl.handle,
      ctl.up ? h("button", { class: "btn ghost icon", type: "button", title: t("common.up"), onclick: ctl.up }, icon("arrowUp")) : null,
      ctl.down ? h("button", { class: "btn ghost icon", type: "button", title: t("common.down"), onclick: ctl.down }, icon("arrowDown")) : null),
    h("div", { class: "main" },
      h("div", { class: "title" }, nameEl, rename, h("span", { class: "chip" }, way), index === 0 ? h("span", { class: "rank" }, t("acct.first")) : h("span", { class: "rank backup" }, t("acct.nth", { n: index + 1 })),
        stateBadge(st)),
      a.state_detail && a.state !== "ok" ? h("div", { class: "muted small" }, a.state_detail) : null,
      a.shared_login ? h("div", { class: "small muted row" }, icon("terminal"), t("acct.sharedNote")) : null,
      a.shared_login && a.vendor === "claude" ? h("div", { class: "small", style: "color:var(--warn)" }, t("wiz.sharedClaude")) : null,
      models, meta, sw, testEl, actions));
  return card;
}

function balanceText(b) {
  if (!b) return t("acct.balanceUnknown");
  if (b.unlimited) return t("acct.balanceUsed", { v: Number(b.used || 0).toFixed(2), c: b.currency || "" });
  if (b.amount === undefined && b.usd !== undefined) return "$" + Number(b.usd).toFixed(2);
  const sym = b.currency === "USD" ? "$" : b.currency === "CNY" ? "¥" : "";
  return `${sym}${Number(b.amount || 0).toFixed(2)}${sym ? "" : " " + (b.currency || "")}`;
}
function switchText(a) {
  const s = a.last_switch;
  const kind = t("fo." + s.kind);
  if (s.from === a.id) return t("acct.switchedAway", { t: when(s.at), why: kind, to: s.to_label || s.to });
  return t("acct.switchedHere", { t: when(s.at), why: kind, from: s.from_label || s.from });
}
export function testText(r) {
  if (r.ok) return "✓ " + t("test.ok");
  return (r.ok === false ? "✕ " : "• ") + t("state." + r.state) + (r.message ? " — " + r.message : "");
}

function egressPicker(a, nodes) {
  const eg = a.egress || {};
  const s = select([["", t("acct.egressEnv")], ...nodes.map((n) => [n.id, `${n.name}${n.region ? " · " + n.region : ""}${n.online ? "" : " (" + t("acct.offline") + ")"}`])],
    eg.mode === "node" ? eg.node : "", async (v) => {
      const r = await guard(() => panel("credentials.put", { credential: { id: a.id, egress: v ? { mode: "node", node: v } : { mode: "env" } } }));
      if (r) { notify(t("common.saved")); refresh(); }
    });
  s.title = t("acct.egress");
  s.style.maxWidth = "200px";
  return s;
}

async function deleteAccount(a) {
  const routes = await guard(() => panel("models.view"));
  const lose = [];
  for (const c of (routes && routes.capabilities) || []) {
    const mine = c.members.filter((m) => m.credential === a.id);
    if (mine.length && mine.length === c.members.length) lose.push(capName(c.capability));
  }
  const uses = [...new Set((a.models_enabled || []).map((m) => capName(m.capability)))];
  let msg = t("common.confirmDelete", { name: a.label || a.id });
  if (uses.length) msg += "\n\n" + t("acct.deleteUses", { caps: uses.join("、") });
  if (lose.length) msg += "\n" + t("acct.deleteLoses", { caps: lose.join("、") });
  if (a.revoke_reminder) msg += "\n\n" + t("revoke.reminder");
  if (!(await confirm(t("common.delete"), msg, t("common.delete"), true))) return;
  // the account's models leave every capability with it (panel accounts.delete)
  const r = await guard(() => panel("accounts.delete", { id: a.id }));
  if (!r) return;
  if (a.revoke_reminder && r.console_url && await confirm(t("revoke.open"), t("revoke.reminder") + "\n" + r.console_url, t("revoke.open"))) openUrl(r.console_url);
  refresh();
}

export function openUrl(url) {
  // only URLs the plugin server checked and rebuilt reach here (sign-in hosts, https:443)
  try { if (new URL(url).protocol !== "https:") return; } catch (_e) { return; }
  request("ui/openUrl", { url }).catch(() => copy(url).then(() => notify(t("common.copied"))));
}

// ---------- page: spend ----------
async function renderSpend(page) {
  const [data, accts] = await Promise.all([panel("spend.get", { days: 30 }), panel("accounts.list"), loadVendors()]);
  const acctName = Object.fromEntries(accts.accounts.map((a) => [a.id, a.label || a.id]));
  const adapterName = (id) => {
    const v = (S.vendors || []).filter((x) => x.adapter === id);
    return v.length === 1 ? vendorTitle(v[0]) : id;
  };
  page.textContent = "";
  const g = data.guard, st = data.stats;
  let pageTz = "";
  try { pageTz = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (_e) { pageTz = ""; }
  if (!g.timezone_set && pageTz) {
    const r = await guard(() => panel("spend.set", { timezone: pageTz }));
    if (r) g.timezone = pageTz;
  }
  page.append(pageHead(t("nav.spend"), t("spend.sub")));
  const total30 = Object.values(st.by_capability || {}).reduce((s, r) => s + (r.usd || 0), 0);
  const calls30 = Object.values(st.by_capability || {}).reduce((s, r) => s + (r.calls || 0), 0);
  page.append(h("div", { class: "tiles" },
    tile(t("spend.today"), "$" + usd(st.today_usd)), tile(t("spend.d30"), "$" + usd(total30)), tile(t("spend.calls30"), String(calls30)),
    tile(t("spend.pending"), "$" + usd(st.pending_usd))));
  page.append(h("div", { class: "spacer" }));
  // the reminder: each control saves at once
  const save = async (patch) => {
    const r = await guard(() => panel("spend.set", { enabled: g.enabled, per_call_usd: g.per_call_usd, per_day_usd: g.per_day_usd, timezone: g.timezone || "Asia/Shanghai", ...patch }));
    if (r) { Object.assign(g, r); notify(t("common.saved")); }
    return r;
  };
  const num = (key) => {
    const input = h("input", { type: "number", step: "0.5", min: "0", value: g[key], style: "width:130px" });
    input.addEventListener("change", async () => {
      const v = Number(input.value);
      if (!(v >= 0)) { input.value = g[key]; return; }
      if (!(await save({ [key]: v }))) input.value = g[key];
    });
    return input;
  };
  const tzIn = h("input", { value: g.timezone || "Asia/Shanghai", style: "width:180px" });
  tzIn.addEventListener("change", async () => { if (!(await save({ timezone: tzIn.value.trim() || "Asia/Shanghai" }))) tzIn.value = g.timezone; });
  const limits = h("div", { class: "fields" }, field(t("spend.perCall"), num("per_call_usd")), field(t("spend.perDay"), num("per_day_usd")), field(t("spend.timezone"), tzIn));
  const syncLimits = () => { limits.style.opacity = g.enabled ? "" : ".55"; };
  page.append(h("div", { class: "card" },
    h("div", { class: "card-head" }, h("div", { class: "grow" }, h("h2", {}, t("spend.guard")), h("div", { class: "muted small" }, t("spend.guardHint"))),
      switchEl(!!g.enabled, async (on, input) => {
        const r = await save({ enabled: on });
        if (!r) input.checked = !on;
        input.parentElement.lastChild.textContent = input.checked ? t("spend.on") : t("spend.off");
        syncLimits();
      }, g.enabled ? t("spend.on") : t("spend.off"))),
    h("div", { class: "card-body" }, limits)));
  syncLimits();
  page.append(h("div", { class: "spacer" }));
  if (!calls30) {
    page.append(empty("wallet", t("spend.emptyTitle"), t("spend.emptyText"), [btn(t("spend.toModels"), () => go("models"), { icon: "layers" })]));
  } else {
    const table = (title, rows, label) => h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, title)),
      h("div", { class: "card-body" }, h("table", {},
        h("tr", {}, h("th", {}, ""), h("th", { class: "num" }, t("spend.calls")), h("th", { class: "num" }, t("spend.usd"))),
        Object.entries(rows).sort((a, b) => b[1].usd - a[1].usd).map(([k, v]) => h("tr", {}, h("td", {}, label(k)), h("td", { class: "num" }, v.calls), h("td", { class: "num" }, "$" + usd(v.usd)))))));
    page.append(h("div", { class: "tables" }, table(t("spend.byCap"), st.by_capability, capName), table(t("spend.byVendor"), st.by_vendor, adapterName),
      table(t("spend.byAccount"), st.by_credential || {}, (x) => acctName[x] || x)));
  }
  if (st.calls_without_price) page.append(h("p", { class: "muted small" }, t("spend.unpriced", { n: st.calls_without_price })));
  if (st.ledger_bad) {
    page.append(h("div", { class: "note warn row" }, h("span", { class: "grow" }, t("spend.ledgerBad", { n: st.ledger_bad })),
      btn(t("spend.repair"), async () => {
        const r = await guard(() => panel("spend.repair_ledger", {}));
        if (r) { notify(t("spend.repaired", { n: (r.events || 0) + (r.pending || 0) })); refresh(); }
      })));
  }
}
function tile(k, v) { return h("div", { class: "tile" }, h("div", { class: "k" }, k), h("div", { class: "v" }, v)); }

// ---------- page: jobs ----------
const FILTERS = { all: null, held: ["needs_confirmation"], running: ["queued", "submitted", "running"], done: ["succeeded"], failed: ["failed", "cancelled"] };
function statusBadge(st) {
  const kind = { succeeded: "ok", failed: "err", cancelled: "", needs_confirmation: "warn", running: "info", submitted: "info", queued: "info" }[st] || "";
  return badge(kind, t("status." + st));
}

async function renderJobs(page) {
  const spend = await guard(() => panel("spend.get", { days: 1 }));
  let alwaysAllow = !(spend && spend.guard && spend.guard.enabled);
  page.textContent = "";
  const listBox = h("div", { class: "joblist" });
  const detail = h("div", { class: "jobdetail" }, h("p", { class: "muted" }, t("jobs.pick")));
  const filters = h("div", { class: "seg" }, Object.keys(FILTERS).map((f) => h("button", { class: S.jobFilter === f ? "on" : "", type: "button", onclick: () => { S.jobFilter = f; go("jobs"); } }, t("jobs." + f))));
  const allowToggle = switchEl(alwaysAllow, async (on, input) => {
    const r = await guard(() => panel("spend.set", { enabled: !on }));
    if (!r) { input.checked = !on; return; }
    alwaysAllow = on;
    if (on) {
      const rel = await guard(() => panel("jobs.confirm_all"));
      notify(rel && rel.count ? t("jobs.alwaysAllowOnReleased", { n: rel.count }) : t("jobs.alwaysAllowOn"));
      drawList();
      if (S.selectedJob) drawDetail();
    } else {
      notify(t("jobs.alwaysAllowOff"));
    }
  }, t("jobs.alwaysAllow"));
  allowToggle.title = t("jobs.alwaysAllowHint");
  page.append(pageHead(t("nav.jobs"), t("jobs.sub"), [allowToggle, filters]));
  const body = h("div", { class: "split" }, listBox, detail);
  page.append(body);
  let any = false;
  const drawList = async () => {
    const jobs = await guard(() => panel("jobs.list", { limit: 100 }));
    if (!jobs) return;
    setHeld(jobs.filter((j) => j.status === "needs_confirmation").length);
    if (!jobs.length && !any) {
      body.replaceWith(empty("list", t("jobs.emptyTitle"), t("jobs.emptyText"), [btn(t("spend.toModels"), () => go("models"), { icon: "layers" })]));
      return;
    }
    any = true;
    const want = FILTERS[S.jobFilter];
    const shown = jobs.filter((j) => !want || want.includes(j.status));
    listBox.textContent = "";
    if (!shown.length) listBox.append(h("p", { class: "muted" }, t("jobs.emptyFilter")));
    for (const j of shown) {
      listBox.append(h("div", { class: "job" + (S.selectedJob === j.job_id ? " sel" : ""), onclick: () => { S.selectedJob = j.job_id; drawList(); drawDetail(); } },
        h("div", { class: "row" }, statusBadge(j.status), h("b", { class: "grow ellipsis" }, capName(j.capability)), h("span", { class: "muted small" }, jobTime(j))),
        j.progress !== undefined && !j.done ? h("div", { class: "bar" }, h("div", { style: `width:${Math.round((j.progress || 0) * 100)}%` })) : null,
        h("div", { class: "muted small ellipsis" }, jobLine(j))));
    }
    if (S.selectedJob && shown.some((j) => j.job_id === S.selectedJob && !j.done)) drawDetail(true);
  };
  let lastDetail = "";
  const drawDetail = async (quiet) => {
    if (!S.selectedJob) return;
    const j = await guard(() => panel("jobs.get", { job_id: S.selectedJob }));
    if (!j) return;
    const sig = JSON.stringify([j.status, j.progress, j.message, (j.files || []).length]);
    if (quiet && sig === lastDetail) return;
    lastDetail = sig;
    detail.textContent = "";
    detail.append(h("div", { class: "row" }, h("h2", { class: "grow" }, capName(j.capability)), statusBadge(j.status)),
      h("div", { class: "muted small" }, `${t("jobs.id")} `, h("span", { class: "mono" }, j.job_id), " · ", jobTime(j)));
    if (j.status === "needs_confirmation") {
      const alwaysBtn = btn(t("jobs.confirmAlways"), async () => {
        const r = await guard(() => panel("spend.set", { enabled: false }));
        if (!r) return;
        alwaysAllow = true;
        const cb = allowToggle.querySelector("input");
        if (cb) cb.checked = true;
        const rel = await guard(() => panel("jobs.confirm_all"));
        notify(rel && rel.count ? t("jobs.alwaysAllowOnReleased", { n: rel.count }) : t("jobs.alwaysAllowOn"));
        drawList();
        drawDetail();
      });
      alwaysBtn.title = t("jobs.alwaysAllowHint");
      detail.append(h("div", { class: "held" }, h("p", {}, j.estimate_usd !== undefined ? t("jobs.heldTitle", { est: usd(j.estimate_usd) }) : t("jobs.heldTitleNoEst"),
        j.hold_reason ? h("span", { class: "muted small", style: "display:block;margin-top:2px" }, j.hold_reason) : null),
        btn(t("jobs.confirm"), async () => { await guard(() => panel("jobs.confirm", { job_id: j.job_id })); drawList(); drawDetail(); }, { kind: "primary" }),
        alwaysBtn,
        btn(t("common.cancel"), async () => { await guard(() => panel("jobs.cancel", { job_id: j.job_id })); drawList(); drawDetail(); })));
    } else if (!j.done) {
      detail.append(h("div", {}, btn(t("jobs.cancel"), async () => { await guard(() => panel("jobs.cancel", { job_id: j.job_id })); drawList(); drawDetail(); }, { size: "sm" })));
    }
    if (j.summary) detail.append(h("p", { style: "margin:0" }, j.summary));
    if (j.message && !j.done && j.status !== "needs_confirmation") detail.append(h("p", { class: "muted", style: "margin:0" }, j.message));
    const facts = [];
    if (j.route) facts.push(`${t("jobs.route")}: ${j.route.credential} · ${j.route.model}`);
    if (j.cost_usd !== undefined && j.cost_usd !== null && j.cost_unpriced) facts.push(`${t("jobs.cost")}: ≥ $${usd(j.cost_usd)} + ${t("common.unknown")}`);
    else if (j.cost_usd !== undefined && j.cost_usd !== null) facts.push(`${t("jobs.cost")}: $${usd(j.cost_usd)}`);
    else if (j.cost_unknown) facts.push(`${t("jobs.cost")}: ${t("common.unknown")}`);
    else facts.push(`${t("jobs.estimate")}: ${j.estimate_usd !== undefined ? "$" + usd(j.estimate_usd) : t("common.unknown")}`);
    detail.append(h("p", { class: "muted small", style: "margin:0" }, facts.join(" · ")));
    if (j.error) detail.append(h("div", { class: "note err small" }, `${t("jobs.error")}: ${j.error.message}`));
    if (j.text) detail.append(h("pre", { class: "text" }, j.text));
    if ((j.files || []).length) {
      detail.append(h("h4", {}, t("jobs.files")));
      for (const f of j.files) detail.append(fileCard(j, f));
    }
    const fails = (j.attempts || []).filter((a) => a.error);
    if (fails.length) detail.append(h("h4", {}, t("jobs.attempts")), h("ul", { class: "small", style: "margin:0;padding-left:18px" }, fails.map((a) => h("li", {}, `${a.credential} ${a.model || ""}: ${a.error.code} — ${a.error.message}`))));
    if ((j.notes || []).length) detail.append(h("h4", {}, t("jobs.notes")), h("ul", { class: "small", style: "margin:0;padding-left:18px" }, j.notes.map((n) => h("li", {}, n))));
  };
  await drawList();
  if (S.selectedJob) drawDetail();
  // polled every 3 s only while the page is visible; paused while hidden, redrawn once on return
  S.timer = setInterval(() => { if (S.page === "jobs" && visible()) drawList(); }, 3000);
  S.onVisible = () => { if (S.page === "jobs") { drawList(); if (S.selectedJob) drawDetail(true); } };
}

function jobTime(j) {
  const ts = j.created_at ? Date.parse(j.created_at) / 1000 : 0;
  return ts ? when(ts) : "";
}
function jobLine(j) {
  // a short line in the page's language; the vendor's own text stays in the detail
  if (j.status === "needs_confirmation") return j.estimate_usd !== undefined ? t("jobs.lineHeld", { est: usd(j.estimate_usd) }) : t("jobs.heldTitleNoEst");
  if (!j.done) return t("jobs.lineRunning", { status: t("status." + j.status), p: j.progress !== undefined ? Math.round(j.progress * 100) + "%" : "" });
  if (j.status === "failed" && j.error) return j.error.message || j.error.code;
  const prim = (j.files || []).find((f) => f.role === "primary") || (j.files || [])[0];
  if (prim) return t("jobs.lineFile", { path: prim.path });
  if (j.text) return t("jobs.lineText", { text: j.text.slice(0, 120) });
  return j.summary || j.job_id;
}

function fileCard(job, f) {
  const box = h("div", { class: "file" });
  box.append(h("div", { class: "fhead" }, h("b", { class: "mono" }, f.path), h("span", { class: "muted small" }, ` ${f.kind} · ${f.format} · ${(f.bytes / 1024).toFixed(0)} KB${f.role !== "primary" ? " · " + f.role : ""}`),
    h("span", { class: "grow" }), btn(t("common.copyPath"), async () => { if (await copy(f.path)) notify(t("common.copied")); }, { size: "sm", kind: "ghost" })));
  const isImage = ["image", "preview", "texture"].includes(f.kind) && ["png", "jpg", "jpeg", "webp", "gif"].includes(f.format);
  const is3d = f.kind === "model" && VIEWABLE_3D.includes(f.format);
  if (isImage || is3d) {
    const slot = h("div", { class: "pslot" });
    const b = btn(t("jobs.preview"), async () => {
      b.remove();
      const p = await guard(() => panel("jobs.preview", { job_id: job.job_id, path: f.path }));
      if (!p) return;
      if (p.too_large) { slot.append(h("p", { class: "muted" }, t("jobs.tooLarge"))); return; }
      if (isImage) { slot.append(h("img", { src: p.data_url, class: "pimg" })); return; }
      const dir = f.path.includes("/") ? f.path.slice(0, f.path.lastIndexOf("/") + 1) : "";
      const resolve = async (uri) => dataUrlToBytes((await panel("jobs.preview", { job_id: job.job_id, path: dir + uri })).data_url);
      try {
        const info = await mountViewer(slot, { format: f.format, bytes: dataUrlToBytes(p.data_url), resolve });
        slot.append(h("p", { class: "muted small" }, `${info.meshes} mesh · ${info.triangles} tris · ${t("jobs.viewerHint")}`));
      } catch (e) { slot.append(h("p", { class: "err" }, e.message)); }
    }, { size: "sm" });
    box.append(b, slot);
  } else if (["audio", "video"].includes(f.kind) && S.media) {
    const slot = h("div", { class: "pslot" });
    const b = btn(t("jobs.play"), async () => {
      b.remove();
      const status = h("p", { class: "muted small" }, t("jobs.loadingMedia", { p: 0 }));
      slot.append(status);
      const parts = [];
      let offset = 0, mime = f.mime || "", done = false;
      while (!done) {
        const c = await guard(() => panel("jobs.preview_chunk", { job_id: job.job_id, path: f.path, offset }));
        if (!c) { status.remove(); return; }
        if (c.too_large) { status.textContent = t("jobs.tooLarge"); return; }
        const bin = atob(c.b64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        parts.push(bytes);
        offset += c.length;
        mime = mime || c.mime;
        done = c.done || c.length === 0;
        status.textContent = t("jobs.loadingMedia", { p: Math.round((offset / Math.max(c.bytes, 1)) * 100) });
      }
      status.remove();
      const url = URL.createObjectURL(new Blob(parts, { type: mime || (f.kind === "audio" ? "audio/mpeg" : "video/mp4") }));
      const el = h(f.kind, { src: url, controls: true, class: f.kind === "video" ? "pvideo" : "paudio" });
      sweepBlobs();
      S.blobs.push({ url, el });
      slot.append(el);
    }, { size: "sm" });
    box.append(b, slot);
  } else if (["audio", "video"].includes(f.kind) || f.kind === "model") {
    box.append(h("p", { class: "muted small", style: "margin:4px 0 0" }, t("jobs.noViewer")));
  }
  return box;
}

// ---------- page: review ----------
function lineDiff(a, b) {
  const A = a ? a.split("\n") : [], B = b ? b.split("\n") : [];
  const n = A.length, m = B.length;
  const L = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = A[i] === B[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (A[i] === B[j]) { out.push([" ", A[i]]); i++; j++; } else if (L[i + 1][j] >= L[i][j + 1]) out.push(["-", A[i++]]); else out.push(["+", B[j++]]);
  }
  while (i < n) out.push(["-", A[i++]]);
  while (j < m) out.push(["+", B[j++]]);
  return out;
}

async function renderReview(page) {
  const cat = await panel("catalog.status");
  setReview(cat);
  page.textContent = "";
  page.append(pageHead(t("nav.review"), t("review.sub")));
  if (!cat.drafts.length && !cat.pending_hosts.length) page.append(empty("inbox", t("review.empty"), t("review.emptyText"), [btn(t("spend.toModels"), () => go("models"))]));
  const list = h("div", { class: "stack" });
  for (const d of cat.drafts) {
    const full = await guard(() => panel("catalog.draft", { draft_id: d.draft_id }));
    const current = await guard(() => panel("catalog.manifest", { id: d.id }));
    const body = h("div", { class: "card-body stack tight" });
    if (d.new_hosts && d.new_hosts.length) body.append(h("div", { class: "chips" }, h("b", {}, t("review.newHosts") + ":"), d.new_hosts.map((x) => badge("warn", x))));
    if (d.note) body.append(h("p", { class: "muted", style: "margin:0" }, `${t("review.note")}: ${d.note}`));
    if (full) {
      const before = current ? JSON.stringify(current, null, 2) : "";
      const after = JSON.stringify(full.manifest, null, 2);
      body.append(h("pre", { class: "diff" }, lineDiff(before, after).filter((x) => x[0] !== " " || !current).map(([s, l]) => h("div", { class: s === "+" ? "add" : s === "-" ? "del" : "" }, `${s} ${l}`))));
    }
    list.append(h("div", { class: "card" },
      h("div", { class: "card-head" }, h("h2", { class: "grow" }, d.id), h("span", { class: "muted small" }, (d.replaces ? t("review.replaces", { v: d.replaces }) : t("review.new")) + " · " + d.created_at)),
      body,
      h("div", { class: "card-foot" }, h("span", { class: "grow" }),
        btn(t("review.reject"), async () => { await guard(() => panel("catalog.reject_draft", { draft_id: d.draft_id })); refreshCounts(); refresh(); }, { kind: "danger", size: "sm" }),
        btn(t("review.approve"), async () => {
          if (await confirm(t("review.approve"), `${d.id}: ${(d.new_hosts || []).join(", ")}`, t("review.approve"))) {
            await guard(() => panel("catalog.approve_draft", { draft_id: d.draft_id })); refreshCounts(); refresh();
          }
        }, { kind: "primary", size: "sm" }))));
  }
  if (cat.pending_hosts.length) {
    list.append(h("div", { class: "card" }, h("div", { class: "card-head" }, h("h2", {}, t("review.hosts"))),
      h("div", { class: "card-body mrows" }, cat.pending_hosts.map((p) => h("div", { class: "mrow" }, h("b", { class: "grow" }, p.host), h("span", { class: "muted small" }, `${p.manifest} (${p.source})`),
        btn(t("review.approve"), async () => { await guard(() => panel("catalog.approve_hosts", { hosts: [p.host] })); refreshCounts(); refresh(); }, { kind: "primary", size: "sm" }))))));
  }
  if ((cat.problems || []).length) list.append(h("div", { class: "note err" }, h("b", {}, t("review.problems")), h("ul", { class: "small" }, cat.problems.map((x) => h("li", {}, x)))));
  page.append(list);
}

const RENDER = { models: renderModels, accounts: renderAccounts, spend: renderSpend, jobs: renderJobs, review: renderReview };

// ---------- start ----------
on("ui/themeChanged", applyTheme);
on("ui/visibilityChanged", (p) => setVisibility(p.visible !== false, undefined));
document.addEventListener("visibilitychange", () => setVisibility(undefined, document.visibilityState !== "hidden"));
try {
  const info = await request("ui/initialize", { protocolVersion: 1 });
  applyTheme(info.theme);
  setLocale(info.locale);
  S.media = !!(info.capabilities && info.capabilities.media);  // the host allows media-src data:/blob: for this page
  const saved = info.state && (LEGACY_PAGE[info.state.page] || info.state.page);
  if (saved && PAGES.includes(saved)) S.page = saved;
} catch (_e) {
  setLocale(navigator.language);
}
await go(S.page);
refreshCounts();  // once at start; the jobs or review page also update their own count

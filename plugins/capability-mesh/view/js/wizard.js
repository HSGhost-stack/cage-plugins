// The add-model wizard: 1 vendor, 2 connect (key through the host's secure window, or
// sign-in, then a connection test), 3 pick models, 4 done. Routing groups, modes and
// switch conditions never appear here: picked models join their capability (the first
// one becomes its default, later ones are backups).
import { notify, panel, request } from "./rpc.js";
import { t } from "./i18n.js";
import { CAP_ICON, badge, btn, field, guard, h, icon, modal, priceText, select, vendorMark } from "./ui.js";
import { S, capName, loadStatus, loadVendors, openUrl, platform, stateBadge, testText, vendorTitle } from "./app.js";

const GROUPS = ["subscription", "api_key", "local", "other"];
const STEPS = () => [t("wiz.s1"), t("wiz.s2"), t("wiz.s3"), t("wiz.s4")];

export async function openWizard(opts = {}) {
  const [vendors, , acctsData] = await Promise.all([
    guard(() => loadVendors(true)),
    guard(() => loadStatus()),
    opts.account || opts.vendor ? Promise.resolve(null) : guard(() => panel("accounts.list")),
  ]);
  if (!vendors) return;
  const W = {
    vendor: null, cred: null, tested: null, models: null, picks: new Set(),
    capability: opts.capability || null, finished: false, fromSaved: false,
    accounts: (acctsData && acctsData.accounts) || [],
  };
  const m = modal({ title: t("wiz.title"), wide: true, steps: true, onClose: () => { if (W.finished || W.cred) opts.onFinish && opts.onFinish(); } });
  if (opts.account) {
    // "manage models" of an existing account: straight to the model list
    W.cred = opts.account;
    W.vendor = vendors.find((v) => v.id === opts.account.vendor) || { id: opts.account.vendor, title: opts.account.label, capabilities: [] };
    m.title(t("wiz.manageTitle", { name: opts.account.label || opts.account.id }));
    return step3(m, W, vendors, true);
  }
  if (opts.vendor) {
    W.vendor = vendors.find((v) => v.id === opts.vendor);
    if (W.vendor) return step2(m, W, vendors);
  }
  step1(m, W, vendors);
}

// ---------- step 1: vendor (or pick an already-saved account) ----------
function step1(m, W, vendors) {
  m.steps(STEPS(), 0);
  const search = h("input", { type: "search", placeholder: t("wiz.search"), style: "width:100%" });
  let onlyCap = !!W.capability;
  const capToggle = W.capability ? h("label", { class: "check small" }, h("input", { type: "checkbox", checked: true, onchange: (e) => { onlyCap = e.target.checked; draw(); } }),
    t("wiz.onlyCap", { cap: capName(W.capability) })) : null;
  const groupsEl = h("div", { class: "vgroups" });
  const vendorById = new Map(vendors.map((v) => [v.id, v]));
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    groupsEl.textContent = "";
    const saved = (W.accounts || []).filter((a) => {
      const v = vendorById.get(a.vendor);
      const caps = (v && v.capabilities) || [];
      if (onlyCap && W.capability && caps.length && !caps.includes(W.capability)) return false;
      if (!q) return true;
      const hay = [a.id, a.label, a.vendor, v && v.title, v && v.title_zh, ...caps.map(capName),
        ...(a.models_enabled || []).map((x) => x.model)].filter(Boolean).join(" ").toLowerCase();
      return hay.includes(q);
    });
    if (saved.length) {
      groupsEl.append(h("div", { class: "stack tight" },
        h("div", { class: "row" }, h("h3", {}, t("wiz.existingAccounts")), h("span", { class: "muted small" }, t("wiz.existingAccountsSub"))),
        h("div", { class: "vgrid" }, saved.map((a) => {
          const v = vendorById.get(a.vendor) || { id: a.vendor, title: a.vendor, capabilities: [] };
          const caps = v.capabilities || [];
          const more = caps.slice(2).map(capName);
          const chips = h("div", { class: "chips" }, caps.slice(0, 2).map((c) => h("span", { class: "chip" }, capName(c))),
            more.length ? h("span", { class: "chip", title: more.join("、") }, "+" + more.length) : null);
          const nModels = (a.models_enabled || []).length;
          const desc = vendorTitle(v) + " · " + (nModels ? t("wiz.enabledN", { n: nModels }) : t("acct.noModels"));
          const mark = a.state && a.state !== "ok" ? stateBadge(a) : badge("info", t("wiz.useSaved"));
          return h("button", { class: "vcard", type: "button", onclick: () => { W.vendor = v; W.cred = a; W.fromSaved = true; step3(m, W, vendors, true); } },
            h("div", { class: "vt" }, vendorMark(v.id, vendorTitle(v)), h("span", { class: "grow ellipsis" }, a.label || a.id)),
            h("div", { class: "vd" }, desc),
            h("div", { class: "vfoot" }, chips, mark));
        }))));
    }
    for (const g of GROUPS) {
      const list = vendors.filter((v) => v.group === g)
        .filter((v) => !onlyCap || v.capabilities.includes(W.capability))
        .filter((v) => !q || [v.id, v.title, v.title_zh, ...(v.capabilities || []).map(capName)].join(" ").toLowerCase().includes(q));
      if (!list.length) continue;
      groupsEl.append(h("div", { class: "stack tight" }, h("div", { class: "row" }, h("h3", {}, t("vgroup." + g)), h("span", { class: "muted small" }, t("vgroupd." + g))),
        h("div", { class: "vgrid" }, list.map((v) => vendorCard(v, () => { W.vendor = v; W.cred = null; W.tested = null; W.fromSaved = false; step2(m, W, vendors); })))));
    }
    if (!groupsEl.childNodes.length) groupsEl.append(h("p", { class: "muted" }, t("common.noMatch")));
  };
  search.addEventListener("input", draw);
  draw();
  m.set([h("div", { class: "stack tight" }, search, capToggle), groupsEl], [btn(t("common.cancel"), () => m.close())]);
  setTimeout(() => search.focus(), 30);
}

function vendorCard(v, onpick) {
  const caps = v.capabilities || [];
  const more = caps.slice(2).map(capName);
  const chips = h("div", { class: "chips" }, caps.slice(0, 2).map((c) => h("span", { class: "chip" }, capName(c))),
    more.length ? h("span", { class: "chip", title: more.join("、") }, "+" + more.length) : null);
  let mark = null;
  if (v.cli) {
    if (v.cli.installed && v.cli.existing_login && !v.cli.shared_account) mark = badge("ok", t("wiz.detectedLoggedIn"));
    else if (v.cli.installed && v.cli.shared_account) mark = badge("info", t("wiz.sharedInUse"));
    else if (v.cli.installed) mark = badge("ok", t("wiz.detected"));
    else if (v.cli.install && v.cli.install.state === "running") mark = badge("info", t("cli.installingShort"));
    else mark = badge("", t("wiz.needsCli"));
  } else if (v.accounts) mark = badge("info", t("wiz.hasAccounts", { n: v.accounts }));
  return h("button", { class: "vcard", type: "button", onclick: onpick },
    h("div", { class: "vt" }, vendorMark(v.id, vendorTitle(v)), h("span", { class: "grow" }, vendorTitle(v))),
    h("div", { class: "vd" }, t("vdesc." + v.id) !== "vdesc." + v.id ? t("vdesc." + v.id) : (v.hint || "")),
    h("div", { class: "vfoot" }, chips, mark));
}

// ---------- step 2: connect ----------
async function step2(m, W, vendors) {
  m.steps(STEPS(), 1);
  const v = W.vendor;
  const n = (v.accounts || 0) + 1;
  const back = btn(t("common.back"), () => step1(m, W, vendors), { kind: "ghost" });
  const next = btn(t("common.next"), () => step3(m, W, vendors), { kind: "primary", disabled: true });
  const enableNext = (on) => { next.disabled = !on; };
  const body = h("div", { class: "stack" });
  body.append(h("div", { class: "row" }, vendorMark(v.id, vendorTitle(v)), h("div", { class: "grow" }, h("h2", {}, vendorTitle(v)),
    h("div", { class: "muted small" }, (v.capabilities || []).map(capName).join(" · ")))));
  m.set(body, [back, h("span", { class: "grow" }), btn(t("common.cancel"), () => m.close(), { kind: "ghost" }), next]);

  if (W.cred) { // came back to this step: the account exists
    body.append(connectBox(W, { onReady: (ok) => enableNext(ok), vendor: v }));
    enableNext(W.tested && W.tested.ok !== false);
    return;
  }
  // the account's name and exit, then the vendor-specific connect part
  const label = h("input", { value: t("wiz.autoName", { v: vendorTitle(v), n }) });
  const url = v.custom_url || v.group === "local" ? h("input", { value: v.custom_url ? "" : (v.base_url || ""), placeholder: v.custom_url ? "https://…/v1" : "" }) : null;
  let nodes = [];
  if (platform()) nodes = (await guard(() => panel("egress.nodes"))) || [];
  const egress = platform()
    ? select([["", t("acct.egressEnv")], ...nodes.map((x) => [x.id, `${x.name}${x.region ? " · " + x.region : ""}${x.online ? "" : " (" + t("acct.offline") + ")"}`])], "")
    : h("input", { placeholder: t("wiz.proxyPh") });
  const form = h("div", { class: "fields" }, field(t("wiz.name"), label, t("wiz.nameHint")),
    url ? field(t("wiz.address"), url, v.custom_url ? t("wiz.addressHint") : null) : null,
    field(platform() ? t("acct.egress") : t("wiz.proxy"), egress, platform() ? t("wiz.egressHint") : t("wiz.proxyHint")));
  body.append(form);
  if (v.cli && !v.cli.installed) {
    body.append(cliInstallBox(v, () => step2(m, W, vendors)));
    return;
  }
  const egressOf = () => platform() ? (egress.value ? { mode: "node", node: egress.value } : { mode: "env" })
    : (egress.value.trim() ? { mode: "proxy", url: egress.value.trim() } : { mode: "env" });
  if (v.cli && v.cli.existing_login && !v.cli.shared_account) {
    label.value = t("wiz.sharedName", { v: vendorTitle(v) });
    const use = btn(t("wiz.useThis"), async () => {
      const r = await guard(() => panel("accounts.add", { vendor: v.id, label: label.value.trim(), egress: egressOf(), shared_login: true }));
      if (!r) return;
      W.cred = { ...r.credential, vendor: v.id, shared_login: true };
      choice.replaceWith(h("div", { class: "note small" }, t("wiz.created", { name: W.cred.label })));
      form.remove();
      body.append(connectBox(W, { onReady: (ok) => enableNext(ok), vendor: v, start: true }));
    }, { kind: "primary", icon: "check" });
    const separate = btn(t("wiz.separate"), () => { choice.remove(); label.value = t("wiz.autoName", { v: vendorTitle(v), n }); body.append(h("div", {}, go)); }, { kind: "ghost" });
    const choice = h("div", { class: "note ok stack tight" }, h("div", { class: "row" }, icon("terminal"), h("b", {}, t("wiz.foundLogin", { cli: v.cli.title || v.cli.name }))),
      h("div", { class: "small" }, t("wiz.sharedExplain")),
      v.id === "claude" ? h("div", { class: "small", style: "color:var(--warn)" }, t("wiz.sharedClaude")) : null,
      platform() ? h("div", { class: "small muted" }, t("wiz.sharedEgress")) : null,
      h("div", { class: "row wrap" }, use, separate));
    body.append(choice);
  } else if (v.cli && v.cli.login_cmd === false && !v.cli.existing_login) {
    body.append(h("div", { class: "note stack tight" },
      h("div", { class: "small" }, t("sub.noLoginCmd")),
      h("div", { class: "row wrap" }, btn(t("wiz.refreshLogin"), async () => {
        const fresh = await guard(() => loadVendors(true));
        if (!fresh) return;
        const nv = fresh.find((x) => x.id === v.id);
        if (nv) W.vendor = nv;
        step2(m, W, fresh);
      }, { kind: "primary", size: "sm" }))));
  }
  const go = btn(v.group === "subscription" ? t("wiz.createSub") : v.group === "local" ? t("wiz.connect") : t("wiz.createKey"), async () => {
    const r = await guard(() => panel("accounts.add", { vendor: v.id, label: label.value.trim(), egress: egressOf(), base_url: url ? url.value.trim() : "" }));
    if (!r) return;
    W.cred = { ...r.credential, vendor: v.id };
    form.replaceWith(h("div", { class: "note small" }, t("wiz.created", { name: W.cred.label })));
    go.remove();
    body.append(connectBox(W, { onReady: (ok) => enableNext(ok), vendor: v, start: true }));
  }, { kind: "primary" });
  if (!(v.cli && v.cli.existing_login && !v.cli.shared_account)) body.append(h("div", {}, go));
}

function cliInstallBox(v, onInstalled) {
  const box = h("div", { class: "note warn stack tight" });
  const draw = (c) => {
    box.textContent = "";
    const inst = (c && c.install) || {};
    box.append(h("b", {}, t("wiz.cliMissing", { cli: (v.cli && v.cli.title) || v.cli.name })));
    if (inst.state === "running") {
      const total = inst.total || 0, done = inst.downloaded || 0;
      box.append(h("div", { class: "bar" + (total ? "" : " indet") }, h("div", { style: `width:${total ? Math.round((done / total) * 100) : 0}%` })),
        h("div", { class: "small muted" }, inst.phase === "verify" ? t("cli.verifying") : inst.phase === "extract" ? t("cli.extracting")
          : t("cli.downloading", { host: inst.host || "", mb: (done / 1048576).toFixed(1), total: total ? (total / 1048576).toFixed(1) + " MB" : t("cli.unknownSize") })));
      return;
    }
    if (inst.state === "failed") box.append(h("div", { class: "small err" }, t("cli.failed", { e: inst.error || "" })));
    if (c && c.can_install_private) {
      box.append(h("div", {}, btn(inst.state === "failed" ? t("cli.retry") : t("cli.install", { v: c.private_version }), async () => {
        await guard(() => panel("clis.install", { name: v.cli.name }));
        poll();
      }, { kind: "primary", size: "sm" })));
    } else if (c && c.market_plugin) box.append(h("div", { class: "small" }, t("cli.marketHint", { p: c.market_plugin })));
  };
  let timer = 0;
  const poll = async () => {
    clearTimeout(timer);
    const all = await guard(() => panel("clis.list"));
    if (!box.isConnected) return;
    const c = all && all.find((x) => x.name === v.cli.name);
    if (c && c.selected && c.selected.meets_minimum) {
      v.cli.installed = true;
      onInstalled();
      return;
    }
    draw(c);
    if (c && c.install && c.install.state === "running") timer = setTimeout(poll, 1500);
  };
  poll();
  return box;
}

// The connect part for an account that exists: key entry or sign-in, then the test.
function connectBox(W, { onReady, start }) {
  const cred = W.cred;
  const box = h("div", { class: "stack" });
  const result = h("div");
  const test = async () => {
    result.textContent = "";
    result.append(h("div", { class: "muted small" }, t("wiz.testing")));
    const r = await guard(() => panel("accounts.test", { id: cred.id }));
    if (!r) { result.textContent = ""; return; }
    W.tested = r;
    S.tests[cred.id] = r;
    result.textContent = "";
    const kind = r.ok ? "ok" : r.ok === false ? "err" : "";
    result.append(h("div", { class: "note " + kind + " result" },
      h("span", { class: "dot", style: `background:var(--${r.ok ? "success" : r.ok === false ? "danger" : "muted"})` }, icon(r.ok ? "check" : r.ok === false ? "x" : "alert")),
      h("div", { class: "grow" }, h("b", {}, r.ok ? t("test.okTitle") : r.ok === false ? t("test.failTitle") : t("test.unknownTitle")),
        r.ok ? null : h("div", { class: "small" }, testText(r)), r.ok === false ? h("div", { class: "small muted" }, t("test.fix." + r.state) !== "test.fix." + r.state ? t("test.fix." + r.state) : "") : null),
      btn(t("wiz.retest"), test, { size: "sm" })));
    onReady(r.ok !== false);
  };
  if (cred.shared_login || (cred.extra || {}).shared_login) {
    box.append(h("div", { class: "row small muted" }, icon("terminal"), t("wiz.sharedManage")));
    if (start) setTimeout(test, 0);
  } else if (cred.kind === "subscription") {
    box.append(loginBox(cred, () => test()));
  } else if (cred.kind === "local" || !needsSecret(cred)) {
    if (start) setTimeout(test, 0);
  } else {
    box.append(secretBox(cred, () => test()));
  }
  box.append(result);
  if (!start && W.tested) setTimeout(test, 0);
  return box;
}

function needsSecret(cred) {
  return cred.kind !== "local" && !((cred.extra || {}).static_key);
}

export function secretBox(cred, onSaved) {
  const box = h("div", { class: "stack tight" });
  const set = !!(cred.secret_set || (cred.secret && cred.secret.set));
  box.append(h("div", { class: "row" }, icon("key"), h("b", {}, t("wiz.keyTitle")), set ? badge("ok", t("wiz.keySet")) : null));
  if (platform()) {
    box.append(h("div", { class: "muted small" }, t("wiz.keyHintPlatform")));
    const note = h("div", { class: "small" });
    box.append(note);
    const go = btn(set ? t("wiz.keyReplace") : t("wiz.keyEnter"), async () => {
      const spec = await guard(() => panel("credentials.secret_spec", { id: cred.id }));
      if (!spec) return;
      if (!spec.allowed) { notify(t("hosts.outsideBlocked", { h: spec.outside_ceiling.join(", ") }), "error"); return; }
      if ((spec.outside_ceiling || []).length) note.textContent = t("hosts.outsideApprove", { h: spec.outside_ceiling.join(", ") });
      try {
        const r = await request("ui/requestSecret", { id: spec.id, label: spec.label, hosts: spec.hosts, inject: spec.inject });
        await panel("credentials.secret_registered", { id: cred.id, handle: r.handle });
        cred.secret_set = true;
        notify(t("common.saved"));
        box.replaceWith(secretBox(cred, onSaved));
        onSaved();
      } catch (e) {
        if (e.code === -32601) { // older host without the page method: ask from the server side
          const r = await guard(() => panel("credentials.request_secret", { id: cred.id }));
          if (r && r.ok) { cred.secret_set = true; onSaved(); }
        } else if (!(e.data && e.data.code === "user_cancelled")) notify(e.message, "error");
      }
    }, { kind: "primary", icon: "key" });
    box.append(h("div", {}, go));
  } else {
    box.append(h("div", { class: "muted small" }, t("wiz.keyHintLocal")));
    const input = h("input", { type: "password", autocomplete: "off", placeholder: set ? t("wiz.keyPhReplace") : t("wiz.keyPh"), style: "flex:1" });
    box.append(h("div", { class: "row" }, input, btn(t("wiz.keySave"), async () => {
      const v = input.value;
      input.value = "";
      if (!v) return;
      const r = await guard(() => panel("credentials.set_secret", { id: cred.id, value: v }));
      if (r && r.ok) { cred.secret_set = true; notify(t("common.saved")); box.replaceWith(secretBox(cred, onSaved)); onSaved(); }
    }, { kind: "primary" })));
  }
  if (cred.console_url || (cred.extra || {}).console_url) {
    const u = cred.console_url || cred.extra.console_url;
    box.append(h("div", { class: "small" }, h("button", { class: "linkish", type: "button", onclick: () => openUrl(u) }, t("wiz.getKey"))));
  }
  return box;
}

// Is this sign-in page's redirect a local callback (only reachable inside the environment)?
function loopbackRedirect(u) {
  try {
    const r = new URL(new URL(u).searchParams.get("redirect_uri") || "");
    return r.protocol === "http:" && ["localhost", "127.0.0.1"].includes(r.hostname);
  } catch (_e) { return false; }
}

export function loginBox(cred, onDone) {
  const box = h("div", { class: "stack tight" });
  const out = h("pre", { class: "log", style: "display:none" });
  const links = h("div", { class: "row wrap" });
  const input = h("input", { placeholder: t("sub.loginInput"), style: "flex:1" });
  const sendBtn = btn(t("sub.send"), async () => {
    if (!session || !input.value) return;
    const v = await guard(() => panel("cli.login_input", { session, text: input.value }));
    input.value = "";
    if (v) draw(v);
  }, { size: "sm" });
  const inputRow = h("div", { class: "row", style: "display:none" }, input, sendBtn);
  let session = null, tick = 0;
  const envBrowser = !!(S.status && S.status.env_browser);
  const status = h("div", { class: "muted small" }, t("wiz.loginHint"));
  if (cred.cli && cred.login_cmd === false) {
    // no login command: the tool signs in on its own first start (Gemini CLI)
    box.append(h("div", { class: "row" }, icon("user"), h("b", {}, t("wiz.loginTitle"))),
      h("div", { class: "note" }, t("sub.noLoginCmd")), h("div", {}, btn(t("wiz.checkLogin"), () => onDone(), { size: "sm" })));
    return box;
  }
  const start = async (device) => {
    if (session) { const old = session; session = null; await guard(() => panel("cli.login_cancel", { session: old })); }
    const v = await guard(() => panel("cli.login_start", { id: cred.id, device: !!device }));
    if (!v) return;
    session = v.session;
    status.textContent = t(v.device ? "sub.deviceRunning" : "wiz.loginRunning");
    draw(v);
    clearInterval(tick);
    tick = setInterval(async () => {
      if (!box.isConnected) { clearInterval(tick); return; }
      const p = await guard(() => panel("cli.login_poll", { session: v.session }));
      if (p && p.session === session) draw(p); else if (!p) clearInterval(tick);
    }, 1500);
  };
  const draw = (v) => {
    out.textContent = (v.lines || []).join("\n");
    out.style.display = out.textContent ? "" : "none";
    links.textContent = "";
    if (v.warning) links.append(h("div", { class: "small muted" }, v.warning));
    const opened = new Set((v.opened || []).filter((o) => o.opened).map((o) => o.url));
    // the environment browser could not open a page: refused by the host, or not opened
    const envErrors = (v.opened || []).filter((o) => o.error).map((o) => o.error);
    const envFailed = envErrors.length > 0 || (v.opened || []).some((o) => o.where === "environment browser" && !o.opened);
    if (envFailed && !v.done) {
      links.append(h("div", { class: "note err small" }, t(v.can_device ? "sub.envFailedDevice" : "sub.envFailed"),
        envErrors.length ? h("div", { class: "muted small", style: "margin-top:4px" }, envErrors[envErrors.length - 1]) : null));
    }
    if (v.can_device && !v.done) {
      links.append(btn(t("sub.useDevice"), () => start(true), { kind: envFailed ? "primary" : "", size: "sm", icon: "key" }));
    }
    for (const u of v.urls || []) {
      let host = "";
      try { host = new URL(u).host; } catch (_e) { continue; }
      if (opened.has(u)) { links.append(badge("info", t("sub.openedEnv", { h: host }))); continue; }
      const own = v.device || !envBrowser || envFailed;
      if (own && loopbackRedirect(u)) continue; // its callback is inside the environment: no other browser can finish it
      links.append(own
        ? btn(t("sub.openOwn", { h: host }), () => openUrl(u), { size: "sm", icon: "globe" })
        : btn(`${t("sub.openEnv")} ${host}`, () => guard(() => panel("cli.login_open", { id: cred.id, url: u, session: v.session })), { size: "sm", icon: "globe" }));
    }
    if ((v.codes || []).length) links.append(h("span", { class: "small muted" }, t("sub.codeHint")));
    for (const c of v.codes || []) links.append(h("span", { class: "chip mono" }, c));
    inputRow.style.display = v.done ? "none" : "";
    if (v.done) {
      clearInterval(tick);
      status.textContent = t("wiz.loginEnded");
      onDone();
    }
  };
  box.append(h("div", { class: "row" }, icon("user"), h("b", {}, t("wiz.loginTitle"))), status,
    h("div", { class: "row wrap" }, btn(t("wiz.login"), async () => {
      if (cred.mode === "inject") return oauth();
      return start(false);
    }, { kind: "primary", icon: "user" }), btn(t("wiz.checkLogin"), () => onDone(), { size: "sm" })),
    links, out, inputRow);
  if (cred.token_visible) box.append(h("div", { class: "muted small" }, t("vis." + cred.token_visible)));
  const oauth = async () => {
    const r = await guard(() => panel("credentials.oauth_start", { id: cred.id }));
    if (!r) return;
    if (r.authorize_url) openUrl(r.authorize_url);
    status.textContent = t("sub.oauthWaiting");
    const tk = setInterval(async () => {
      const s = await guard(() => panel("credentials.oauth_status", { flow: r.flow }));
      if (!s || s.state === "waiting") return;
      clearInterval(tk);
      status.textContent = s.state === "done" ? t("sub.oauthDone") : (s.error || s.state);
      if (s.state === "done") onDone();
    }, 2000);
  };
  return box;
}

// ---------- step 3: models ----------
async function step3(m, W, vendors, manage = false) {
  m.steps(STEPS(), 2);
  m.set(h("p", { class: "muted" }, t("wiz.loadingModels")), []);
  const r = await guard(() => panel("accounts.models", { id: W.cred.id }));
  if (!r) { m.set(h("div", { class: "note err" }, t("wiz.modelsFailed")), [btn(t("common.close"), () => m.close())]); return; }
  W.models = r;
  const initial = manage
    ? r.models.filter((x) => x.enabled)
    : (W.capability ? r.models.filter((x) => x.default && x.capability === W.capability) : r.models.filter((x) => x.default));
  W.picks = new Set(initial.map((x) => x.model + "\u0000" + x.capability));
  const search = h("input", { type: "search", placeholder: t("wiz.searchModels"), style: "width:100%" });
  const hasCap = !!(W.capability && r.capabilities.includes(W.capability));
  let onlyCap = hasCap;
  const capToggle = hasCap ? h("label", { class: "check small" },
    h("input", { type: "checkbox", checked: true, onchange: (e) => { onlyCap = e.target.checked; draw(); } }),
    t("wiz.onlyCapModels", { cap: capName(W.capability) })) : null;
  const orderedCaps = hasCap ? [W.capability, ...r.capabilities.filter((c) => c !== W.capability)] : r.capabilities;
  const listEl = h("div", { class: "picks" });
  const count = h("span", { class: "muted small" });
  const draw = () => {
    const q = search.value.trim().toLowerCase();
    listEl.textContent = "";
    const capsToShow = onlyCap && hasCap ? [W.capability] : orderedCaps;
    for (const cap of capsToShow) {
      const rows = r.models.filter((x) => x.capability === cap && (!q || x.model.toLowerCase().includes(q)));
      if (!rows.length) continue;
      listEl.append(h("div", { class: "stack tight" }, h("div", { class: "row" }, h("span", { class: "capicon", style: "width:24px;height:24px" }, icon(CAP_ICON[cap])), h("h3", {}, capName(cap))),
        h("div", { class: "pickgrid" }, rows.map((x) => {
          const key = x.model + "\u0000" + x.capability;
          const cb = h("input", { type: "checkbox", checked: W.picks.has(key), onchange: () => { if (cb.checked) W.picks.add(key); else W.picks.delete(key); counted(); } });
          return h("label", { class: "pick", title: x.model }, cb, h("span", { class: "grow", style: "min-width:0" },
            h("div", { class: "ellipsis", style: "font-weight:550" }, x.model || t("models.cliDefault")),
            x.price ? h("div", { class: "muted small" }, priceText(x.price)) : null), x.enabled ? badge("info", t("wiz.inUse"), "plain") : null);
        }))));
    }
    if (!listEl.childNodes.length) listEl.append(h("p", { class: "muted" }, r.models.length ? t("common.noMatch") : t("wiz.noModels")));
  };
  const counted = () => { count.textContent = t("wiz.picked", { n: W.picks.size }); };
  search.addEventListener("input", draw);
  draw(); counted();
  const src = r.source === "live" ? t("wiz.srcLive") : r.source === "cli" ? t("wiz.srcCli") : t("wiz.srcCatalog");
  const head = h("div", { class: "stack tight" }, h("div", { class: "row" }, h("span", { class: "grow muted small" }, src), count),
    r.error && r.source !== "live" ? h("div", { class: "note warn small" }, t("wiz.liveFailed", { e: r.error })) : null, search, capToggle);
  const backBtn = W.fromSaved
    ? btn(t("common.back"), () => { W.fromSaved = false; W.cred = null; step1(m, W, vendors); }, { kind: "ghost" })
    : (manage ? null : btn(t("common.back"), () => step2(m, W, vendors), { kind: "ghost" }));
  m.set([head, listEl], [backBtn, h("span", { class: "grow" }),
    btn(t("common.cancel"), () => m.close(), { kind: "ghost" }),
    btn(manage ? t("common.save") : t("wiz.finish"), () => step4(m, W, vendors, manage), { kind: "primary" })]);
}

// ---------- step 4: done ----------
async function step4(m, W, vendors, manage) {
  const picks = [...W.picks].map((k) => { const [model, capability] = k.split("\u0000"); return { model, capability }; });
  const r = await guard(() => panel("accounts.enable_models", { id: W.cred.id, models: picks }));
  if (!r) return;
  W.finished = true;
  m.steps(STEPS(), 3);
  const byCap = {};
  for (const p of picks) (byCap[p.capability] = byCap[p.capability] || []).push(p.model || t("models.cliDefault"));
  const parts = Object.entries(byCap).map(([cap, ms]) => t("wiz.sumPart", { m: ms.join("、"), cap: capName(cap) }));
  const lines = h("div", { class: "stack tight", style: "max-width:560px;margin:0 auto" });
  for (const cap of r.new_default || []) lines.append(h("div", { class: "small" }, "★ ", t("wiz.becameDefault", { cap: capName(cap) })));
  const backups = Object.keys(r.added || {}).filter((c) => !(r.new_default || []).includes(c));
  if (backups.length) lines.append(h("div", { class: "small muted" }, t("wiz.asBackup", { caps: backups.map(capName).join("、") })));
  for (const cap of r.empty || []) lines.append(h("div", { class: "small err" }, t("order.nowEmpty", { cap: capName(cap) })));
  m.set(h("div", { style: "text-align:center" }, h("div", { class: "done-art" }, icon("check")),
    h("h2", { style: "font-size:17px;margin:4px 0 8px" }, picks.length ? t("wiz.doneTitle") : t("wiz.doneNone")),
    picks.length ? h("p", { style: "max-width:560px;margin:0 auto 12px" }, t("wiz.summary", { parts: parts.join(t("wiz.sumSep")) })) : null, lines),
    [manage ? null : btn(t("wiz.another"), async () => { await loadVendors(true); W.cred = null; W.tested = null; W.vendor = null; W.finished = true; step1(m, W, S.vendors); }, { icon: "plus" }),
      h("span", { class: "grow" }), btn(t("wiz.done"), () => m.close(), { kind: "primary" })]);
}

// ---------- reconnect an existing account (change key / sign in again / test) ----------
export async function openConnect(acct, opts = {}) {
  await guard(() => loadStatus());
  const cred = { ...acct };
  const m = modal({ title: t("wiz.reconnect", { name: acct.label || acct.id }), onClose: () => opts.onFinish && opts.onFinish() });
  const W = { cred, tested: null };
  const body = h("div", { class: "stack" });
  if (cred.kind === "local" || (cred.kind !== "subscription" && !needsSecret(cred))) {
    const url = h("input", { value: cred.base_url || "" });
    body.append(field(t("wiz.address"), url), h("div", {}, btn(t("common.save"), async () => {
      const r = await guard(() => panel("credentials.put", { credential: { id: cred.id, base_url: url.value.trim() } }));
      if (r) { notify(t("common.saved")); box.replaceWith((box = connectBox(W, { onReady: () => {}, start: true }))); }
    }, { kind: "primary" })));
  }
  let box = connectBox(W, { onReady: () => {}, start: cred.kind === "local" });
  body.append(box);
  m.set(body, [h("span", { class: "grow" }), btn(t("common.close"), () => m.close(), { kind: "primary" })]);
}

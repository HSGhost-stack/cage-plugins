import { applyTheme, confirm, copy, notify, on, panel, request, saveState } from "./rpc.js";
import { setLocale, t } from "./i18n.js";
import { dataUrlToBytes, mountViewer } from "./viewer3d.js";

const PAGES = ["caps", "creds", "routes", "spend", "jobs", "review"];
const CAPS = ["chat", "code", "image.generate", "image.edit", "vision", "audio.speech", "audio.transcribe", "audio.music", "video.generate", "3d.generate"];
const VIEWABLE_3D = ["glb", "gltf", "obj"];
const S = { page: "jobs", status: null, jobFilter: "all", selectedJob: null, timer: null, media: false,
  hostVisible: true, docVisible: true, onVisible: null };
// the page counts as visible only when neither the host window nor the document is hidden
const visible = () => S.hostVisible && S.docVisible;

// ---------- tiny DOM helpers ----------
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = !!v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}
const $main = () => document.getElementById("main");
const usd = (n) => (Number(n) || 0).toFixed(2);
const capName = (c) => t("cap." + c);
async function guard(fn) {
  try { return await fn(); } catch (e) { notify(e.message || String(e), "error"); return undefined; }
}
function badge(state) {
  return h("span", { class: "badge " + (state || "") }, t("state." + state));
}
function statusBadge(st) {
  return h("span", { class: "badge s-" + st }, t("status." + st));
}
function field(label, input, hint) {
  return h("label", { class: "field" }, h("span", { class: "lbl" }, label), input, hint ? h("small", {}, hint) : null);
}
function select(options, value, onchange) {
  return h("select", { onchange }, options.map(([v, l]) => h("option", { value: v, selected: v === value ? true : null }, l)));
}

// ---------- modal ----------
function modal(title, body, actions) {
  const back = h("div", { class: "modal-back", onclick: (e) => { if (e.target === back) back.remove(); } });
  const box = h("div", { class: "modal" }, h("h3", {}, title), body, h("div", { class: "actions" }, actions(() => back.remove())));
  back.append(box);
  document.body.append(back);
  return back;
}

// ---------- navigation ----------
function renderNav() {
  const nav = document.getElementById("nav");
  nav.textContent = "";
  for (const p of PAGES) {
    nav.append(h("button", { class: p === S.page ? "active" : "", onclick: () => go(p) }, t("nav." + p), h("span", { class: "count", id: "count-" + p })));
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

async function go(page) {
  S.page = page;
  saveState({ page });
  clearInterval(S.timer);
  renderNav();
  const main = $main();
  main.textContent = "";
  sweepBlobs();
  main.append(h("p", { class: "muted" }, t("common.loading")));
  S.onVisible = null;
  await guard(() => RENDER[page](main));
  // the nav counts are not re-read on every page change: they are read at start and when the
  // window becomes visible again, and the jobs and review pages update them from their own data
}

function setHeldCount(n) {
  const c = document.getElementById("count-jobs");
  if (c) c.textContent = n ? String(n) : "";
}

function setReviewCount(cat) {
  const r = document.getElementById("count-review");
  const n = cat ? (cat.drafts || []).length + (cat.pending_hosts || []).length : 0;
  if (r) r.textContent = n ? String(n) : "";
}

async function refreshCounts() {
  const held = await guard(() => panel("jobs.list", { status: "needs_confirmation", limit: 50 }));
  if (held) setHeldCount(held.length);
  const cat = await guard(() => panel("catalog.status"));
  if (cat) setReviewCount(cat);
}

function setVisibility(hostVisible, docVisible) {
  const was = visible();
  if (hostVisible !== undefined) S.hostVisible = hostVisible;
  if (docVisible !== undefined) S.docVisible = docVisible;
  if (!was && visible()) {
    // back from hidden: refresh once (the jobs page redraws its list, which also updates the held count)
    if (S.onVisible) S.onVisible();
    else refreshCounts();
  }
}

// ---------- page 1: capabilities ----------
async function renderCaps(main) {
  const data = await panel("overview");
  S.status = data.status;
  main.textContent = "";
  const tr = data.status.transport || {};
  main.append(h("div", { class: "toolbar" }, h("h2", {}, t("nav.caps")),
    h("span", { class: "muted" }, `${t("caps.transport")}: ${t("caps.transport." + (tr.name === "platform" ? "platform" : "standalone"))} · ${t("spend.today")} $${usd(data.spend_guard.spent_today_usd)}`)));
  const grid = h("div", { class: "cards" });
  for (const c of data.capabilities) {
    const card = h("div", { class: "card" }, h("h3", {}, capName(c.name)));
    if (!c.groups.length) {
      card.append(h("p", { class: "muted" }, t("caps.noGroup")));
    } else {
      for (const g of c.groups) {
        card.append(h("div", { class: "group" },
          h("div", { class: "gtitle" }, g.title || g.group, g.default ? h("span", { class: "tag" }, t("routes.isDefault")) : null, h("span", { class: "muted" }, " · " + t("mode." + g.mode))),
          h("ul", {}, g.models.map((m) => h("li", { class: m.available ? "" : "off" }, `${m.model} `, h("span", { class: "muted" }, `${m.vendor} / ${m.credential}`),
            h("span", { class: "muted" }, m.price_usd !== undefined ? ` · $${m.price_usd}` : ` · ${t("price.unknown")}`),
            m.available ? null : h("span", { class: "badge quota_exhausted" }, m.reason || t("caps.unavailable")))))));
      }
    }
    card.append(h("p", { class: "foot muted" }, t("caps.today", { calls: c.today.calls, usd: usd(c.today.usd) })));
    grid.append(card);
  }
  main.append(grid);
}

// ---------- page 2: vendors & credentials ----------
async function renderCreds(main) {
  const [creds, presets, status, clis] = await Promise.all([panel("credentials.list"), panel("presets"), panel("status"), panel("clis.list")]);
  S.status = status;
  S.clis = clis;
  S.creds = creds;
  main.textContent = "";
  main.append(h("div", { class: "toolbar" }, h("h2", {}, t("nav.creds")), h("button", { class: "primary", onclick: () => pickPreset(presets) }, t("creds.addVendor"))));
  if (!creds.length) main.append(h("p", { class: "muted" }, t("creds.empty")));
  else main.append(credList(creds));
  main.append(h("h3", {}, t("cli.section")), cliSection(clis));
}

function cliSection(clis) {
  const box = h("div", { class: "cards" });
  for (const c of clis) {
    const card = h("div", { class: "card" }, h("h3", {}, c.title, h("span", { class: "muted small" }, " · " + t("cli.minVersion", { v: c.min_version }))));
    if (!c.installs.length) card.append(h("p", { class: "muted" }, t("cli.none")));
    for (const i of c.installs) {
      const sel = c.selected && c.selected.path === i.path;
      card.append(h("div", { class: "small" + (i.meets_minimum ? "" : " err") }, h("code", {}, i.path), ` · ${i.version || "?"} · ${t("cli.src." + i.source)}${i.plugin ? " (" + i.plugin + ")" : ""}`,
        sel ? h("span", { class: "tag" }, t("cli.selected")) : null));
    }
    if (c.outdated) card.append(h("p", { class: "small err" }, t("cli.outdated", { v: c.min_version })));
    if (!c.headless) card.append(h("p", { class: "muted small" }, t("cli.noHeadless")));
    if ((c.missing || c.outdated) && c.market_plugin) card.append(h("p", { class: "muted small" }, t("cli.marketHint", { p: c.market_plugin })));
    const inst = c.install || {};
    if (inst.state === "running") card.append(h("p", { class: "muted small" }, t("cli.installing")));
    else if (inst.state === "failed") card.append(h("p", { class: "small err" }, t("cli.installFailed", { e: inst.error })));
    if (c.can_install_private && (c.missing || c.outdated) && inst.state !== "running") {
      card.append(h("button", { onclick: async () => {
        await guard(() => panel("clis.install", { name: c.name }));
        const tick = setInterval(async () => {
          const all = await guard(() => panel("clis.list"));
          const me = all && all.find((x) => x.name === c.name);
          if (!me || !me.install || me.install.state !== "running") { clearInterval(tick); if (S.page === "creds") go("creds"); }
        }, 2000);
        go("creds");
      } }, t("cli.installPrivate", { v: c.private_version })));
    }
    box.append(card);
  }
  return box;
}

function credList(creds) {
  const list = h("div", { class: "list" });
  for (const c of creds) {
    const eg = c.egress || {};
    const egText = eg.mode === "node" ? eg.node : eg.mode === "proxy" ? eg.url : t("creds.egress.env");
    list.append(h("div", { class: "row" },
      h("div", { class: "grow" }, h("b", {}, c.label || c.id), h("span", { class: "muted" }, ` ${c.id} · ${c.adapter} · ${t("kind." + c.kind)}${c.mode ? " · " + t("mode." + c.mode) : ""}`),
        c.token_visible ? h("span", { class: "tag warn" }, t("vis." + c.token_visible)) : null,
        c.secret && (c.secret.extra_hosts || []).length ? h("span", { class: "tag warn" }, t("hosts.extraApproved", { h: c.secret.extra_hosts.join(", ") })) : null,
        c.oauth && c.oauth.relogin ? h("span", { class: "tag warn" }, t("sub.relogin")) : null,
        h("div", { class: "muted small" }, `${t("creds.egress")}: ${egText} · ${t("creds.usage", { calls: c.usage.calls_24h, usd: usd(c.usage.usd_24h) })}`,
          c.state_detail ? ` · ${c.state_detail}` : "")),
      badge(c.state),
      h("button", { onclick: () => editCred(c, null) }, t("common.edit")),
      h("button", { class: "danger", onclick: async () => {
        const remind = c.revoke_reminder ? "\n\n" + t("revoke.reminder") + (c.console_url ? "\n" + c.console_url : "") : "";
        if (await confirm(t("common.delete"), t("common.confirmDelete", { name: c.label || c.id }) + remind, t("common.delete"), true)) {
          await guard(() => panel("credentials.delete", { id: c.id }));
          if (c.revoke_reminder && c.console_url && await confirm(t("revoke.open"), t("revoke.reminder") + "\n" + c.console_url, t("revoke.open"))) openUrl(c.console_url);
          go("creds");
        }
      } }, t("common.delete"))));
  }
  return list;
}

function pickPreset(presets) {
  const body = h("div", { class: "presets" }, presets.map((p) => h("button", { class: "preset", onclick: () => { back.remove(); editCred(null, p); } },
    h("b", {}, p.title), h("small", { class: "muted" }, `${p.adapter} · ${t("kind." + p.kind)}`))));
  const back = modal(t("creds.addVendor"), body, (close) => [h("button", { onclick: close }, t("common.cancel"))]);
}

async function editCred(existing, preset) {
  const platform = (S.status && S.status.transport && S.status.transport.name) === "platform";
  const nodes = platform ? (await guard(() => panel("egress.nodes"))) || [] : [];
  const c = existing ? JSON.parse(JSON.stringify(existing)) : {
    id: `${preset.id}-${Math.random().toString(36).slice(2, 6)}`, label: preset.title, adapter: preset.adapter, kind: preset.kind,
    base_url: preset.base_url && preset.base_url !== "https://" ? preset.base_url : "", extra: preset.extra || {}, egress: { mode: "env" }, caps: {}, enabled: true,
  };
  const idIn = h("input", { value: c.id, disabled: existing ? true : null });
  const labelIn = h("input", { value: c.label || "" });
  const kindSel = select(["api_key", "api_key_base_url", "subscription", "local"].map((k) => [k, t("kind." + k)]), c.kind, () => sync());
  const urlIn = h("input", { value: c.base_url || "", placeholder: preset && preset.base_url === "https://" ? "https://" : "" });
  const dailyIn = h("input", { type: "number", step: "0.01", value: (c.caps || {}).daily_usd ?? "" });
  const monthlyIn = h("input", { type: "number", step: "0.01", value: (c.caps || {}).monthly_usd ?? "" });
  const enabledIn = h("input", { type: "checkbox", checked: c.enabled !== false });
  const eg = c.egress || { mode: "env" };
  const egressIn = platform
    ? select([["", t("creds.egress.env")], ...nodes.map((n) => [n.id, `${n.name}${n.region ? " · " + n.region : ""}${n.online ? "" : " (offline)"}`])], eg.mode === "node" ? eg.node : "")
    : h("input", { value: eg.mode === "proxy" ? (existing ? "" : eg.url) : "", placeholder: eg.mode === "proxy" ? eg.url : "http://127.0.0.1:7890" });
  const cliInfo = (S.clis || []).find((x) => x.adapter === c.adapter);
  const modes = cliInfo ? [...cliInfo.modes, ...(c.mode === "release" ? ["release"] : [])] : [];
  const modeSel = select(modes.map((m) => [m, t("mode." + m)]), c.mode || (cliInfo && cliInfo.default_mode), () => sync());
  const upstreamOpts = (S.creds || []).filter((x) => x.kind !== "subscription" && ["openai", "anthropic"].includes(x.adapter));
  const upstreamSel = select([["", "—"], ...upstreamOpts.map((x) => [x.id, `${x.label || x.id} (${x.adapter})`])], (c.extra || {}).upstream || "");
  const modeField = field(t("sub.mode"), modeSel, cliInfo && cliInfo.terms_note ? t("sub.terms") : null);
  const upstreamField = field(t("sub.upstream"), upstreamSel);
  const urlField = field(t("creds.baseUrl"), urlIn);
  const sync = () => {
    urlField.style.display = ["api_key_base_url", "local"].includes(kindSel.value) || urlIn.value ? "" : "none";
    modeField.style.display = cliInfo && kindSel.value === "subscription" ? "" : "none";
    upstreamField.style.display = cliInfo && kindSel.value === "subscription" && modeSel.value === "inject" ? "" : "none";
  };
  const secretBox = h("div", { class: "secret" });
  const body = h("div", { class: "form" },
    field(t("creds.adapter"), h("input", { value: c.adapter, disabled: true })),
    field(t("creds.id"), idIn), field(t("creds.label"), labelIn), field(t("creds.kind"), kindSel), modeField, upstreamField, urlField,
    field(platform ? t("creds.egress") : t("creds.proxy"), egressIn),
    h("div", { class: "inline" }, h("span", { class: "lbl" }, t("creds.caps")), field(t("creds.daily"), dailyIn), field(t("creds.monthly"), monthlyIn)),
    h("label", { class: "check" }, enabledIn, t("creds.enabled")),
    secretBox);
  sync();
  const collect = () => {
    const out = { id: idIn.value.trim(), label: labelIn.value.trim(), adapter: c.adapter, kind: kindSel.value, base_url: urlIn.value.trim(), enabled: enabledIn.checked,
      extra: { ...(c.extra || {}) }, caps: {} };
    if (cliInfo && kindSel.value === "subscription") {
      out.mode = modeSel.value;
      if (modeSel.value === "inject" && upstreamSel.value) out.extra.upstream = upstreamSel.value; else delete out.extra.upstream;
    }
    if (dailyIn.value !== "") out.caps.daily_usd = Number(dailyIn.value);
    if (monthlyIn.value !== "") out.caps.monthly_usd = Number(monthlyIn.value);
    if (platform) out.egress = egressIn.value ? { mode: "node", node: egressIn.value } : { mode: "env" };
    else if (egressIn.value.trim()) out.egress = { mode: "proxy", url: egressIn.value.trim() };
    else if (!(existing && eg.mode === "proxy")) out.egress = { mode: "env" };
    return out;
  };
  const back = modal(existing ? (c.label || c.id) : preset.title, body, (close) => [
    h("button", { onclick: close }, t("common.close")),
    h("button", { class: "primary", onclick: async () => {
      const res = await guard(() => panel("credentials.put", { credential: collect() }));
      if (res) { notify(t("common.saved")); renderSecret(secretBox, res.credential, platform); }
    } }, t("common.save")),
  ]);
  if (existing) renderSecret(secretBox, existing, platform);
  const obs = new MutationObserver(() => { if (!back.isConnected) { obs.disconnect(); go("creds"); } });
  obs.observe(document.body, { childList: true });
}

function renderSecret(box, cred, platform) {
  box.textContent = "";
  if (cred.kind === "subscription" && (S.clis || []).some((x) => x.adapter === cred.adapter)) { renderSubscription(box, cred, platform); return; }
  const needs = cred.kind !== "local" && !((cred.extra || {}).static_key);
  if (!needs) { box.append(h("p", { class: "muted" }, t("creds.secret.notNeeded"))); return; }
  const set = cred.secret_set || (cred.secret && cred.secret.set);
  box.append(h("div", { class: "lbl" }, `${t("creds.secret")}: ${set ? t("creds.secret.set") + (cred.secret && cred.secret.masked ? " " + cred.secret.masked : "") : t("creds.secret.unset")}`));
  if (platform) {
    const note = h("p", { class: "small" });
    box.append(note);
    panel("credentials.secret_spec", { id: cred.id }).then((spec) => {
      const out = (spec.outside_ceiling || []).join(", ");
      if (!out) return;
      note.className = spec.allowed ? "small muted" : "small err";
      note.textContent = t(spec.allowed ? "hosts.outsideApprove" : "hosts.outsideBlocked", { h: out });
      if (!spec.allowed) for (const b of box.querySelectorAll("button")) b.disabled = true;
    }).catch(() => {});
    box.append(h("button", { onclick: async () => {
      const spec = await guard(() => panel("credentials.secret_spec", { id: cred.id }));
      if (!spec) return;
      if (!spec.allowed) { notify(t("hosts.outsideBlocked", { h: spec.outside_ceiling.join(", ") }), "error"); return; }
      try {
        const r = await request("ui/requestSecret", { id: spec.id, label: spec.label, hosts: spec.hosts, inject: spec.inject });
        await panel("credentials.secret_registered", { id: cred.id, handle: r.handle });
        notify(t("common.saved"));
        renderSecret(box, { ...cred, secret_set: true }, platform);
      } catch (e) {
        if (e.code === -32601) { // older host without the page method: ask from the server side
          const r = await guard(() => panel("credentials.request_secret", { id: cred.id }));
          if (r && r.ok) renderSecret(box, { ...cred, secret_set: true }, platform);
        } else if (!(e.data && e.data.code === "user_cancelled")) notify(e.message, "error");
      }
    } }, t("creds.secret.platformBtn")));
  } else {
    const input = h("input", { type: "password", autocomplete: "off" });
    box.append(input, h("button", { onclick: async () => {
      const v = input.value;
      input.value = "";
      if (!v) return;
      const replaced = !!(cred.secret_set || (cred.secret && cred.secret.set));
      const r = await guard(() => panel("credentials.set_secret", { id: cred.id, value: v }));
      if (r && r.ok) {
        notify(t("common.saved"));
        renderSecret(box, { ...cred, secret_set: true }, platform);
        if (replaced && cred.revoke_reminder) {
          box.append(h("p", { class: "small err" }, t("revoke.reminder"),
            cred.console_url ? h("button", { class: "small", onclick: () => openUrl(cred.console_url) }, t("revoke.open")) : null));
        }
      }
    } }, t("creds.secret.localBtn")), h("small", { class: "muted" }, t("creds.secret.localHint")));
  }
}

function openUrl(url) {
  // only URLs the plugin server checked and rebuilt reach here (sign-in hosts, https:443)
  try { if (new URL(url).protocol !== "https:") return; } catch (_e) { return; }
  request("ui/openUrl", { url }).catch(() => copy(url).then(() => notify(t("common.copied"))));
}

function renderSubscription(box, cred, platform) {
  box.textContent = "";
  const mode = cred.mode;
  if (cred.token_visible) box.append(h("p", { class: "small" }, h("span", { class: "tag warn" }, t("vis." + cred.token_visible))));
  if (mode === "official_client") {
    const out = h("pre", { class: "text small" });
    const links = h("div", { class: "inline" });
    const input = h("input", { placeholder: t("sub.loginInput") });
    let session = null, tick = null;
    const envBrowser = !!(S.status && S.status.env_browser);
    const draw = (v) => {
      out.textContent = (v.lines || []).join("\n");
      links.textContent = "";
      if (v.warning) links.append(h("p", { class: "small err" }, v.warning));
      const opened = new Set((v.opened || []).filter((o) => o.opened).map((o) => o.url));
      for (const o of v.opened || []) if (o.error) links.append(h("p", { class: "small err" }, t("sub.refused", { e: o.error })));
      for (const u of v.urls || []) {
        let host = "";
        try { host = new URL(u).host; } catch (_e) { continue; }
        if (opened.has(u)) { links.append(h("span", { class: "tag" }, t("sub.openedEnv", { h: host }))); continue; }
        links.append(envBrowser
          ? h("button", { class: "small", onclick: () => guard(() => panel("cli.login_open", { id: cred.id, url: u, session: v.session })) }, `${t("sub.openEnv")} ${host}`)
          : h("button", { class: "small", onclick: () => openUrl(u) }, `${t("sub.open")} ${host}`));
      }
      for (const c of v.codes || []) links.append(h("span", { class: "tag" }, c));
      if (v.done) clearInterval(tick);
    };
    box.append(h("div", { class: "inline" },
      h("button", { class: "primary", onclick: async () => {
        const v = await guard(() => panel("cli.login_start", { id: cred.id }));
        if (!v) return;
        session = v.session; draw(v);
        clearInterval(tick);
        tick = setInterval(async () => { const p = await guard(() => panel("cli.login_poll", { session })); if (p) draw(p); else clearInterval(tick); }, 1500);
      } }, t("sub.login")),
      h("button", { onclick: async () => {
        const st = await guard(() => panel("cli.login_status", { id: cred.id }));
        if (st) notify(st.known ? (st.logged_in ? t("sub.loggedIn") : t("sub.notLoggedIn")) + (st.output ? " — " + st.output.slice(0, 200) : "") : "?");
      } }, t("sub.loginStatus"))),
      links, out,
      h("div", { class: "inline" }, input, h("button", { onclick: async () => {
        if (!session || !input.value) return;
        const v = await guard(() => panel("cli.login_input", { session, text: input.value }));
        input.value = "";
        if (v) draw(v);
      } }, t("sub.send"))));
    return;
  }
  if (mode === "inject" && (cred.extra || {}).upstream) { box.append(h("p", { class: "muted" }, t("creds.secret.notNeeded"))); return; }
  if (mode === "inject") {
    const st = h("p", { class: "muted small" }, cred.secret_set ? t("sub.oauthDone") : "");
    box.append(h("button", { class: "primary", onclick: async () => {
      const r = await guard(() => panel("credentials.oauth_start", { id: cred.id }));
      if (!r) return;
      if (r.authorize_url) openUrl(r.authorize_url);
      st.textContent = t("sub.oauthWaiting");
      const tick = setInterval(async () => {
        const s = await guard(() => panel("credentials.oauth_status", { flow: r.flow }));
        if (!s) return;
        const marks = [];
        if (s.inline) marks.push(t("sub.inlineRecipe"));
        if ((s.outside_ceiling || []).length) marks.push(t("sub.outsideHosts", { h: s.outside_ceiling.join(", ") }));
        if (s.state === "waiting") { st.textContent = [t("sub.oauthWaiting"), ...marks].join(" · "); return; }
        clearInterval(tick);
        st.textContent = [s.state === "done" ? t("sub.oauthDone") : (s.error || s.state), ...marks].join(" · ");
      }, 2000);
    } }, t("sub.oauth")), st);
    return;
  }
  // release mode: the token itself is entered like a secret
  renderSecret(box, { ...cred, kind: "api_key" }, platform);
}

// ---------- page 3: routing groups ----------
async function renderRoutes(main) {
  const [routes, creds, adapters] = await Promise.all([panel("routes.list"), panel("credentials.list"), panel("adapters")]);
  main.textContent = "";
  main.append(h("div", { class: "toolbar" }, h("h2", {}, t("nav.routes")),
    h("button", { class: "primary", onclick: () => editRoute(null, routes, creds, adapters) }, t("routes.add"))));
  if (!routes.groups.length) { main.append(h("p", { class: "muted" }, t("routes.empty"))); return; }
  const byCap = {};
  for (const g of routes.groups) (byCap[g.capability] = byCap[g.capability] || []).push(g);
  for (const cap of Object.keys(byCap)) {
    main.append(h("h3", {}, capName(cap)));
    for (const g of byCap[cap]) {
      main.append(h("div", { class: "row" },
        h("div", { class: "grow" }, h("b", {}, g.title || g.id), routes.defaults[cap] === g.id ? h("span", { class: "tag" }, t("routes.isDefault")) : null,
          h("span", { class: "muted" }, ` · ${t("mode." + g.mode)}${g.tags.length ? " · " + g.tags.map((x) => t("pref." + x)).join("/") : ""}`),
          h("div", { class: "muted small" }, g.members.map((m) => `${m.model || "—"} @ ${m.credential}`).join("  →  "))),
        routes.defaults[cap] !== g.id ? h("button", { onclick: async () => { await guard(() => panel("routes.set_default", { id: g.id })); go("routes"); } }, t("common.default")) : null,
        h("button", { onclick: () => editRoute(g, routes, creds, adapters) }, t("common.edit")),
        h("button", { class: "danger", onclick: async () => {
          if (await confirm(t("common.delete"), t("common.confirmDelete", { name: g.title || g.id }), t("common.delete"), true)) {
            await guard(() => panel("routes.delete", { id: g.id })); go("routes");
          }
        } }, t("common.delete"))));
    }
  }
}

function editRoute(g, routes, creds, adapters) {
  const capsOf = Object.fromEntries(adapters.map((a) => [a.id, a.capabilities]));
  const grp = g ? JSON.parse(JSON.stringify(g)) : { id: "", title: "", capability: "3d.generate", mode: "order", members: [], tags: [], failover_on: ["quota", "error", "egress"], failover_after_submit: true };
  const idIn = h("input", { value: grp.id, disabled: g ? true : null, placeholder: "props-3d" });
  const titleIn = h("input", { value: grp.title });
  const capSel = select(CAPS.map((c) => [c, capName(c)]), grp.capability, () => drawMembers());
  const modeSel = select(routes.modes.map((m) => [m, t("mode." + m)]), grp.mode);
  const tagBoxes = routes.preferences.map((p) => [p, h("input", { type: "checkbox", checked: grp.tags.includes(p) })]);
  const foBoxes = ["quota", "error", "egress"].map((f) => [f, h("input", { type: "checkbox", checked: grp.failover_on.includes(f) })]);
  const afterIn = h("input", { type: "checkbox", checked: grp.failover_after_submit !== false });
  const writeIn = h("input", { type: "checkbox", checked: !!grp.allow_write });
  const toolsIn = h("input", { type: "checkbox", checked: grp.vendor_tools !== false });
  const mcpIn = h("input", { type: "checkbox", checked: !!grp.remote_mcp });
  const defIn = h("input", { type: "checkbox", checked: routes.defaults[grp.capability] === grp.id && !!g });
  const membersBox = h("div", { class: "members" });
  const rows = [];
  const addRow = (m) => {
    const credSel = select([["", "—"], ...creds.map((c) => [c.id, `${c.label || c.id} (${c.adapter})`])], m.credential, () => loadModels());
    const modelIn = h("input", { value: m.model || "", list: "" });
    const dl = h("datalist", { id: "dl-" + Math.random().toString(36).slice(2) });
    modelIn.setAttribute("list", dl.id);
    const loadModels = async () => {
      dl.textContent = "";
      if (!credSel.value) return;
      const models = (await guard(() => panel("credentials.models", { id: credSel.value }))) || [];
      for (const x of models) dl.append(h("option", { value: x }));
    };
    const auxIn = h("input", { value: (m.aux_models || []).join(", "), placeholder: t("routes.aux"), title: t("routes.aux") });
    const row = h("div", { class: "member" }, credSel, modelIn, dl, h("button", { onclick: () => { row.remove(); rows.splice(rows.indexOf(entry), 1); } }, "×"), auxIn);
    const entry = { row, credSel, modelIn, auxIn, params: m.params || {} };
    rows.push(entry);
    membersBox.append(row);
    loadModels();
  };
  const drawMembers = () => {
    for (const r of rows) {
      const c = creds.find((x) => x.id === r.credSel.value);
      r.row.classList.toggle("warn", !!c && !(capsOf[c.adapter] || []).includes(capSel.value));
    }
  };
  grp.members.forEach(addRow);
  if (!grp.members.length) addRow({});
  const body = h("div", { class: "form" },
    field(t("routes.id"), idIn), field(t("routes.title"), titleIn), field(t("routes.capability"), capSel), field(t("routes.mode"), modeSel),
    h("div", { class: "inline" }, h("span", { class: "lbl" }, t("routes.tags")), tagBoxes.map(([p, b]) => h("label", { class: "check" }, b, t("pref." + p)))),
    h("div", { class: "inline" }, h("span", { class: "lbl" }, t("routes.failover")), foBoxes.map(([f, b]) => h("label", { class: "check" }, b, t("fo." + f)))),
    h("label", { class: "check" }, afterIn, t("routes.afterSubmit")),
    h("label", { class: "check" }, writeIn, t("routes.allowWrite")),
    h("label", { class: "check" }, toolsIn, t("routes.vendorTools")),
    h("label", { class: "check" }, mcpIn, t("routes.remoteMcp")),
    h("div", { class: "lbl" }, t("routes.members")), membersBox, h("button", { onclick: () => addRow({}) }, t("routes.addMember")),
    h("label", { class: "check" }, defIn, t("routes.makeDefault")));
  modal(g ? (g.title || g.id) : t("routes.add"), body, (close) => [
    h("button", { onclick: close }, t("common.cancel")),
    h("button", { class: "primary", onclick: async () => {
      const group = {
        id: idIn.value.trim(), title: titleIn.value.trim(), capability: capSel.value, mode: modeSel.value,
        tags: tagBoxes.filter(([, b]) => b.checked).map(([p]) => p), failover_on: foBoxes.filter(([, b]) => b.checked).map(([f]) => f),
        failover_after_submit: afterIn.checked, allow_write: writeIn.checked, vendor_tools: toolsIn.checked, remote_mcp: mcpIn.checked,
        members: rows.filter((r) => r.credSel.value).map((r) => ({ credential: r.credSel.value, model: r.modelIn.value.trim(), params: r.params,
          aux_models: r.auxIn.value.split(",").map((x) => x.trim()).filter(Boolean) })),
      };
      const res = await guard(() => panel("routes.put", { group, default: defIn.checked }));
      if (res) { close(); go("routes"); }
    } }, t("common.save")),
  ]);
}

// ---------- page 4: spend ----------
async function renderSpend(main) {
  const data = await panel("spend.get", { days: 30 });
  main.textContent = "";
  const g = data.guard;
  const onBtn = h("button", { class: g.enabled ? "seg active" : "seg", onclick: () => { g.enabled = true; draw(); } }, t("spend.on"));
  const offBtn = h("button", { class: !g.enabled ? "seg active" : "seg", onclick: () => { g.enabled = false; draw(); } }, t("spend.off"));
  const draw = () => { onBtn.className = g.enabled ? "seg active" : "seg"; offBtn.className = !g.enabled ? "seg active" : "seg"; };
  const callIn = h("input", { type: "number", step: "0.01", min: "0", value: g.per_call_usd });
  const dayIn = h("input", { type: "number", step: "0.01", min: "0", value: g.per_day_usd });
  let pageTz = "";
  try { pageTz = Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (_e) { pageTz = ""; }
  if (!g.timezone_set && pageTz) {
    const r = await guard(() => panel("spend.set", { timezone: pageTz }));
    if (r) g.timezone = pageTz;
  }
  const tzIn = h("input", { value: g.timezone || "Asia/Shanghai", placeholder: "Asia/Shanghai" });
  main.append(h("h2", {}, t("nav.spend")),
    h("div", { class: "card wide" }, h("div", { class: "inline" }, h("span", { class: "lbl" }, t("spend.guard")), h("div", { class: "segs" }, onBtn, offBtn)),
      h("div", { class: "inline" }, field(t("spend.perCall"), callIn), field(t("spend.perDay"), dayIn), field(t("spend.timezone"), tzIn)),
      h("p", { class: "muted small" }, t("spend.guardHint")),
      h("button", { class: "primary", onclick: async () => {
        const r = await guard(() => panel("spend.set", { enabled: g.enabled, per_call_usd: Number(callIn.value), per_day_usd: Number(dayIn.value), timezone: tzIn.value.trim() || "Asia/Shanghai" }));
        if (r) notify(t("common.saved"));
      } }, t("common.save"))),
    h("p", {}, h("b", {}, `${t("spend.today")}: $${usd(data.stats.today_usd)}`), h("span", { class: "muted" }, ` · ${t("spend.timezone")} ${data.stats.timezone} · ${t("spend.pending")} $${usd(data.stats.pending_usd)}`)));
  const table = (title, rows, label) => h("div", { class: "card wide" }, h("h3", {}, title), h("table", {},
    h("tr", {}, h("th", {}, ""), h("th", {}, t("spend.calls")), h("th", {}, t("spend.usd"))),
    Object.entries(rows).sort((a, b) => b[1].usd - a[1].usd).map(([k, v]) => h("tr", {}, h("td", {}, label(k)), h("td", {}, v.calls), h("td", {}, usd(v.usd))))));
  main.append(table(t("spend.byCap"), data.stats.by_capability, capName), table(t("spend.byVendor"), data.stats.by_vendor, (x) => x));
  if (data.stats.calls_without_price) main.append(h("p", { class: "muted small" }, t("spend.unpriced", { n: data.stats.calls_without_price })));
  if (data.stats.ledger_bad) {
    main.append(h("div", { class: "card wide" }, h("p", {}, t("spend.ledgerBad", { n: data.stats.ledger_bad })),
      h("button", { onclick: async () => {
        const r = await guard(() => panel("spend.repair_ledger", {}));
        if (r) { notify(t("spend.repaired", { n: (r.events || 0) + (r.pending || 0) })); renderSpend(main); }
      } }, t("spend.repair"))));
  }
}

// ---------- page 5: jobs ----------
const FILTERS = { all: null, held: ["needs_confirmation"], running: ["queued", "submitted", "running"], done: ["succeeded"], failed: ["failed", "cancelled"] };

async function renderJobs(main) {
  main.textContent = "";
  const listBox = h("div", { class: "joblist" });
  const detail = h("div", { class: "jobdetail" }, h("p", { class: "muted" }, t("jobs.pick")));
  const filters = h("div", { class: "segs" }, Object.keys(FILTERS).map((f) => h("button", { class: "seg" + (S.jobFilter === f ? " active" : ""), onclick: () => { S.jobFilter = f; go("jobs"); } }, t("jobs." + f))));
  main.append(h("div", { class: "toolbar" }, h("h2", {}, t("nav.jobs")), filters), h("div", { class: "split" }, listBox, detail));
  const drawList = async () => {
    const jobs = await guard(() => panel("jobs.list", { limit: 100 }));
    if (!jobs) return;
    setHeldCount(jobs.filter((j) => j.status === "needs_confirmation").length);
    const want = FILTERS[S.jobFilter];
    const shown = jobs.filter((j) => !want || want.includes(j.status));
    listBox.textContent = "";
    if (!shown.length) listBox.append(h("p", { class: "muted" }, t("jobs.empty")));
    for (const j of shown) {
      listBox.append(h("div", { class: "job" + (S.selectedJob === j.job_id ? " sel" : ""), onclick: () => { S.selectedJob = j.job_id; drawList(); drawDetail(); } },
        h("div", {}, statusBadge(j.status), " ", h("b", {}, capName(j.capability))),
        j.progress !== undefined && !j.done ? h("div", { class: "bar" }, h("div", { style: `width:${Math.round((j.progress || 0) * 100)}%` })) : null,
        h("div", { class: "muted small" }, j.summary || j.message || j.job_id)));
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
    detail.append(h("h3", {}, capName(j.capability), " ", statusBadge(j.status)), h("p", { class: "muted small" }, j.job_id));
    if (j.status === "needs_confirmation") {
      detail.append(h("div", { class: "held" }, h("p", {}, j.hold_reason),
        h("button", { class: "primary", onclick: async () => { await guard(() => panel("jobs.confirm", { job_id: j.job_id })); drawList(); drawDetail(); } }, t("jobs.confirm")),
        h("button", { onclick: async () => { await guard(() => panel("jobs.cancel", { job_id: j.job_id })); drawList(); drawDetail(); } }, t("common.cancel"))));
    } else if (!j.done) {
      detail.append(h("button", { onclick: async () => { await guard(() => panel("jobs.cancel", { job_id: j.job_id })); drawList(); drawDetail(); } }, t("jobs.cancel")));
    }
    if (j.summary) detail.append(h("p", {}, j.summary));
    if (j.message && !j.done) detail.append(h("p", { class: "muted" }, j.message));
    const facts = [];
    if (j.route) facts.push(`${t("jobs.route")}: ${j.route.adapter}:${j.route.model} @ ${j.route.credential}`);
    if (j.cost_usd !== undefined && j.cost_usd !== null && j.cost_unpriced) facts.push(`${t("jobs.cost")}: ≥ $${usd(j.cost_usd)} + ${t("common.unknown")}`);
    else if (j.cost_usd !== undefined && j.cost_usd !== null) facts.push(`${t("jobs.cost")}: $${usd(j.cost_usd)}`);
    else if (j.cost_unknown) facts.push(`${t("jobs.cost")}: ${t("common.unknown")}`);
    else facts.push(`${t("jobs.estimate")}: ${j.estimate_usd !== undefined ? "$" + usd(j.estimate_usd) : t("common.unknown")}`);
    if (facts.length) detail.append(h("p", { class: "muted small" }, facts.join(" · ")));
    if (j.error) detail.append(h("p", { class: "err" }, `${t("jobs.error")}: ${j.error.message}`));
    if (j.text) detail.append(h("pre", { class: "text" }, j.text));
    if ((j.files || []).length) {
      detail.append(h("h4", {}, t("jobs.files")));
      for (const f of j.files) detail.append(fileCard(j, f));
    }
    if ((j.notes || []).length) detail.append(h("h4", {}, t("jobs.notes")), h("ul", { class: "small" }, j.notes.map((n) => h("li", {}, n))));
    const fails = (j.attempts || []).filter((a) => a.error);
    if (fails.length) detail.append(h("h4", {}, t("jobs.attempts")), h("ul", { class: "small" }, fails.map((a) => h("li", {}, `${a.credential} ${a.model || ""}: ${a.error.code} — ${a.error.message}`))));
  };
  await drawList();
  if (S.selectedJob) drawDetail();
  // polled every 3 s only while the page is visible; paused while hidden, redrawn once on return
  S.timer = setInterval(() => { if (S.page === "jobs" && visible()) drawList(); }, 3000);
  S.onVisible = () => { if (S.page === "jobs") { drawList(); if (S.selectedJob) drawDetail(true); } };
}

function fileCard(job, f) {
  const box = h("div", { class: "file" });
  const head = h("div", { class: "fhead" }, h("b", {}, f.path), h("span", { class: "muted small" }, ` ${f.kind} · ${f.format} · ${(f.bytes / 1024).toFixed(0)} KB${f.role !== "primary" ? " · " + f.role : ""}`),
    h("button", { class: "small", onclick: async () => { if (await copy(f.path)) notify(t("common.copied")); } }, t("common.copyPath")));
  box.append(head);
  const isImage = ["image", "preview", "texture"].includes(f.kind) && ["png", "jpg", "jpeg", "webp", "gif"].includes(f.format);
  const is3d = f.kind === "model" && VIEWABLE_3D.includes(f.format);
  if (isImage || is3d) {
    const slot = h("div", { class: "pslot" });
    const btn = h("button", { onclick: async () => {
      btn.remove();
      const p = await guard(() => panel("jobs.preview", { job_id: job.job_id, path: f.path }));
      if (!p) return;
      if (p.too_large) { slot.append(h("p", { class: "muted" }, t("jobs.tooLarge"))); return; }
      if (isImage) { slot.append(h("img", { src: p.data_url, class: "pimg" })); return; }
      const dir = f.path.includes("/") ? f.path.slice(0, f.path.lastIndexOf("/") + 1) : "";
      const resolve = async (uri) => {
        const sib = await panel("jobs.preview", { job_id: job.job_id, path: dir + uri });
        return dataUrlToBytes(sib.data_url);
      };
      try {
        const info = await mountViewer(slot, { format: f.format, bytes: dataUrlToBytes(p.data_url), resolve });
        slot.append(h("p", { class: "muted small" }, `${info.meshes} mesh · ${info.triangles} tris · ${t("jobs.viewerHint")}`));
      } catch (e) { slot.append(h("p", { class: "err" }, e.message)); }
    } }, t("jobs.preview"));
    box.append(btn, slot);
  } else if (["audio", "video"].includes(f.kind) && S.media) {
    const slot = h("div", { class: "pslot" });
    const btn = h("button", { onclick: async () => {
      btn.remove();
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
    } }, t("jobs.play"));
    box.append(btn, slot);
  } else if (["audio", "video"].includes(f.kind) || f.kind === "model") {
    box.append(h("p", { class: "muted small" }, t("jobs.noViewer")));
  }
  return box;
}

// ---------- page 6: review ----------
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

async function renderReview(main) {
  const cat = await panel("catalog.status");
  setReviewCount(cat);
  main.textContent = "";
  main.append(h("h2", {}, t("nav.review")));
  if (!cat.drafts.length && !cat.pending_hosts.length) main.append(h("p", { class: "muted" }, t("review.empty")));
  if (cat.drafts.length) {
    main.append(h("h3", {}, t("review.drafts")));
    for (const d of cat.drafts) {
      const box = h("div", { class: "card wide" });
      const full = await guard(() => panel("catalog.draft", { draft_id: d.draft_id }));
      const current = await guard(() => panel("catalog.manifest", { id: d.id }));
      box.append(h("div", { class: "inline" }, h("b", {}, d.id), h("span", { class: "muted" }, " " + (d.replaces ? t("review.replaces", { v: d.replaces }) : t("review.new"))), h("span", { class: "muted small" }, " " + d.created_at)));
      if (d.new_hosts && d.new_hosts.length) box.append(h("p", {}, h("b", {}, t("review.newHosts") + ": "), d.new_hosts.map((x) => h("span", { class: "tag warn" }, x))));
      if (d.note) box.append(h("p", { class: "muted" }, `${t("review.note")}: ${d.note}`));
      if (full) {
        const before = current ? JSON.stringify(current, null, 2) : "";
        const after = JSON.stringify(full.manifest, null, 2);
        box.append(h("h4", {}, t("review.diff")), h("pre", { class: "diff" }, lineDiff(before, after).filter((x) => x[0] !== " " || !current).map(([s, l]) => h("div", { class: s === "+" ? "add" : s === "-" ? "del" : "" }, `${s} ${l}`))));
      }
      box.append(h("div", { class: "actions" },
        h("button", { class: "danger", onclick: async () => { await guard(() => panel("catalog.reject_draft", { draft_id: d.draft_id })); go("review"); } }, t("review.reject")),
        h("button", { class: "primary", onclick: async () => {
          if (await confirm(t("review.approve"), `${d.id}: ${(d.new_hosts || []).join(", ")}`, t("review.approve"))) {
            await guard(() => panel("catalog.approve_draft", { draft_id: d.draft_id })); go("review");
          }
        } }, t("review.approve"))));
      main.append(box);
    }
  }
  if (cat.pending_hosts.length) {
    main.append(h("h3", {}, t("review.hosts")));
    for (const p of cat.pending_hosts) {
      main.append(h("div", { class: "row" }, h("div", { class: "grow" }, h("b", {}, p.host), h("span", { class: "muted" }, ` · ${p.manifest} (${p.source})`)),
        h("button", { class: "primary", onclick: async () => { await guard(() => panel("catalog.approve_hosts", { hosts: [p.host] })); go("review"); } }, t("review.approve"))));
    }
  }
  if ((cat.problems || []).length) main.append(h("h3", {}, t("review.problems")), h("ul", { class: "small err" }, cat.problems.map((x) => h("li", {}, x))));
}

const RENDER = { caps: renderCaps, creds: renderCreds, routes: renderRoutes, spend: renderSpend, jobs: renderJobs, review: renderReview };

// ---------- start ----------
on("ui/themeChanged", applyTheme);
on("ui/visibilityChanged", (p) => setVisibility(p.visible !== false, undefined));
document.addEventListener("visibilitychange", () => setVisibility(undefined, document.visibilityState !== "hidden"));
try {
  const info = await request("ui/initialize", { protocolVersion: 1 });
  applyTheme(info.theme);
  setLocale(info.locale);
  S.media = !!(info.capabilities && info.capabilities.media);  // the host allows media-src data:/blob: for this page
  if (info.state && PAGES.includes(info.state.page)) S.page = info.state.page;
} catch (_e) {
  setLocale(navigator.language);
}
await go(S.page);
refreshCounts();  // once at start; the jobs or review page may already have set its own count

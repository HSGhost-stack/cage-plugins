// "顺序与切换": one capability's models in order and how Mesh picks and switches between
// them. Every change is saved at once (panel models.order); it edits the capability's
// default routing group, or a saved plan the user picks.
import { panel } from "./rpc.js";
import { t } from "./i18n.js";
import { btn, combo, empty, guard, h, help, icon, priceText, savedMark, sortable, switchEl } from "./ui.js";
import { S, capName } from "./app.js";

const KINDS = ["quota", "error", "egress"];
const MODES = ["order", "rotate", "least_used", "soonest_reset"];
const PREFS = ["quality", "cost", "speed"];

function blankGroup(cap) {
  return { id: "", title: "", capability: cap, mode: "order", members: [], failover_on: [...KINDS], failover_after_submit: true, tags: [],
    allow_write: false, vendor_tools: true, remote_mcp: false };
}

export function orderEditor(view, { onChanged, onAdd }) {
  const cap = view.capability;
  const box = h("div", { class: "order" });
  let group = JSON.parse(JSON.stringify(view.group || blankGroup(cap)));
  let plans = view.plans || [];
  const labels = Object.fromEntries((view.candidates || []).map((c) => [c.credential, c.label]));
  for (const m of view.members || []) labels[m.credential] = m.label;
  const prices = Object.fromEntries((view.candidates || []).map((c) => [c.credential + "\u0000" + c.model, c.price]));
  for (const m of view.members || []) if (m.price) prices[m.credential + "\u0000" + m.model] = m.price;
  const mark = savedMark();

  const save = async () => {
    const r = await guard(() => panel("models.order", { capability: cap, group: { ...group, make_default: !plans.length } }));
    if (!r) return;
    if (r.group) group = r.group;
    mark.show();
    if (r.empty) warn.style.display = "";
    else warn.style.display = "none";
  };
  const warn = h("div", { class: "note warn small", style: "display:none" }, t("order.nowEmpty", { cap: capName(cap) }));

  // plans
  const planRow = h("div", { class: "row wrap" });
  const drawPlans = () => {
    planRow.textContent = "";
    planRow.style.display = plans.length < 2 ? "none" : "";
    if (plans.length < 2) return;
    planRow.append(h("span", { class: "muted small" }, t("order.plan")),
      h("div", { class: "seg" }, plans.map((p) => h("button", { type: "button", class: p.id === group.id ? "on" : "", onclick: () => loadPlan(p.id) }, p.title || p.id, p.default ? " ★" : ""))));
    const cur = plans.find((p) => p.id === group.id);
    if (cur && !cur.default) planRow.append(btn(t("order.makeDefault"), async () => {
      const r = await guard(() => panel("routes.set_default", { id: group.id }));
      if (r) { onChanged(); }
    }, { size: "sm" }));
  };
  const loadPlan = async (id) => {
    const rl = await guard(() => panel("routes.list"));
    const g = rl && rl.groups.find((x) => x.id === id);
    if (!g) return;
    group = JSON.parse(JSON.stringify(g));
    drawAll();
    drawPlans();
  };

  // the order list
  const listBox = h("div", { class: "olist" });
  const addBox = h("div");
  const drawList = () => {
    sortable(listBox, group.members, (m, i, ctl) => h("div", { class: "oitem" }, ctl.handle,
      h("span", { class: "rank" + (i ? " backup" : "") }, i ? t("models.backup", { n: i }) : t("models.preferred")),
      h("b", { class: "ellipsis" }, m.model || t("models.cliDefault")),
      h("span", { class: "chip" }, icon("user"), labels[m.credential] || m.credential),
      h("span", { class: "grow" }),
      h("span", { class: "muted small" }, priceText(prices[m.credential + "\u0000" + m.model])),
      ctl.up ? h("button", { class: "btn ghost icon", type: "button", title: t("common.up"), onclick: ctl.up }, icon("arrowUp")) : null,
      ctl.down ? h("button", { class: "btn ghost icon", type: "button", title: t("common.down"), onclick: ctl.down }, icon("arrowDown")) : null,
      h("button", { class: "btn ghost icon", type: "button", title: t("order.remove"), onclick: () => { group.members.splice(i, 1); drawList(); save(); } }, icon("x"))),
    (ordered) => { group.members = ordered; drawList(); save(); });
    if (!group.members.length) listBox.append(h("div", { class: "muted small" }, t("order.listEmpty")));
    addBox.textContent = "";
    const have = new Set(group.members.map((m) => m.credential + "\u0000" + m.model));
    const free = (view.candidates || []).filter((c) => !have.has(c.credential + "\u0000" + c.model));
    if (!(view.candidates || []).length) {
      addBox.append(empty("alert", "", t("order.noCandidates", { cap: capName(cap) }), btn(t("models.add"), onAdd, { kind: "primary", size: "sm", icon: "plus" }), true));
    } else if (free.length) {
      addBox.append(combo(t("order.addPlaceholder"), free.map((c) => ({ label: c.label, sub: c.model || t("models.cliDefault"), right: priceText(c.price), value: c })), (c) => {
        group.members.push({ credential: c.credential, model: c.model, params: {}, aux_models: [] });
        drawList();
        save();
      }));
    } else {
      addBox.append(h("div", { class: "row small muted" }, t("order.allAdded"), btn(t("models.add"), onAdd, { size: "sm", kind: "ghost", icon: "plus" })));
    }
  };

  // failover switch, modes, advanced
  const foBox = h("div");
  const modeBox = h("div", { class: "modes" });
  const adv = h("details", { class: "adv" });
  const drawFo = () => {
    foBox.textContent = "";
    foBox.append(h("div", { class: "row" }, switchEl(group.failover_on.length > 0, (on) => { group.failover_on = on ? [...KINDS] : []; drawAdv(); save(); }, t("order.autoSwitch")),
      help(t("order.autoSwitchHelp"))));
  };
  const drawModes = () => {
    modeBox.textContent = "";
    for (const m of MODES) {
      const input = h("input", { type: "radio", name: "mode-" + cap, checked: group.mode === m, onchange: () => { group.mode = m; drawModes(); save(); } });
      modeBox.append(h("label", { class: "mode" + (group.mode === m ? " on" : "") }, input, h("div", {}, h("b", {}, t("mode." + m)), h("span", {}, t("moded." + m)))));
    }
  };
  const drawAdv = () => {
    adv.textContent = "";
    adv.append(h("summary", {}, icon("chevron"), t("order.advanced")));
    const body = h("div", { class: "advbody" });
    body.append(h("div", { class: "row wrap" }, h("span", { class: "small", style: "font-weight:600" }, t("order.switchOn")),
      KINDS.map((k) => h("label", { class: "check small" }, h("input", { type: "checkbox", checked: group.failover_on.includes(k), onchange: (e) => {
        group.failover_on = e.target.checked ? [...new Set([...group.failover_on, k])] : group.failover_on.filter((x) => x !== k);
        drawFo(); save();
      } }), t("fo." + k))), help(t("order.switchOnHelp"))));
    body.append(h("div", { class: "row" }, switchEl(group.failover_after_submit !== false, (on) => { group.failover_after_submit = on; save(); }, t("order.afterSubmit")), help(t("order.afterSubmitHelp"))));
    body.append(h("div", { class: "row wrap" }, h("span", { class: "small", style: "font-weight:600" }, t("order.prefs")),
      PREFS.map((p) => h("label", { class: "check small" }, h("input", { type: "checkbox", checked: (group.tags || []).includes(p), onchange: (e) => {
        group.tags = e.target.checked ? [...new Set([...(group.tags || []), p])] : (group.tags || []).filter((x) => x !== p);
        save();
      } }), t("pref." + p))), help(t("order.prefsHelp"))));
    if (cap === "code") body.append(h("div", { class: "row" }, switchEl(!!group.allow_write, (on) => { group.allow_write = on; save(); }, t("order.allowWrite")), help(t("order.allowWriteHelp"))));
    if (cap === "code" || cap === "chat") {
      body.append(h("div", { class: "row" }, switchEl(group.vendor_tools !== false, (on) => { group.vendor_tools = on; save(); }, t("order.vendorTools")), help(t("order.vendorToolsHelp"))));
      body.append(h("div", { class: "row" }, switchEl(!!group.remote_mcp, (on) => { group.remote_mcp = on; save(); }, t("order.remoteMcp")), help(t("order.remoteMcpHelp"))));
    }
    if (cap === "code") body.append(auxBox());
    const planName = h("input", { placeholder: t("order.planName"), style: "width:200px" });
    body.append(h("div", { class: "row wrap" }, h("span", { class: "small", style: "font-weight:600" }, t("order.saveAs")), planName,
      btn(t("order.saveAsBtn"), async () => {
        const r = await guard(() => panel("models.save_plan", { capability: cap, title: planName.value, group }));
        if (r) { planName.value = ""; plans = [...plans, { id: r.group.id, title: r.group.title, default: false }]; drawPlans(); mark.show(); }
      }, { size: "sm" }), help(t("order.saveAsHelp"))));
    adv.append(body);
  };
  const auxBox = () => {
    // a code agent's helper models: other models of the same account, ticked per member
    const wrap = h("div", { class: "stack tight" }, h("div", { class: "row" }, h("span", { class: "small", style: "font-weight:600" }, t("order.aux")), help(t("order.auxHelp"))));
    for (const m of group.members) {
      const mine = (view.candidates || []).filter((c) => c.credential === m.credential && c.model && c.model !== m.model).map((c) => c.model);
      const others = [...new Set([...mine, ...(m.aux_models || [])])];
      wrap.append(h("div", { class: "row wrap small" }, h("span", { class: "muted" }, `${labels[m.credential] || m.credential} · ${m.model || t("models.cliDefault")}:`),
        others.length ? others.map((x) => h("label", { class: "check" }, h("input", { type: "checkbox", checked: (m.aux_models || []).includes(x), onchange: (e) => {
          m.aux_models = e.target.checked ? [...new Set([...(m.aux_models || []), x])] : (m.aux_models || []).filter((y) => y !== x);
          save();
        } }), x)) : h("span", { class: "muted" }, t("order.auxNone"))));
    }
    return wrap;
  };

  const drawAll = () => { drawList(); drawFo(); drawModes(); drawAdv(); };
  box.append(
    h("div", { class: "row" }, h("h3", { class: "grow" }, t("order.title", { cap: capName(cap) })), mark,
      btn(t("common.done"), () => { S.openOrder.delete(cap); onChanged(); }, { size: "sm" })),
    planRow,
    h("div", { class: "stack tight" }, h("div", { class: "small muted" }, t("order.listHint")), listBox, addBox),
    warn, foBox,
    h("div", { class: "stack tight" }, h("div", { class: "small", style: "font-weight:600" }, t("order.how")), modeBox),
    adv);
  drawPlans();
  drawAll();
  return box;
}

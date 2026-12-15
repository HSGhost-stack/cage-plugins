"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
const CUSTOM_PROJECT = "__custom__";
const GLOBAL_SCOPE = "__global__";
let serial = 0, active = false, accounts = [], messages = [], approval = null;
let panelState = null, selectedProject = "", savedViewState = null, autoExpandedAuth = false;
let selectedDefaultsScope = GLOBAL_SCOPE;
const labels = {send:"发送", create:"新建", reply:"查看回复", stop:"停止", review:"审批"};
const optionLabels = {model:"模型", effort:"推理强度", approval_policy:"审批策略", sandbox:"沙箱权限"};
const effortLabels = {low:"轻度 (low)", medium:"中 (medium)", high:"高 (high)", xhigh:"超高 (xhigh)", max:"最高 (max)"};
const approvalLabels = {never:"不审批 (never)", "on-request":"按需审批 (on-request)", untrusted:"非信任审批 (untrusted)"};
const sandboxLabels = {"danger-full-access":"完全访问 (danger-full-access)", "workspace-write":"工作区写入 (workspace-write)", "read-only":"只读 (read-only)"};
const states = {running:"处理中", completed:"已完成", pending:"等待同步", queued:"已排队",
                failed:"失败", stopped:"已停止", interrupted:"已中断", cancelled:"已取消"};

function rpc(method, params) {
  return new Promise((resolve, reject) => {
    const id = ++serial;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error("请求超时，请先核对桌面端状态再重试。"));
    }, 60000);
    pending.set(id, {resolve, reject, timer});
    parent.postMessage({jsonrpc:"2.0", id, method, params}, "*");
  });
}
function theme(value) {
  for (const [key, color] of Object.entries(value?.tokens || {}))
    document.documentElement.style.setProperty("--" + key, color);
  document.documentElement.style.colorScheme = value?.scheme || "light";
}
window.addEventListener("message", event => {
  const msg = event.data;
  if (event.source !== parent || msg?.jsonrpc !== "2.0") return;
  if (msg.method === "ui/themeChanged") return theme(msg.params);
  if (msg.method) return;
  const task = pending.get(msg.id);
  if (!task) return;
  pending.delete(msg.id);
  clearTimeout(task.timer);
  if (msg.error) task.reject(new Error(msg.error.message));
  else task.resolve(msg.result);
});
async function call(name, args = {}) {
  const result = await rpc("tools/call", {name:"link_" + name, arguments:args});
  const text = result.content[0].text;
  if (result.isError) throw new Error(text);
  return JSON.parse(text);
}
const title = p => p.client + " · " + p.account;
const routeKey = r => r.client + "\0" + r.account;

function currentProject() {
  return selectedProject || panelState?.default_project || "";
}

async function persistSelectedProject() {
  if (!panelState) return;
  try {
    await rpc("ui/setState", {
      state: {project: currentProject(), defaultProject: panelState.default_project || ""},
    });
  } catch { /* Host state persistence is optional. */ }
}

function projectOptionLabel(entry) {
  const tags = [];
  if (entry.active) tags.push("当前项目");
  else if (entry.shared) tags.push("共享目录");
  if (entry.desktop_authorized_count > 0) tags.push(`已授权 ${entry.desktop_authorized_count} 个账号`);
  else if (entry.authorized_count > 0) tags.push("仅可续聊/只读");
  else tags.push("未授权");
  if (!entry.exists) tags.push("目录不存在");
  return `${entry.path}（${tags.join(" · ")}）`;
}

function renderProjects() {
  const select = el("project");
  const projects = panelState?.projects || [];
  const options = projects.map(p => new Option(projectOptionLabel(p), p.path));
  options.push(new Option("输入其他目录路径…", CUSTOM_PROJECT));
  select.replaceChildren(...options);

  const proj = currentProject();
  if (proj && projects.some(p => p.path === proj)) {
    select.value = proj;
    el("custom-project-row").hidden = true;
  } else if (proj) {
    select.value = CUSTOM_PROJECT;
    el("custom-project-row").hidden = false;
    el("custom-project").value = proj;
  } else {
    el("custom-project-row").hidden = true;
  }

  const info = projects.find(p => p.path === proj);
  const parts = [];
  if (proj) parts.push(`当前目标：${proj}`);
  if (info?.active) parts.push("工作台当前打开目录");
  if (info && !info.exists) parts.push("提示：该目录当前未挂载或不存在");
  el("project-meta").textContent = parts.join(" · ");
}

function syncQuickAllState() {
  const boxes = [...el("quick-targets").querySelectorAll("input[type=checkbox]")];
  const all = el("quick-all");
  all.checked = boxes.length > 0 && boxes.every(b => b.checked);
  all.indeterminate = boxes.some(b => b.checked) && !all.checked;
  el("quick-authorize").disabled = active || !boxes.some(b => b.checked) || !currentProject();
}

function renderAuthHelper() {
  const helper = el("auth-helper");
  const routes = panelState?.routes || [];
  const proj = currentProject();
  if (accounts.length > 0) {
    helper.hidden = true;
    return;
  }
  helper.hidden = false;
  if (panelState?.config_error) {
    el("auth-helper-text").textContent = "路由配置读取失败：" + panelState.config_error;
    el("jump-wrap").hidden = true;
    el("quick-auth-wrap").hidden = true;
    return;
  }
  if (!routes.length) {
    el("auth-helper-text").textContent = "尚未配置可用账号路由，请先在环境中运行 configure.py 创建 routes.json。";
    el("jump-wrap").hidden = true;
    el("quick-auth-wrap").hidden = true;
    return;
  }

  const authorizedProjects = (panelState?.projects || []).filter(p => p.desktop_authorized_count > 0 && p.path !== proj);
  el("auth-helper-text").textContent = proj
    ? `目录 ${proj} 尚未授权给任何支持新建桌面会话的账号。`
    : "请先选择一个目标项目目录。";

  const jumpWrap = el("jump-wrap");
  const jumpList = el("jump-authorized");
  if (authorizedProjects.length > 0) {
    jumpWrap.hidden = false;
    jumpList.replaceChildren(...authorizedProjects.map(item => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "small";
      btn.textContent = `${item.path} (${item.desktop_authorized_count})`;
      btn.onclick = () => run(async () => {
        selectedProject = item.path;
        await persistSelectedProject();
        await refresh();
      });
      return btn;
    }));
  } else {
    jumpWrap.hidden = true;
    jumpList.replaceChildren();
  }

  const creatable = routes.filter(r => r.can_create_desktop && !r.workspaces.includes(proj));
  const quickWrap = el("quick-auth-wrap");
  const targetsBox = el("quick-targets");
  if (proj && creatable.length > 0) {
    quickWrap.hidden = false;
    targetsBox.replaceChildren(...creatable.map(r => {
      const lbl = document.createElement("label");
      lbl.className = "check";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.value = routeKey(r);
      cb.dataset.client = r.client;
      cb.dataset.account = r.account;
      cb.onchange = syncQuickAllState;
      lbl.append(cb, document.createTextNode(title(r)));
      return lbl;
    }));
    el("quick-all").onchange = () => {
      const checked = el("quick-all").checked;
      targetsBox.querySelectorAll("input[type=checkbox]").forEach(cb => { cb.checked = checked; });
      syncQuickAllState();
    };
    syncQuickAllState();
  } else {
    quickWrap.hidden = true;
    targetsBox.replaceChildren();
  }
}

async function authorizeWorkspaces(action, workspace, targets, label) {
  const targetNames = targets.map(t => `${t.client} · ${t.account}`).join("、");
  const verb = action === "add" ? "授权访问目录" : "移除目录授权";
  const result = await rpc("ui/confirm", {
    title: label,
    message: `${verb}：${workspace}\n涉及账号：${targetNames}\n\n确认后将更新用户路由配置 routes.json 并立即生效。`,
    confirmLabel: label,
    danger: action === "remove",
  });
  if (!result.confirmed) return;
  await call("authorize", {action, workspace, targets});
  await refresh();
  try {
    await rpc("ui/notify", {message: action === "add" ? `已授权目录 ${workspace}` : `已移除目录 ${workspace}`, tone: "info"});
  } catch { /* Notifications are optional. */ }
}

function renderRoutesManager() {
  const routes = panelState?.routes || [];
  const proj = currentProject();
  const authorizedDesktopCount = routes.filter(r => r.can_create_desktop && r.workspaces.includes(proj)).length;
  el("auth-summary").textContent = routes.length
    ? `目录授权管理（${routes.length} 个账号 · 当前目录已授权 ${authorizedDesktopCount}/${routes.length}）`
    : "目录授权管理（未配置路由）";

  if (panelState?.config_path) {
    el("config-source").textContent = panelState.using_fallback
      ? `当前读取本地预设：${panelState.config_path}（首次授权修改将保存至 ${panelState.primary_config}）`
      : `当前配置文件：${panelState.config_path}（修改后自动热重载）`;
  } else {
    el("config-source").textContent = `未找到配置文件（期望路径：${panelState?.primary_config || "routes.json"}）`;
  }

  el("no-routes").hidden = routes.length > 0;
  const list = el("routes-list");
  if (!routes.length) {
    list.replaceChildren();
    return;
  }

  const candidateDirs = (panelState?.projects || []).map(p => p.path);
  list.replaceChildren(...routes.map(r => {
    const card = document.createElement("div");
    card.className = "route-card";

    const head = document.createElement("div");
    head.className = "row";
    const strong = document.createElement("strong");
    strong.textContent = title(r);
    const meta = document.createElement("small");
    meta.className = "end";
    meta.textContent = `${r.surfaces.join(" / ")} · ${r.actions.map(x => labels[x] || x).join(" · ")}`;
    head.append(strong, meta);

    const chips = document.createElement("div");
    chips.className = "chips";
    if (!r.workspaces.length) {
      const empty = document.createElement("small");
      empty.textContent = "尚未授权任何目录";
      chips.append(empty);
    } else {
      for (const ws of r.workspaces) {
        const chip = document.createElement("span");
        chip.className = "chip";
        const code = document.createElement("code");
        code.textContent = ws;
        const rm = document.createElement("button");
        rm.type = "button";
        rm.className = "small";
        rm.textContent = "移除";
        rm.onclick = () => run(() => authorizeWorkspaces("remove", ws, [{client: r.client, account: r.account}], "移除目录授权"));
        chip.append(code, rm);
        chips.append(chip);
      }
    }

    card.append(head, chips);

    const addable = candidateDirs.filter(d => !r.workspaces.includes(d));
    if (addable.length > 0) {
      const addRow = document.createElement("div");
      addRow.className = "row";
      const picker = document.createElement("select");
      picker.className = "grow";
      picker.setAttribute("aria-label", `为 ${title(r)} 选择要授权的目录`);
      picker.replaceChildren(...addable.map(d => new Option(d, d)));
      if (proj && addable.includes(proj)) picker.value = proj;
      const addBtn = document.createElement("button");
      addBtn.type = "button";
      addBtn.className = "small";
      addBtn.textContent = "授权添加";
      addBtn.onclick = () => run(() => authorizeWorkspaces("add", picker.value, [{client: r.client, account: r.account}], "授权目录访问"));
      addRow.append(picker, addBtn);
      card.append(addRow);
    }
    return card;
  }));

  if (!autoExpandedAuth && (accounts.length === 0 || panelState?.config_error)) {
    el("auth-details").open = true;
    autoExpandedAuth = true;
  }
}

function formatDefaults(defs) {
  const parts = [];
  if (defs?.model) parts.push("模型 " + defs.model);
  if (defs?.effort) parts.push("强度 " + (effortLabels[defs.effort] || defs.effort));
  if (defs?.approval_policy) parts.push("审批 " + (approvalLabels[defs.approval_policy] || defs.approval_policy));
  if (defs?.sandbox) parts.push("沙箱 " + (sandboxLabels[defs.sandbox] || defs.sandbox));
  return parts.length ? parts.join(" · ") : "全部跟随目标应用默认";
}

function selectedDefaultsRoute() {
  if (!panelState || selectedDefaultsScope === GLOBAL_SCOPE) return null;
  return (panelState.routes || []).find(r => routeKey(r) === selectedDefaultsScope) || null;
}

function syncDefaultsControls() {
  const scopeEl = el("defaults-scope");
  if (!scopeEl) return;
  const routes = panelState?.routes || [];
  const hasRoutes = routes.length > 0 && !panelState?.config_error;
  const route = selectedDefaultsRoute();
  const defs = route ? (route.defaults || {}) : (panelState?.defaults || {});
  const supported = route ? (route.supported_options || []) : ["model", "effort", "approval_policy", "sandbox"];

  el("def-model").value = defs.model || "";
  el("def-effort").value = defs.effort || "";
  el("def-approval").value = defs.approval_policy || "";
  el("def-sandbox").value = defs.sandbox || "";

  el("def-model").disabled = active || !hasRoutes || !supported.includes("model");
  el("def-effort").disabled = active || !hasRoutes || !supported.includes("effort");
  el("def-approval").disabled = active || !hasRoutes || !supported.includes("approval_policy");
  el("def-sandbox").disabled = active || !hasRoutes || !supported.includes("sandbox");
  el("defaults-save").disabled = active || !hasRoutes;
  el("defaults-clear").disabled = active || !hasRoutes;

  if (!hasRoutes) {
    el("defaults-support").textContent = "配置路由后即可保存默认参数。";
  } else if (route) {
    const names = supported.length ? supported.map(k => optionLabels[k] || k).join("、") : "暂无可透传项";
    const eff = formatDefaults(route.effective_defaults || {});
    el("defaults-support").textContent = `${title(route)} 支持透传：${names} · 当前生效：${eff}`;
  } else {
    el("defaults-support").textContent = "全局默认会对所有账号生效（目标客户端不支持的字段会自动跳过）。";
  }
}

function renderDefaultsManager() {
  const scopeEl = el("defaults-scope");
  if (!scopeEl) return;
  const routes = panelState?.routes || [];
  const options = [new Option("全局默认（所有账号）", GLOBAL_SCOPE)];
  for (const r of routes) {
    const tag = Object.keys(r.defaults || {}).length ? " · 已自定义" : "";
    options.push(new Option(`${title(r)}${tag}`, routeKey(r)));
  }
  scopeEl.replaceChildren(...options);
  if (selectedDefaultsScope !== GLOBAL_SCOPE && !routes.some(r => routeKey(r) === selectedDefaultsScope)) {
    selectedDefaultsScope = GLOBAL_SCOPE;
  }
  scopeEl.value = selectedDefaultsScope;

  const globalCount = Object.keys(panelState?.defaults || {}).length;
  const routeCount = routes.filter(r => Object.keys(r.defaults || {}).length > 0).length;
  const summaryTags = [];
  if (globalCount) summaryTags.push(`全局 ${globalCount} 项`);
  if (routeCount) summaryTags.push(`${routeCount} 个账号自定义`);
  el("defaults-summary").textContent = summaryTags.length
    ? `默认模型与策略设置（${summaryTags.join(" · ")}）`
    : "默认模型与策略设置（当前跟随目标应用默认）";

  syncDefaultsControls();
}

async function saveDefaults(clearAll) {
  const route = selectedDefaultsRoute();
  const scope = route ? "route" : "global";
  const supported = route ? (route.supported_options || []) : ["model", "effort", "approval_policy", "sandbox"];
  const defaults = {};
  const map = {
    model: clearAll ? "" : el("def-model").value.trim(),
    effort: clearAll ? "" : el("def-effort").value,
    approval_policy: clearAll ? "" : el("def-approval").value,
    sandbox: clearAll ? "" : el("def-sandbox").value,
  };
  for (const key of supported) defaults[key] = map[key];

  const targetName = route ? title(route) : "全局默认（所有账号）";
  const summary = clearAll ? "清空该范围全部默认覆盖，改回跟随上级或应用默认" : formatDefaults(defaults);
  const danger = !clearAll && (defaults.approval_policy === "never" || defaults.sandbox === "danger-full-access");
  const titleText = clearAll ? "清空默认设置" : "保存默认设置";
  const result = await rpc("ui/confirm", {
    title: titleText,
    message: `作用范围：${targetName}\n生效内容：${summary}\n\n确认后将写入 routes.json 并立即生效。`,
    confirmLabel: titleText,
    danger,
  });
  if (!result.confirmed) return;
  const args = {scope, defaults};
  if (route) {
    args.client = route.client;
    args.account = route.account;
  }
  await call("defaults", args);
  await refresh();
  try {
    await rpc("ui/notify", {message: clearAll ? `已清空 ${targetName} 的默认设置` : `已保存 ${targetName} 的默认设置`, tone: "info"});
  } catch { /* Notifications are optional. */ }
}

function updateAccount() {
  const a = accounts[el("account").selectedIndex];
  const proj = currentProject();
  const supported = a?.supported_options || [];
  if (a) {
    el("scope").textContent = `将在 ${a.project} 新建桌面会话`;
    el("powers").textContent = a.actions.map(x => labels[x] || x).join(" · ");
    if (el("account-defaults")) {
      const supText = supported.length ? supported.map(k => optionLabels[k] || k).join(" / ") : "无额外透传项";
      el("account-defaults").textContent = `默认生效：${formatDefaults(a.defaults || {})}（可透传：${supText}）`;
    }
  } else {
    el("scope").textContent = proj ? `目录 ${proj} 暂无已授权的可新建桌面会话账号` : "当前目录没有可新建桌面会话的账号";
    el("powers").textContent = "";
    if (el("account-defaults")) el("account-defaults").textContent = "";
  }
  const sendFields = [["send-model", "model"], ["send-effort", "effort"], ["send-approval", "approval_policy"], ["send-sandbox", "sandbox"]];
  for (const [id, key] of sendFields) {
    const field = el(id);
    if (!field) continue;
    const ok = !!a && supported.includes(key);
    field.disabled = active || !ok;
    if (!ok) field.value = "";
  }
  el("send").disabled = active || !a || !el("text").value.trim();
  if (el("quick-targets").childElementCount > 0) syncQuickAllState();
}

async function run(action) {
  if (active) return;
  active = true;
  el("error").textContent = "";
  const controls = document.querySelectorAll("button,select,textarea,input");
  controls.forEach(c => c.disabled = true);
  try { await action(); }
  catch (error) { el("error").textContent = error.message; }
  finally {
    active = false;
    controls.forEach(c => c.disabled = false);
    if (!accounts.length) el("account").disabled = true;
    updateAccount();
    syncDefaultsControls();
  }
}

async function review() {
  approval = null;
  el("detail").hidden = el("request").hidden = el("stop").hidden = true;
  el("status").textContent = "";
  const item = messages.find(m => m.ticket === el("tickets").value);
  if (!item) return;
  const r = await call("review", {ticket:item.ticket});
  el("where").textContent = title(item.peer) + "  /  " + item.peer.workspace + "  ·  " + item.peer.id;
  el("detail").hidden = false;
  el("status").textContent = r.needs_approval ? "等待审批" : states[r.status] || r.status;
  el("prompt").textContent = r.prompt || "等待同步";
  el("progress").textContent = r.progress || "";
  el("answer").textContent = r.error || r.text || (r.needs_approval && !r.approval ? "请在原客户端处理审批。" : "");
  el("stop").hidden = !r.can_stop;
  if (!r.approval) return;
  approval = r.approval;
  el("request").hidden = false;
  el("tool").textContent = "请求权限 · " + approval.tool;
  el("warning").textContent = approval.preview ? "只显示部分内容，请在原客户端核对完整变更。" : "请核对操作范围后决定。";
  el("input").textContent = JSON.stringify(approval.input, null, 2);
}

async function refresh(selected = el("tickets").value) {
  panelState = await call("state", selectedProject ? {project: selectedProject} : {});
  if (!selectedProject) {
    if (savedViewState?.project && savedViewState.defaultProject === panelState.default_project) {
      selectedProject = savedViewState.project;
    } else {
      selectedProject = panelState.default_project || panelState.projects[0]?.path || "";
    }
    savedViewState = null;
    if (selectedProject && selectedProject !== panelState.selected_project) {
      panelState = await call("state", {project: selectedProject});
    }
  }

  const proj = currentProject();
  if ((panelState.routes || []).length > 0 && !panelState.config_error) {
    const args = proj ? {project: proj} : {};
    accounts = (await call("accounts", args)).filter(a => a.project_allowed && a.surfaces.includes("desktop")
               && a.actions.includes("create") && a.actions.includes("send"));
  } else {
    accounts = [];
  }

  renderProjects();
  const accountEl = el("account");
  const last = accountEl.value;
  if (accounts.length > 0) {
    accountEl.disabled = false;
    accountEl.replaceChildren(...accounts.map(a => new Option(title(a), title(a))));
    if (accounts.some(a => title(a) === last)) accountEl.value = last;
  } else {
    accountEl.disabled = true;
    accountEl.replaceChildren(new Option("当前目录暂无可用账号", ""));
  }

  renderAuthHelper();
  renderDefaultsManager();
  renderRoutesManager();

  messages = await call("activity");
  el("empty").hidden = !!messages.length;
  el("tickets").hidden = !messages.length;
  el("tickets").replaceChildren(...messages.map(m =>
    new Option(new Date(m.sent * 1000).toLocaleTimeString() + " · " + title(m.peer) + " · " + m.peer.id.slice(0, 8), m.ticket)));
  if (messages.some(m => m.ticket === selected)) el("tickets").value = selected;
  await review();
}

el("project").onchange = () => {
  const value = el("project").value;
  if (value === CUSTOM_PROJECT) {
    el("custom-project-row").hidden = false;
    el("custom-project").focus();
    return;
  }
  run(async () => {
    selectedProject = value;
    await persistSelectedProject();
    await refresh();
  });
};

el("apply-custom").onclick = () => run(async () => {
  const value = el("custom-project").value.trim();
  if (!value || !value.startsWith("/")) throw new Error("请输入以 / 开头的目标项目目录绝对路径。");
  const prev = selectedProject;
  selectedProject = value;
  try {
    await refresh();
    await persistSelectedProject();
  } catch (error) {
    selectedProject = prev;
    throw error;
  }
});

el("custom-project").onkeydown = event => {
  if (event.key === "Enter") {
    event.preventDefault();
    el("apply-custom").click();
  }
};

el("quick-authorize").onclick = () => run(async () => {
  const targets = [...el("quick-targets").querySelectorAll("input[type=checkbox]:checked")]
    .map(cb => ({client: cb.dataset.client, account: cb.dataset.account}));
  if (!targets.length) return;
  await authorizeWorkspaces("add", currentProject(), targets, "授权目录访问");
});

el("send").onclick = () => run(async () => {
  const selectedAcc = accounts[el("account").selectedIndex];
  const {client, account} = selectedAcc;
  const supported = selectedAcc.supported_options || [];
  const args = {client, account, new_session:true, surface:"desktop", text:el("text").value};
  const proj = currentProject();
  if (proj) args.project = proj;
  const overrides = [
    ["send-model", "model", true],
    ["send-effort", "effort", false],
    ["send-approval", "approval_policy", false],
    ["send-sandbox", "sandbox", false],
  ];
  for (const [id, key, trim] of overrides) {
    const field = el(id);
    if (!field || !supported.includes(key)) continue;
    const val = trim ? field.value.trim() : field.value;
    if (val) args[key] = val;
  }
  const sent = await call("send", args);
  el("text").value = "";
  await refresh(sent.ticket);
});

if (el("defaults-scope")) {
  el("defaults-scope").onchange = () => {
    selectedDefaultsScope = el("defaults-scope").value;
    syncDefaultsControls();
  };
}
if (el("defaults-save")) el("defaults-save").onclick = () => run(() => saveDefaults(false));
if (el("defaults-clear")) el("defaults-clear").onclick = () => run(() => saveDefaults(true));

function decide(action, label, danger) {
  return () => run(async () => {
    const ticket = el("tickets").value;
    const args = action === "stop" ? {ticket} : {ticket, approval:approval.id, allow:action === "allow"};
    const result = await rpc("ui/confirm", {title:label, message:el("where").textContent, confirmLabel:label, danger});
    if (!result.confirmed) return;
    await call(action === "stop" ? "stop" : "decide", args);
    await review();
  });
}

el("allow").onclick = decide("allow", "批准本次请求", true);
el("deny").onclick = decide("deny", "拒绝本次请求", false);
el("stop").onclick = decide("stop", "停止本轮", true);
el("refresh").onclick = () => run(() => refresh());
el("tickets").onchange = () => run(review);
el("account").onchange = el("text").oninput = updateAccount;
run(async () => {
  const init = await rpc("ui/initialize", {protocolVersion:1});
  theme(init.theme);
  savedViewState = init.state || null;
  await refresh();
});

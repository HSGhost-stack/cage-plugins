"use strict";
const el = id => document.getElementById(id);
const pending = new Map();
let serial = 0, active = false, accounts = [], messages = [], approval = null;
const labels = {send:"发送", create:"新建", reply:"查看回复", stop:"停止", review:"审批"};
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
function updateAccount() {
  const a = accounts[el("account").selectedIndex];
  el("scope").textContent = a?.project || "当前目录没有可新建桌面会话的账号";
  el("powers").textContent = a?.actions.map(x => labels[x] || x).join(" · ") || "";
  el("send").disabled = active || !a || !el("text").value.trim();
}
async function run(action) {
  if (active) return;
  active = true;
  el("error").textContent = "";
  const controls = document.querySelectorAll("button,select,textarea");
  controls.forEach(c => c.disabled = true);
  try { await action(); }
  catch (error) { el("error").textContent = error.message; }
  finally {
    active = false;
    controls.forEach(c => c.disabled = false);
    updateAccount();
  }
}
const title = p => p.client + " · " + p.account;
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
  accounts = (await call("accounts")).filter(a => a.project_allowed && a.surfaces.includes("desktop")
             && a.actions.includes("create") && a.actions.includes("send"));
  const last = el("account").value;
  el("account").replaceChildren(...accounts.map(a => new Option(title(a))));
  if (accounts.some(a => title(a) === last)) el("account").value = last;
  messages = await call("activity");
  el("empty").hidden = !!messages.length;
  el("tickets").hidden = !messages.length;
  el("tickets").replaceChildren(...messages.map(m =>
    new Option(new Date(m.sent * 1000).toLocaleTimeString() + " · " + title(m.peer) + " · " + m.peer.id.slice(0, 8), m.ticket)));
  if (messages.some(m => m.ticket === selected)) el("tickets").value = selected;
  await review();
}
el("send").onclick = () => run(async () => {
  const {client, account} = accounts[el("account").selectedIndex];
  const sent = await call("send", {client, account, new_session:true, surface:"desktop", text:el("text").value});
  el("text").value = "";
  await refresh(sent.ticket);
});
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
  theme((await rpc("ui/initialize", {protocolVersion:1})).theme);
  await refresh();
});

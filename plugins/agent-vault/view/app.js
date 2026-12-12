const pending = new Map();
let nextId = 1;

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, { resolve, reject });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function applyTheme(theme) {
  document.documentElement.dataset.scheme = theme?.scheme || "light";
  if (!theme || !theme.tokens) return;
  for (const [key, value] of Object.entries(theme.tokens)) {
    document.documentElement.style.setProperty(`--${key}`, value);
  }
}

window.addEventListener("message", (event) => {
  const message = event.data;
  if (event.source !== window.parent || !message || message.jsonrpc !== "2.0") return;
  if (message.method === "ui/themeChanged") {
    applyTheme(message.params);
    return;
  }
  const entry = pending.get(message.id);
  if (!entry) return;
  pending.delete(message.id);
  if (message.error) entry.reject(new Error(message.error.message || "request failed"));
  else entry.resolve(message.result);
});

const $ = id => document.getElementById(id);
const esc = value => String(value ?? "").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const btn = (act,label,cls="",value="",disabled=false) => `<button data-act="${act}" data-value="${esc(value)}" class="${cls}" ${disabled?"disabled":""}>${esc(label)}</button>`;
const tag = (s,warn=false)=>`<span class="tag ${warn?'warn':''}">${esc(s)}</span>`;
const title = (s,right="")=>`<div class="title"><h2>${esc(s)}</h2>${right}</div>`;
const card = html=>`<div class="card">${html}</div>`;
const row = (label,note,right="")=>`<div class="row"><div><h3>${esc(label)}</h3><small>${esc(note)}</small></div>${right}</div>`;
const empty = text=>`<div class="empty">${esc(text)}</div>`;
const option = (v,t,current)=>`<option value="${esc(v)}" ${current===v?'selected':''}>${esc(t)}</option>`;
const select = (id,label,opts)=>`<label>${label}<select id="${id}">${opts}</select></label>`;
const sizeLabel = n=>n<1048576?Math.max(1,Math.round(n/1024))+" KB":(n/1048576).toFixed(1)+" MB";
const fmt = d => new Date(d).toLocaleString("zh-CN",{month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});
const types = {skills:"个人技能",rules:"偏好",memory:"记忆",sessions:"历史会话"};
const actions = {added:"新增",removed:"移除",modified:"变更",merge:"合并",same:"相同",conflict:"冲突",create:"新增"};
const origins = {zip:"ZIP 导入",auto:"自动备份",manual:"手动备份"};
const tabs = {home:"概览",transfer:"导入",search:"查阅",history:"版本"};
let state,tab="home",version="",target="codex",source="auto",busy=false,plan=null,changes=null,hits=null,detail=null,kind="all",query="",exported="",zipPath="",dest="local",skipped=null;
const name = id=>state.targets.find(a=>a.id===id)?.name || (id==="antigravity-migrated"?"Antigravity 迁移版":id);
const current = ()=>state.versions.find(v=>v.id===version);
const versions = ()=>select("version","备份版本",state.versions.map((v,i)=>option(v.id,`${i===0?'最新 · ':''}${fmt(v.created)} · ${origins[v.origin]} · ${v.id.slice(0,4)}`,version)).join(""));
const art = `<svg class="art" viewBox="0 0 160 156" fill="none" aria-hidden="true">
<circle cx="92" cy="78" r="72" stroke="#ffffff20"/><circle cx="92" cy="78" r="60" stroke="#ffffff20"/>
<g transform="translate(12 0) rotate(-9 78 80)"><path d="M24 65L77 45 126 65 74 86Z" fill="#074A46"/>
<path d="M37 42L79 28 90 33 90 80 37 87Z" fill="#ffc780"/><path d="M50 48L105 33 105 90 50 94Z" fill="#C0F2DB"/>
<path d="M59 54L115 40 115 92 59 102Z" fill="#F2FFEB"/><path d="M67 62L105 52M67 69L91 63" stroke="#6BA49A" stroke-width="3"/>
<path d="M24 65L74 84 74 128 24 107Z" fill="#76D2B9"/><path d="M74 84L126 65 126 108 74 128Z" fill="#35A58D"/>
<path d="M38 82L61 91 61 101 38 92Z" fill="#E5FFF1"/><path d="M44 89L55 93" stroke="#166F60" stroke-width="2"/></g>
<path d="M33 22v14m-7-7h14M134 107v10m-5-5h10" stroke="#FAD696" stroke-width="2" stroke-linecap="round"/></svg>`;

function skippedList(r) {
  if (!r?.skipped_count) return "";
  return `<details><summary class="warn">跳过 ${r.skipped_count} 项 · 查看原因</summary>${r.skipped.map(x=>`<p>${esc(x.path)} · ${esc(x.reason)}</p>`).join("")}${r.skipped_count>r.skipped.length?"仅列出前 "+r.skipped.length+" 项":""}</details>`;
}
function home(){
  const v=state.versions[0], c=v?.counts;
  return `<div class="hero">${art}<div class="label">${v?"最近一次备份":"个人资料 · 本机保存"}</div>
  <h2>${v?fmt(v.created):"创建第一份备份"}</h2>
  <p>${v?`${origins[v.origin]} · ${sizeLabel(v.size)} · ${c.variants} 个技能版本`:"保留各端原文件。备份后，已接入的助手可查询记忆和历史会话。"}</p>
  <div class="actions">${btn("backup","立即备份")}${btn("diff","查看差异")}</div></div>
  <div class="metrics">${Object.entries(types).map(([k,t])=>`<div><b>${c?.[k]??"—"}</b>${t}</div>`).join("")}</div>
  ${c?.redacted?`<div class="notice">已脱敏备份 ${c.redacted} 份历史资料 ${btn("masked","查看记录 →","link")}</div>`:""}
  ${skippedList(skipped)}${changes?changeView():""}
  ${title("本机 Agent",btn("tab","导入到 Agent →","link","transfer"))}
  ${card(state.targets.map(a=>row(a.name,`~/${a.root}/${a.rules}`,v && a.state!=="blocked" ? btn("quick",a.detected?"导入预览":"未检测 · 预览","",a.id) : tag(a.detected?"已检测":a.state==="blocked"?"路径受保护":"未检测",!a.detected))).join(""))}
  ${title("备份设置")}${card(row("自动备份",state.auto.error||"仅插件运行期间每小时检查，有变化才保存。跨端导入需手动确认。",`<input type="checkbox" aria-label="自动备份" id="auto" ${state.auto.enabled?"checked":""}>`)+
  '<details><summary>数据范围与存放位置</summary><p>系统技能和缓存自动忽略。历史会话里的疑似凭据替换为【已脱敏】，可疑文件名使用别名。个人技能、偏好与记忆含疑似凭据时仍跳过。会话数包含索引。备份和还原点各保留最近 30 份。</p><p><code>'+esc(state.root)+'</code></p></details>')}
  <div class="actions">${btn("tab","备份版本与 ZIP 迁移","link","history")}</div>`;
}
function pagination(r,action){
  if(!r.total||(!r.offset&&!r.next_offset))return "";
  return `<div class="actions">${r.offset?btn(action,"上一页","",Math.max(0,r.offset-20)):""}<span class="sub">${r.offset+1}–${r.offset+r.items.length} / ${r.total}</span>${r.next_offset?btn(action,"下一页","",r.next_offset):""}</div>`;
}
function changeView(){
  const r=changes;
  return title(r.version?"与前一版比较":"待备份的变化",btn("closeDiff","收起","link"))+
  (r.total?card(r.items.map(x=>row(x.path,name(x.source)+" · "+types[x.kind],tag(actions[x.action],x.action==="removed"))+(x.sample?`<details><summary>查看修改片段</summary><pre>${esc(x.sample)}</pre></details>`:"")).join("")):empty("没有文件变化"))+
  skippedList(r)+pagination(r,"diff");
}
function transferView(){
  const opts=state.targets.map(a=>option(a.id,a.name+(a.detected?"":" · 未检测"),target)).join("");
  const src=option("auto","自动 · 优先目标自己的版本",source)+current().sources.map(id=>option(id,name(id),source)).join("");
  return title("导入到 Agent")+ `<div class="card pad stack">${versions()}<div class="pair">${select("target","目标 Agent",opts)}${select("source","技能与偏好来源",src)}</div>
  <p>选择具体来源时只导入该来源的技能与偏好。记忆与历史会话在资料库共用，通过查询指引访问。</p>${btn("preview","预览导入","primary")}</div>`+
  (plan?title("写入预览",tag(plan.writes+" 个文件"))+
  `<p>同名冲突和链接保留原状。导入前会创建还原点。</p>`+
  (plan.conflicts?`<div class="notice warn">${plan.conflicts} 项冲突已跳过。多版本冲突可选择具体来源后再预览。</div>`:"")+
  card(plan.items.map(x=>row(x.path,[x.source?name(x.source):"",x.reason].filter(Boolean).join(" · "),tag(actions[x.action],x.action==="conflict"))).join(""))+
  pagination(plan,"preview")+`<div class="actions">${btn("apply",plan.writes?"导入到 "+name(target):"没有可写入的变化","primary","",!plan.writes)}</div>`:"");
}
function searchView(){
  if(detail)return title("资料详情",btn("back","返回结果","link"))+`<div class="card pad"><h3>${esc(detail.path)}</h3><small>${esc(detail.notice)}</small><pre>${esc(detail.text)}</pre>
  <div class="actions">${detail.offset?btn("readPrev","上一段"):""}${detail.next_offset?btn("readNext","下一段"):""}</div></div>`;
  return title("查阅记忆与会话")+`<div class="card pad stack">${versions()}
  ${select("kind","资料类型",Object.entries({all:"全部资料",memory:"记忆",sessions:"历史会话"}).map(([k,t])=>option(k,t,kind)).join(""))}
  <div class="row" style="padding:0"><input id="q" maxlength="200" aria-label="关键词" placeholder="输入项目名或关键词" value="${esc(query)}">${btn("search","查询","primary")}</div></div>`+
  (hits?(hits.total?card(hits.items.map((x,i)=>`<button class="result" data-act="read" data-value="${i}"><small>${types[x.kind]} · ${esc(x.path)}</small><p>${esc(x.snippet)}</p></button>`).join(""))+pagination(hits,"search"):empty("没有匹配的资料，请换个关键词")):empty("留空查询可浏览全部记忆和会话。历史资料仅供参考。"));
}
function history(){
  return title("备份版本",tag(state.versions.length+" / 30"))+
  (current()?`<div class="card pad">${versions()}<small>${current().counts.files} 份源文件 · 去重后 ${current().counts.objects} 份</small><div class="actions">${btn("diff","比较前一版")}${btn("tab","导入此版","", "transfer")}</div></div>`:"")+
  (changes?changeView():"")+title("ZIP 迁移")+`<div class="card pad stack">
  ${current()?select("dest","导出选中版本",option("local","本机资料库 · exports",dest)+option("shared","共享下载目录",dest))+btn("export","导出 ZIP"):""}
  ${exported?`<code>${esc(exported)}</code>${btn("copy","复制导出路径")}`:""}
  <label>导入 ZIP 到资料库<input id="zip" value="${esc(zipPath)}" placeholder="输入 ZIP 完整路径"></label>
  <p>仅接受 <code>${esc(state.local)}/</code> 和 <code>${esc(state.shared)}/</code> 下的文件。仅导入可信备份，导入后成为最新版本，暂不写入 Agent。后续备份会保留迁入的记忆、会话与本机缺少的来源版本。</p>
  ${btn("import","导入 ZIP","primary")}</div>`+
  title("导入还原点")+(state.restores.length?card(state.restores.map(p=>row(name(p.target)+" · "+p.count+" 个文件",fmt(p.created)+(p.status==="pending"?" · 导入未完成":""),p.status==="rolled_back"?tag("已撤回"):btn("rollback","回滚","",p.id))).join("")):empty("首次导入 Agent 后，可在这里撤回修改。"));
}
function render(){
  document.querySelector("nav").innerHTML=Object.entries(tabs).map(([k,t])=>`<button data-act="tab" data-value="${k}" aria-current="${k===tab?"page":"false"}">${t}</button>`).join("");
  $("body").innerHTML=!current() && ["transfer","search"].includes(tab)?
    empty("请先创建备份，或在「版本」中导入 ZIP。")+btn("backup","立即备份","primary"):
    ({home,history,transfer:transferView,search:searchView})[tab]();
}
function note(message="",error=false){
  $("feedback").innerHTML=message?`<div class="notice ${error?'error':''}">${esc(message)}</div>`:"";
}
async function call(action,args={}){
  const r=await request("tools/call",{name:"vault_"+action,arguments:args});
  const data=JSON.parse(r.content[0].text);
  if(r.isError)throw new Error(data.error||"操作未完成");
  return data;
}
async function confirmAction(title,message,danger=false){
  return (await request("ui/confirm",{title,message,confirmLabel:"确认",danger}))?.confirmed===true;
}
function reset(){plan=changes=detail=hits=null}
async function refresh(latest=false){
  state=await call("status");
  if(latest||!current())version=state.versions[0]?.id||"";
  reset();
  if(!current()?.sources.includes(source))source="auto";
}
async function act(action,value=""){
  if(busy)return;
  busy=true;
  document.body.classList.add("busy");
  $("body").inert=true;
  note();
  const page={offset:Number(value)||0,limit:20};
  const args={version,target,source};
  try{
    switch(action){
      case "refresh":await refresh(true);break;
      case "tab":tab=value;changes=plan=null;break;
      case "version":version=value;source="auto";reset();break;
      case "target":target=value;plan=null;break;
      case "source":source=value;plan=null;break;
      case "kind":kind=value;hits=null;break;
      case "dest":dest=value;break;
      case "backup":{
        const r=await call("backup");skipped=r;
        await refresh(true);
        note(r.changed?"已保存新版本，原文件保持不变。":"内容没有变化，已复用现有版本。");break;
      }
      case "auto":await call("auto",{enabled:value});await refresh();note(value?"自动备份已开启":"自动备份已关闭");break;
      case "diff":changes=await call("diff",tab==="history"?{version,...page}:page);break;
      case "closeDiff":changes=null;break;
      case "quick":
        reset();tab="transfer";target=value;source="auto";version=state.versions[0].id;
        plan=await call("preview",{version,target,source,...page});break;
      case "preview":plan=await call("preview",{...args,...page});break;
      case "apply":{
        if(!plan?.writes)break;
        const missing=!state.targets.find(x=>x.id===target).detected;
        const msg=(missing?"此端尚未检测到，将创建配置目录。":"")+
          `将写入 ${plan.writes} 个文件，跳过 ${plan.conflicts} 项冲突，并创建还原点。技能可能包含脚本，偏好会影响后续会话。请确认来源可信。`;
        if(!await confirmAction("导入到 "+name(target),msg,true))break;
        const r=await call("apply",{...args,plan_id:plan.plan_id});
        await refresh();note(`已写入 ${r.writes} 个文件，跳过 ${r.conflicts} 项冲突。可在「版本」中回滚。`);break;
      }
      case "rollback":
        if(await confirmAction("撤回这次导入？","将恢复原文件并移除本次新增文件。发现后续编辑时会停止。",true)){
          const r=await call("rollback",{restore_id:value});await refresh();note("已还原 "+r.restored+" 个文件。");
        }break;
      case "export":
        if(await confirmAction("导出未加密 ZIP？","包含个人偏好、技能、记忆和历史记录。请妥善保管，确认保存到 "+(dest==="local"?state.local:state.shared))){
          exported=(await call("export_zip",{version,destination:dest})).path;note("导出成功，路径见 ZIP 迁移。");
        }break;
      case "copy":await request("ui/copy",{text:exported});note("路径已复制。");break;
      case "import":
        if(!zipPath.trim())throw new Error("请填写 ZIP 路径。");
        if(await confirmAction("将可信备份导入资料库？","会话与记忆将可供 Agent 只读查询。最多保留 30 份备份。")){
          const r=await call("import_zip",{path:zipPath.trim()});await refresh(true);
          note(r.changed?"已导入资料库。可切换到「导入」预览写入。":"此备份与最新版本一致。");
        }break;
      case "masked":
        reset();tab="search";version=state.versions[0].id;kind="sessions";query="【已脱敏】";
        hits=await call("search",{version,query,kind,...page});break;
      case "search":hits=await call("search",{version,query,kind,...page});break;
      case "read":case "readPrev":case "readNext":{
        const offset=action==="read"?0:action==="readPrev"?detail.offset-5000:detail.next_offset;
        const id=action==="read"?hits.items[Number(value)].id:detail.id;
        detail={...await call("read",{version,id,offset}),offset};break;
      }
      case "back":detail=null;break;
    }
  }catch(e){
    if(action==="apply")plan=null;
    note(e.message,true);
  }finally{
    busy=false;document.body.classList.remove("busy");$("body").inert=false;
    if(state)render();
    window.scrollTo(0,0);
  }
}
document.addEventListener("click",e=>{
  const b=e.target.closest("button[data-act]");
  if(b)act(b.dataset.act,b.dataset.value);
});
document.addEventListener("input",e=>{
  if(e.target.id==="q")query=e.target.value;
  if(e.target.id==="zip")zipPath=e.target.value;
});
document.addEventListener("change",e=>{
  if(e.target.tagName==="SELECT"||e.target.id==="auto")act(e.target.id,e.target.id==="auto"?e.target.checked:e.target.value);
});
document.addEventListener("keydown",e=>{
  if(e.target.id==="q"&&e.key==="Enter"&&!e.isComposing)act("search");
});
try{
  const init=await request("ui/initialize",{protocolVersion:1});
  applyTheme(init.theme);
  await act("refresh");
}catch(e){note(e.message,true)}

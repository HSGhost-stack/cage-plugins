// Interface strings. zh-CN first; other locales fall back to English.
const zh = {
  "nav.caps": "能力", "nav.creds": "厂商与凭据", "nav.routes": "路由组", "nav.spend": "花费", "nav.jobs": "任务", "nav.review": "待审核",
  "cap.chat": "对话与推理", "cap.code": "编程智能体", "cap.image.generate": "图像生成", "cap.image.edit": "图像编辑", "cap.vision": "看图理解",
  "cap.audio.speech": "语音合成", "cap.audio.transcribe": "语音转文字", "cap.audio.music": "音乐与音效", "cap.video.generate": "视频生成",
  "cap.3d.generate": "3D 模型", "cap.office": "办公文档",
  "common.save": "保存", "common.cancel": "取消", "common.delete": "删除", "common.edit": "编辑", "common.add": "添加", "common.close": "关闭",
  "common.refresh": "刷新", "common.none": "无", "common.default": "默认", "common.copyPath": "复制路径", "common.copied": "已复制",
  "common.loading": "加载中…", "common.saved": "已保存", "common.confirmDelete": "确定删除「{name}」吗？",
  "caps.comingSoon": "即将推出", "caps.noGroup": "还没有路由组。到「路由组」页为它分配一个。", "caps.today": "今日 {calls} 次 · ${usd}",
  "caps.unavailable": "不可用", "caps.transport": "运行方式", "caps.transport.platform": "密钥由宿主保管，按节点出网", "caps.transport.standalone": "独立模式，密钥存于本机",
  "creds.addVendor": "添加厂商", "creds.empty": "还没有凭据。点击「添加厂商」开始。", "creds.preset": "厂商预设", "creds.custom": "自定义兼容地址",
  "creds.id": "标识", "creds.label": "名称", "creds.kind": "凭据类型", "creds.baseUrl": "接口地址", "creds.adapter": "适配器",
  "kind.api_key": "API 密钥", "kind.api_key_base_url": "密钥 + 接口地址", "kind.subscription": "订阅登录", "kind.local": "本地模型",
  "creds.egress": "出口节点", "creds.egress.env": "跟随环境出口", "creds.proxy": "代理地址（留空则跟随环境）",
  "creds.secret": "密钥", "creds.secret.set": "已设置", "creds.secret.unset": "未设置", "creds.secret.platformBtn": "打开密钥窗口填写",
  "creds.secret.localHint": "仅保存在本机的系统钥匙串或加密文件中，不会显示也不会发给模型。", "creds.secret.localBtn": "保存密钥",
  "creds.secret.notNeeded": "无需密钥", "creds.caps": "花费上限（美元，可空）", "creds.daily": "每日", "creds.monthly": "每月",
  "creds.home": "账号配置目录（可空）", "creds.models": "可用模型", "creds.usage": "24 小时 {calls} 次 · ${usd}", "creds.enabled": "启用",
  "state.ok": "正常", "state.quota_exhausted": "额度用完", "state.egress_unavailable": "出口不可用", "state.node_pending": "待授权节点",
  "state.secret_missing": "缺少密钥", "state.disabled": "已停用",
  "routes.add": "新建路由组", "routes.empty": "还没有路由组。", "routes.id": "标识", "routes.title": "名称", "routes.capability": "能力",
  "routes.mode": "模式", "mode.order": "按顺序", "mode.rotate": "轮换", "mode.least_used": "最少使用", "mode.soonest_reset": "最快重置",
  "routes.tags": "适用偏好", "pref.quality": "质量优先", "pref.cost": "省钱优先", "pref.speed": "速度优先",
  "routes.failover": "遇到以下情况换下一个", "fo.quota": "额度用完", "fo.error": "出错", "fo.egress": "出口不可用",
  "routes.members": "成员（按顺序）", "routes.addMember": "添加成员", "routes.credential": "凭据", "routes.model": "模型",
  "routes.makeDefault": "设为该能力的默认组", "routes.isDefault": "默认", "routes.afterSubmit": "任务已提交后失败也切换",
  "spend.guard": "花费提醒", "spend.on": "提醒", "spend.off": "不提醒", "spend.perCall": "单次超过（美元）", "spend.perDay": "当日累计超过（美元）",
  "spend.guardHint": "开启后，预估花费超过阈值的任务会暂停，等你在「任务」页确认。关闭时不拦截，但仍记录花费。",
  "spend.today": "今日花费", "spend.byCap": "按能力（30 天）", "spend.byVendor": "按厂商（30 天）", "spend.calls": "次数", "spend.usd": "美元",
  "spend.unpriced": "{n} 次调用没有价格信息，未计入金额。",
  "jobs.empty": "还没有任务。", "jobs.all": "全部", "jobs.held": "待确认", "jobs.running": "进行中", "jobs.done": "已完成", "jobs.failed": "失败",
  "jobs.confirm": "确认执行", "jobs.cancel": "取消任务", "jobs.files": "输出文件", "jobs.route": "使用", "jobs.cost": "花费", "jobs.estimate": "预估",
  "jobs.notes": "说明", "jobs.error": "错误", "jobs.attempts": "切换记录", "jobs.pick": "选择左侧的任务查看详情。", "jobs.preview": "预览",
  "jobs.tooLarge": "文件太大，无法预览。", "jobs.noViewer": "此格式无法在页面中预览。", "jobs.viewerHint": "拖动旋转，滚轮缩放",
  "status.queued": "排队中", "status.submitted": "已提交", "status.running": "进行中", "status.succeeded": "已完成", "status.failed": "失败",
  "status.cancelled": "已取消", "status.needs_confirmation": "待确认",
  "review.drafts": "适配器草稿", "review.hosts": "新出现的主机", "review.empty": "没有待审核的内容。", "review.approve": "批准", "review.reject": "拒绝",
  "review.newHosts": "新主机", "review.replaces": "替换版本 {v}", "review.new": "新增适配器", "review.note": "模型说明", "review.diff": "变更",
  "review.problems": "目录问题",
};

const en = {
  "nav.caps": "Capabilities", "nav.creds": "Vendors & credentials", "nav.routes": "Routing groups", "nav.spend": "Spend", "nav.jobs": "Jobs", "nav.review": "Review",
  "cap.chat": "Chat & reasoning", "cap.code": "Code agent", "cap.image.generate": "Image generation", "cap.image.edit": "Image editing", "cap.vision": "Image understanding",
  "cap.audio.speech": "Text to speech", "cap.audio.transcribe": "Speech to text", "cap.audio.music": "Music & sound", "cap.video.generate": "Video",
  "cap.3d.generate": "3D models", "cap.office": "Office documents",
  "common.save": "Save", "common.cancel": "Cancel", "common.delete": "Delete", "common.edit": "Edit", "common.add": "Add", "common.close": "Close",
  "common.refresh": "Refresh", "common.none": "None", "common.default": "Default", "common.copyPath": "Copy path", "common.copied": "Copied",
  "common.loading": "Loading…", "common.saved": "Saved", "common.confirmDelete": "Delete “{name}”?",
  "caps.comingSoon": "Coming soon", "caps.noGroup": "No routing group yet. Assign one on the Routing groups page.", "caps.today": "Today {calls} calls · ${usd}",
  "caps.unavailable": "unavailable", "caps.transport": "Mode", "caps.transport.platform": "Keys held by the host, egress per node", "caps.transport.standalone": "Standalone, keys stored locally",
  "creds.addVendor": "Add vendor", "creds.empty": "No credentials yet. Click “Add vendor”.", "creds.preset": "Vendor preset", "creds.custom": "Custom compatible URL",
  "creds.id": "Id", "creds.label": "Name", "creds.kind": "Credential type", "creds.baseUrl": "Base URL", "creds.adapter": "Adapter",
  "kind.api_key": "API key", "kind.api_key_base_url": "Key + base URL", "kind.subscription": "Subscription login", "kind.local": "Local model",
  "creds.egress": "Egress node", "creds.egress.env": "Follow the environment", "creds.proxy": "Proxy URL (empty = environment)",
  "creds.secret": "Secret", "creds.secret.set": "set", "creds.secret.unset": "not set", "creds.secret.platformBtn": "Enter in the key window",
  "creds.secret.localHint": "Stored only in this machine's keyring or encrypted file; never shown, never sent to the model.", "creds.secret.localBtn": "Save secret",
  "creds.secret.notNeeded": "No secret needed", "creds.caps": "Spend caps (USD, optional)", "creds.daily": "Daily", "creds.monthly": "Monthly",
  "creds.home": "Account config folder (optional)", "creds.models": "Models", "creds.usage": "24 h {calls} calls · ${usd}", "creds.enabled": "Enabled",
  "state.ok": "OK", "state.quota_exhausted": "Quota used up", "state.egress_unavailable": "Egress unavailable", "state.node_pending": "Node needs approval",
  "state.secret_missing": "Secret missing", "state.disabled": "Disabled",
  "routes.add": "New routing group", "routes.empty": "No routing groups yet.", "routes.id": "Id", "routes.title": "Name", "routes.capability": "Capability",
  "routes.mode": "Mode", "mode.order": "In order", "mode.rotate": "Rotate", "mode.least_used": "Least used", "mode.soonest_reset": "Soonest reset",
  "routes.tags": "Answers to", "pref.quality": "Quality", "pref.cost": "Cost", "pref.speed": "Speed",
  "routes.failover": "Move to the next member on", "fo.quota": "Quota", "fo.error": "Errors", "fo.egress": "Egress down",
  "routes.members": "Members (in order)", "routes.addMember": "Add member", "routes.credential": "Credential", "routes.model": "Model",
  "routes.makeDefault": "Default group for this capability", "routes.isDefault": "default", "routes.afterSubmit": "Also switch after a job was accepted",
  "spend.guard": "Spend reminder", "spend.on": "Remind", "spend.off": "Don't remind", "spend.perCall": "Per call above (USD)", "spend.perDay": "Daily total above (USD)",
  "spend.guardHint": "When on, jobs estimated above a limit wait for your confirmation on the Jobs page. When off nothing is held, but spend is still recorded.",
  "spend.today": "Today", "spend.byCap": "By capability (30 days)", "spend.byVendor": "By vendor (30 days)", "spend.calls": "Calls", "spend.usd": "USD",
  "spend.unpriced": "{n} calls had no price and are not counted.",
  "jobs.empty": "No jobs yet.", "jobs.all": "All", "jobs.held": "To confirm", "jobs.running": "Running", "jobs.done": "Done", "jobs.failed": "Failed",
  "jobs.confirm": "Confirm", "jobs.cancel": "Cancel job", "jobs.files": "Output files", "jobs.route": "Used", "jobs.cost": "Cost", "jobs.estimate": "Estimate",
  "jobs.notes": "Notes", "jobs.error": "Error", "jobs.attempts": "Failovers", "jobs.pick": "Pick a job on the left.", "jobs.preview": "Preview",
  "jobs.tooLarge": "Too large to preview.", "jobs.noViewer": "This format cannot be previewed here.", "jobs.viewerHint": "Drag to orbit, wheel to zoom",
  "status.queued": "Queued", "status.submitted": "Submitted", "status.running": "Running", "status.succeeded": "Done", "status.failed": "Failed",
  "status.cancelled": "Cancelled", "status.needs_confirmation": "To confirm",
  "review.drafts": "Adapter drafts", "review.hosts": "New hosts", "review.empty": "Nothing to review.", "review.approve": "Approve", "review.reject": "Reject",
  "review.newHosts": "New hosts", "review.replaces": "Replaces version {v}", "review.new": "New adapter", "review.note": "Model's note", "review.diff": "Changes",
  "review.problems": "Catalog problems",
};

let table = zh;

export function setLocale(locale) {
  const l = String(locale || "zh-CN");
  table = l.startsWith("zh") ? zh : en;
  document.documentElement.lang = l;
}

export function t(key, vars) {
  let s = table[key] ?? en[key] ?? key;
  for (const [k, v] of Object.entries(vars || {})) s = s.replaceAll(`{${k}}`, String(v));
  return s;
}

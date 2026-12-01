// Dev/test helper: every t("…") key used by the panel scripts (and the dynamic key families) exists in both locales.
import fs from "node:fs";
const dir = process.argv[2];
globalThis.document = { documentElement: {} };
const { _tables } = await import(dir + "/i18n.js");
const src = ["app.js", "wizard.js", "order.js", "ui.js"].map((f) => fs.readFileSync(dir + "/" + f, "utf8")).join("\n");
const lit = new Set([...src.matchAll(/\bt\("([^"]+)"/g)].map((m) => m[1]));
const caps = ["chat","code","image.generate","image.edit","vision","audio.speech","audio.transcribe","audio.music","video.generate","3d.generate"];
const dyn = [];
for (const c of caps) dyn.push("cap." + c, "capd." + c);
for (const p of ["models","accounts","spend","jobs","review"]) dyn.push("nav." + p);
for (const m of ["order","rotate","least_used","soonest_reset"]) dyn.push("mode." + m, "moded." + m);
for (const k of ["quota","error","egress"]) dyn.push("fo." + k);
for (const k of ["quality","cost","speed"]) dyn.push("pref." + k);
for (const k of ["ok","disabled","quota_exhausted","egress_unavailable","node_pending","secret_missing","key_invalid","login_expired","hosts_not_supported","host_not_allowed","network","error","untested","unknown","cli_missing","cooling","unchecked"]) dyn.push("state." + k);
for (const k of ["queued","submitted","running","succeeded","failed","cancelled","needs_confirmation"]) dyn.push("status." + k);
for (const g of ["subscription","api_key","local","other"]) dyn.push("vgroup." + g, "vgroupd." + g);
for (const f of ["all","held","running","done","failed"]) dyn.push("jobs." + f);
for (const w of ["key","sub","cli"]) dyn.push(`way.${w}.t`, `way.${w}.d`);
for (const u of ["call","image","second"]) dyn.push("unit." + u);
const presets = JSON.parse(fs.readFileSync(dir + "/../../catalog/presets.json", "utf8")).presets;
for (const p of presets) dyn.push("vdesc." + p.id);
const all = [...lit, ...dyn].filter((k) => !k.endsWith("."));
let bad = 0;
for (const [name, tab] of Object.entries(_tables)) for (const k of all) if (!(k in tab)) { console.log("missing", name, k); bad++; }
const zk = Object.keys(_tables.zh), ek = Object.keys(_tables.en);
for (const k of zk) if (!ek.includes(k)) { console.log("zh only", k); bad++; }
for (const k of ek) if (!zk.includes(k)) { console.log("en only", k); bad++; }
console.log(bad ? `${bad} problems` : `ok: ${all.length} keys used, ${zk.length} defined`);

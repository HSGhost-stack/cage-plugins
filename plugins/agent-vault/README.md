# Agent 资料库

Cage 工作区插件，使用 Python 3 标准库和离线侧栏。入口为 `server.py`。插件文件夹只含程序、适配器与界面。备份位于 `~/.local/share/agent-vault/`，更新插件时可沿用。

## 从备份到导入

1. 在「概览」检查已检测的配置目录。「查看差异」列出待备份变化。「立即备份」按内容哈希去重，无变化时复用最新版本。完成后展开跳过清单，检查被排除的文件。
2. 点击对应 Agent 旁的「导入预览」使用最新备份，也可以在「导入」选择版本和目标。自动模式优先目标自己的变体，其次考虑 Antigravity 迁移版。若同名技能有多个不同版本且无法判断，选择具体来源再预览。指定来源只导入该来源的技能与偏好。
3. 检查写入预览，再确认导入。已有同名技能如有内容差异或缺失文件，保留原组并标记冲突。链接不写入。规则文件保留用户原文和 project-search 段，只在受管区内添加查询指引及缺少的偏好。受管区被修改会停止合并。冲突项跳过，其他项可独立写入。
4. 「查阅」可按项目名、关键词或类型搜索，也可留空浏览。记忆和历史会话保存在共用资料库，各端通过只读工具查询。历史记录不作为当前指令。不会恢复或改写客户端的原生会话。
5. 「版本」中可查看相邻版本差异，对小型文本显示节选。还原点记录本次写入前的内容和权限。回滚前逐个核对文件，发现后续编辑则停止。若进程意外退出，可从标记为未完成的还原点重试。备份与还原点各保留最近 30 份。自动备份默认关闭，开启后仅在服务运行期间每小时检查一次，不自动导入。

## 采集范围

| 来源 | 个人技能与偏好 | 只读资料 |
|---|---|---|
| Codex | `~/.codex/skills/`、`~/.codex/AGENTS.md` | `~/.codex/claude-import/{memory,sessions}/` |
| Claude Code | `~/.claude/skills/`、`~/.claude/CLAUDE.md` | `~/.claude/projects/*/memory/` |
| Antigravity | `~/.gemini/config/skills/`、`~/.gemini/GEMINI.md` | 另读 `~/.gemini/config/plugins/migrated-settings/` 下的 `skills/` 与 `rules/claude-habits.md` |

技能须含 `SKILL.md`，按扩展名白名单收集脚本、参考资料、快照等。只有 Claude 顶层技能目录链接允许指向 `/d/SvnIso/store/` 内的普通目录，并且只读。系统技能和缓存静默忽略。其他链接、硬链接及非白名单文件仍会提示。记忆按 Markdown 收集，会话支持 Markdown 与 TXT，数量含索引。相同内容保留来源别名。

从 0.1.1 开始，备份历史会话时先在内存中将疑似凭据替换为「【已脱敏】」，再计算哈希并写入资料库。可疑会话文件名改用稳定别名。概览中的「查看记录」可直接查阅带有该标记的资料。升级后点一次「立即备份」即可补收原来跳过的会话。原件和已有备份不改写，导出旧版备份时也会对会话应用新规则。技能、偏好和记忆中出现疑似凭据仍跳过。识别依赖路径与常见文本格式，可能误报或漏报，导出前请复查。

新增适配器时，在插件内 `adapters.json` 添加一项，如 `{"id":"example","name":"Example","root":".example","skills":"config/skills","rules":"EXAMPLE.md"}`。配置根为 HOME 下独立的点目录，技能目录以 skills 结尾，规则限根下单个 Markdown。通用适配器共用记忆与会话查询。ZIP 不能配置适配器。

## ZIP 迁移

选中一个版本，导出到 `~/.local/share/agent-vault/exports/` 或已存在的 `/e/CageProfile-downloads/`。导入仅接受这两个目录中的普通 ZIP。包内只有版本清单与按 SHA-256 命名的对象。不会导出还原点、自动备份配置或整个 HOME。导入完成后形成可选备份，跨端写入仍需手动预览确认。后续备份沿用迁入来源中本机缺少的资料，已有同源技能整组采用本机版本。

ZIP 和本机资料库未加密。校验值用于检查内容完整性，无法证明来源可信。只导入自己信任的包，尤其要留意脚本和偏好对后续 Agent 行为的影响。插件不执行备份中的脚本或命令。单个文件上限 12 MiB，每版最多 12,000 条、去重后 192 MiB。ZIP 不直接解压到文件系统。

## MCP 接口

使用逐行 JSON-RPC。对 `tools/call` 的返回读取 `result.content[0].text` 中的 JSON，失败时 `isError=true`。权限由 Cage 的工具可见性实施。直接执行本地脚本的同一系统用户不受该界面权限约束。

| 工具 | 参数与返回 |
|---|---|
| `vault_status` | 无参数。返回 targets、versions、restores、auto 和存放目录 |
| `vault_backup` | 无参数。返回 version、changed、counts、skipped_count 与跳过节选 |
| `vault_diff` | 可选 version、base。省略 version 比较本机与最近版本，指定 version 默认对比前一版 |
| `vault_preview` | target 必填，可选 version、source。返回 plan_id、writes、conflicts、items |
| `vault_apply` | 沿用预览的 target、version、source，加 plan_id。写入时重新计算计划，变动则拒绝。成功写入返回 restore_id |
| `vault_rollback` | restore_id 必填 |
| `vault_export_zip` | 可选 version，destination 取 local 或 shared。返回 path |
| `vault_import_zip` | path 必填，支持完整路径或本机导出目录下的文件名 |
| `vault_auto` | enabled 为布尔值 |
| `vault_search` | 模型可读。query 必填，kind 可选 all、memory、sessions，可选 version。结果包含 id、path、snippet |
| `vault_read` | 模型可读。id 必填，可选 version、offset，每次最多 5,000 字符 |

前九个工具只供侧栏调用。目标标识为 `codex`、`claude`、`antigravity`。来源另支持 `auto` 与 `antigravity-migrated`。预览、差异和查询可用 offset 与 limit 分页，返回 next_offset。省略版本时默认最新。

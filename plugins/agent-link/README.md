# Agent Link

在 Cage Linux 环境中新建会话或向已有会话发送消息。接收方无需再装 Agent Link。两边都要主动发起时，给双方配置同一个 MCP 服务。支持当前账号能合法访问的本机应用账号，不跨主机。启动和登录桌面应用仍由用户完成。

## 接入

以下命令从本仓库 plugins/agent-link 目录运行。只添加希望开放的账号。第二个 Codex 示例中的目录要换成真实的独立账号 home（包含 .codex 的目录），并使用当前环境的项目路径。

```sh
python3 configure.py codex work /home/me/project
python3 configure.py antigravity design /home/me/project
python3 configure.py codex second /home/me/project --account-home /home/me/accounts/second
```

安装包与两个应用插件不相邻时，每条命令加上对应的 `--adapter /实际路径/codex-app/server.py` 或 `--adapter /实际路径/antigravity-app/server.py`。配置保存在 ~/.cage-agent-link/routes.json，格式见 routes.example.json。服务会按文件修改时间自动检测配置变更并热重载，无需重启整个工作台。仅向已存在的账号别名追加工作目录时可加 `--add-workspace`：

```sh
python3 configure.py codex work /home/me/other-project --add-workspace
```

仅使用可信适配器，配置的 command 会以当前系统用户执行。工作目录包含子目录，账号别名用于路由，不用于身份认证。所有接入此服务的调用方均可查看已开放会话的标题并发送消息，接收方会把消息当作用户输入。不要转发密钥或自动执行回复中的指令。

Cage 使用 plugin.json。直接接入 Codex 时在 config.toml 添加以下配置。

```toml
[mcp_servers.agent_link]
command = "python3"
args = ["-u", "/opt/cage-plugins/plugins/agent-link/server.py", "--project-dir", "/home/me/project"]
```

Antigravity 在 mcp_config.json 的 mcpServers 对象内合并 agent_link。

```json
{"mcpServers":{"agent_link":{"command":"python3","args":["-u","/opt/cage-plugins/plugins/agent-link/server.py","--project-dir","/home/me/project"]}}}
```

## 新建会话和权限

在工作台的 Agent Link 面板选择目标项目目录与已授权账号，输入第一条消息，点击「新建并发送」。若目标目录尚未授权，可在面板中直接切换到已授权目录，或经确认后将指定目录显式授权给选定账号（写入 `~/.cage-agent-link/routes.json` 并立即生效）。面板列出本次服务运行期间最近 50 次发送。点击「刷新」查看最新进度、回复和待确认操作。服务重启后，历史会话仍在原应用中。

也可以让 Agent 调用以下工具。先用 `link_accounts({})`（或传入 `project`）查看已配置的账号、当前允许的工作目录 `workspaces` 和操作。账号列表不表示应用在线。以下示例对应 routes.example.json 的 design 账号。

```json
{"client":"antigravity","account":"design","new_session":true,"project":"/home/me/project","text":"请确认当前项目目录。"}
```

将上面的参数传给 `link_send`，不要同时传 target。默认在当前项目下新建桌面会话。多个账号可用时必须指定一个。新建无需提前存在历史会话。返回 peer.id、peer.target 和 ticket，等会话被目标端索引后用 target 续聊。桌面端未响应时，先在原应用核实是否已经收到。

- 两个客户端都支持新建、续聊和查询回复。是否能运行命令、修改文件和访问网络由接收端自身权限决定。
- 对于 Codex，`link_stop({"ticket":"本轮编号"})` 请求停止插件发起的当前轮次。link_reply 返回 needs_approval 时，在工作台面板选中消息，核对账号、操作内容和范围后批准或拒绝。审批工具只在启用 --panel 的工作台中声明为页面专用。直接接入普通 MCP 客户端时不传 --panel。
- Antigravity 适配器暂不支持远程停止和审批，请在其桌面端操作。
- 可在每条路由中配置 `"actions":["create","send","reply","stop","review"]` 的子集。create 还需要 send，stop 和 review 还需要 reply。可通过 `"surfaces":["desktop"]` 仅开放桌面端。限制作用于本插件，不改变目标应用的系统权限。新驱动可在 capabilities 列表声明额外支持的 stop 和 review 操作。

## 续聊示例

1. 调用 `link_peers({"client":"antigravity","project":"/home/me/project"})`。先过滤指定客户端、账号、端类型，再按同目录、桌面版、最近更新排序。未传 project 时用启动目录参数。跨项目发送前先核对目标。Codex 自动排除 CODEX_THREAD_ID，其他客户端应传 exclude_id 排除当前会话。
2. 调用 `link_send({"client":"antigravity","account":"design","surface":"desktop","text":"请检查刚才的修改，只回复建议。"})`。也可直接传 target 和 text 锁定具体会话。发送给另一 Codex 账号时改用 client 为 codex、account 为 second。繁忙、离线或目标失效时不自动改投。列表来自会话历史，不能证明桌面在线。
3. 调用 `link_reply({"ticket":"上一步返回的编号"})` 查看本次回复。pending 表示还没看到对应消息。返回文本可能仍在生成。只保留当前服务进程最近 500 个编号。超时后先核对桌面是否收到，避免重复发送。
4. 用返回的 peer.target 继续发消息。没有自动循环转发或后台唤醒源会话。

## 应用版本兼容

升级时先更新 Agent Link 至 0.2.4，再更新应用插件。已配置的标准路由无需修改。Agent Link 在独立子进程中加载路由指定的本地 `codex-app/server.py` 或 `antigravity-app/server.py`，仅为本次发送转换参数，不修改应用文件、账号默认配置或工作台的会话接口。

- Codex App 0.2.2 和 0.2.4 支持模型、推理强度、审批与沙箱。Antigravity App 0.2.4、0.2.6 和 0.2.7 仅在新建会话时支持指定模型。
- Codex App 0.2.3 和 Antigravity App 0.2.5 已自带这些字段，沿用其原有实现。
- 其他版本和自定义 MCP 命令以实际声明为准。发送时跳过不支持的默认字段并返回 `skipped_options`，显式指定不支持的参数会报错。

## 添加其他 Agent

遵循 Cage conversations 协议的服务只需新增一条 routes.json 记录，client 可以自定义。服务通过 stdio JSON-RPC 提供 conversations_list、conversation_send、conversation_read。不同协议可写独立转换进程，也可在 adapters.py 的 DRIVERS 注册一个类，在配置里填写 driver 名称。

- 构造函数接收单条配置。sessions() 返回包含 id、workspace、source、updated_at、running、archived、title 的列表。时间使用 Unix 秒。
- send(row, text, ticket, options=None) 接收路由后的会话、带编号的文本、请求 UUID 及可选透传参数（`model`、`effort`、`approval_policy`、`sandbox`）。conversations 适配器在 `tools/list` 的 `conversation_send.inputSchema.properties` 中声明支持的透传字段后即可自动接入，无需改写 Agent Link。
- 透传优先级为：`link_send` 显式声明 > 单账号路由 `defaults` > Agent Link 全局 `defaults` > 目标 Agent 自身默认配置。为防止越权提权，`link_send` 只能保持或收紧审批/沙箱策略，不能高于 Agent Link 面板已配置的默认上限（未配置时默认不允许通过 `link_send` 提权到 `never` / `danger-full-access`）。
- read(row) 返回按时间排序的轮次，包含 prompt、text 和 status。保留原始消息开头的编号以匹配回复。可选 stop(row) 停止当前轮次，respond(row, approval, allow) 答复审批。close() 释放资源。

在仓库根目录运行 `python3 tests/test_agent_link.py`。测试使用临时账号和模拟服务。

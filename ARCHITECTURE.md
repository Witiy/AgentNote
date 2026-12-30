# AgentNote 架构与数据流

本文覆盖 [v0.9.0 及其对旧版本的兼容处理](CHANGELOG.md)。第一次接手可先读[开发指南](AGENTS.md)。字段、错误码和版本差异以 [API 文档](docs/api.md) 及对应版本的实现为准。

## 1. 系统边界

电脑保有原始 Codex 会话、项目授权和回合绑定。云端负责消息、偏好、任务队列与有限期历史。手机通过同源 HTTPS 查看消息、提交操作，电脑主动连接云端领取任务。云端无需连接电脑端口。

```mermaid
flowchart TD
    subgraph Computer["电脑"]
        C["Codex"] -->|"stdio"| M["MCP"]
        C -->|"事件"| H["Hook"]
        B["Bridge"] <-->|"本机 Unix 套接字"| D["Codex daemon"]
    end
    M -->|"发送与查询"| G["Caddy"]
    H -->|"事件上报"| G
    B -->|"领取与回执"| G
    P["手机 PWA"] -->|"HTTPS"| G
    G -->|"API 与健康检查"| A["FastAPI"]
    A <--> S[("SQLite")]
    A -->|"可选通知"| W["Web Push 服务"]
    W -->|"通知"| P
```

- **电脑**　[MCP](client/agentnote_mcp.py) 由 Codex 通过标准输入输出调用。[Hook](client/agentnote_hook.py) 接收事件。[manage.py](client/manage.py) 管理授权、启动和 Bridge。Bridge 通过同一节点上的 Unix 套接字与 Codex app-server 做 WebSocket JSON-RPC 通信。检查有效路径、归属和权限，兼容受控的套接字符号链接。
- **云端**　[Caddy](deploy/Caddyfile.in) 提供 `web/` 静态资源，将 `/api/*` 和 `/healthz` 转发给[服务进程](deploy/agentnote.service)。生产默认监听 `127.0.0.1:8765`。速率限制和过滤请求的短期回执使用进程内状态，部署保持单个 Uvicorn 进程。
- **手机**　[app.js](web/app.js) 管理目录、聊天、草稿和同步。[sw.js](web/sw.js) 展示推送、处理点击。正文从鉴权 API 读取。`markdown` 使用本地 KaTeX 输出 MathML，保留代码原文和长公式横向滚动。
- **通知**　[偏好](server/prefs.py) 决定关闭、静默入箱或推送。[推送模块](server/push.py) 负责投递。默认通知文案不含正文。排查“消息已入箱但没有提醒”时单独检查通知策略、订阅与设备权限。

## 2. 身份、数据和权限

[访问控制](server/access.py) 按 Bearer 凭据区分发送端和手机，发送端还受来源网络限制。Caddy 覆盖 `X-AgentNote-Peer`。代理和应用都限制 JSON 请求体，单次最多 32,768 字节。长文本须按协议分片，字符数和 UTF-8 字节数要分别检查。输入模型见 [models.py](server/models.py)。

| 范围 | 关键标识或存储 | 使用约束 |
| --- | --- | --- |
| 电脑配置 | [agentnote_common.py](client/agentnote_common.py) 中的 `profile_id`、项目授权与 `mobile.sqlite3` | 连接配置和规范化工作目录共同限定授权。子目录单独授权，项目简称仅用于展示和项目范围匹配 |
| 对话 | 项目作用域、原始 Codex thread、`session_key` | 电脑生成不透明会话代号。云端按账号、设备、项目、会话查询，旧 `owner` 设备还需匹配 `source`。不能凭标题匹配 |
| 回合与消息 | 本机 turn、`bindings`、云端 `messages` 与 `an_notes` | 现代 Stop 和历史导入使用稳定的回合消息编号去重。可回复卡片的 `mid` 指向父消息 |
| 手机任务 | 云端 `an_jobs.id`、电脑 `runs`、`tracking`、`recovery_receipts` | 追问编号、父消息编号、回答编号和原始 turn 各有用途。用持久记录核对提交和回执，避免重复执行 |
| 目录与状态 | `an_topics`、`an_activity`、`desktop_runs`（电脑） | 手机改名和置顶按对话保存。电脑任务的输入预览有独立时限 |
| 按需读取 | `an_history_jobs`、`an_history_turns`、`an_history_erased` | 历史任务有独立编号。清理与同一对话的活跃历史任务互斥。删除指纹拦截迟到的 Stop、活动和分片重试，仍可主动导入只读历史 |

[database.py](server/database.py) 管理 SQLite 连接、迁移和清理。访客的部分查询通过连接级临时视图映射到 `guest_*` 表，共用的 `an_*` 表仍须显式限定账号。涉及设备的写操作在事务内复核身份，保留 `BEGIN IMMEDIATE` 与并发冲突检查。变更查询时同时测试主账号、访客、同名项目和已撤销设备。

`anc` 是 `agentnote-client start` 的快捷入口。新目录经用户确认后可开启原有项目授权，文件、过程与新建对话授权须单独开启，已有目录保留原权限和验证码。手动开启手机追问默认要求只读沙箱、关闭网络、人工审批。继承模式由手机对具体请求签名，Bridge 在提交前核验项目密钥、请求内容和最新策略，执行仍受原会话约束。历史读取与电脑输入各有授权。手机可以暂停相应能力。具体操作见[电脑端指南](docs/mobile-client.md)。

同步上云的文本对有权访问收件箱的设备及服务器管理员可见。排查问题只记录脱敏状态、版本和错误码，安全边界见 [SECURITY.md](SECURITY.md)。

## 3. 一条消息经过哪些环节

### MCP 提问与电脑事件

1. `notify` 或 `ask` 向 `POST /api/messages` 发送消息。手机通过 `POST /api/questions/{mid}/reply` 回答问题，`wait_for_reply` 通过 `GET /api/questions/{mid}` 轮询结果。此操作返回原 MCP 调用方，无需 Bridge 启动新回合。
2. `Stop` 在未授权目录只发送固定提醒。授权目录可上传最终回答，最多 120,000 字符。`PermissionRequest` 只提供提醒，审批仍在电脑完成。
3. 安装并信任附加 Hook 后，`UserPromptSubmit` 和 `Interrupt` 可上报开始与中断。已允许同步输入时，最多上传 4,000 字符。手机临时预览最多 10 分钟，电脑暂存输入与最终回答的配对窗口为一小时。`Stop` 到达后按同轮编号合并。预览消失不代表执行结束。

### 手机新建对话

1. 本机 `create_grants` 单独记录项目授权代次与新建范围。`mobile manage` 编辑内存副本，保存前在事务内复核账户、目录、项目和授权快照。单独改变新建权限保留已有会话绑定，关闭追问或切换继承模式会更新作用域。
2. 有授权时，Bridge 约每 6 至 8 秒经 `create_claim` 报告项目与模型选项。模型目录缓存 5 分钟，显式选择时在执行前重新核对。云端 `an_create_sources` 按电脑合并目录，内容不变时最短每 15 秒刷新一次时间，超过 45 秒的目录不可发起新请求。
3. 手机 `create` 的首条消息暂存在 `an_creates`。服务端在写事务里核对权限、模型和请求指纹，最多交给指定电脑一次。电脑检查项目签名与权限并在 `runs` 占用请求编号，调用 `thread/start` 创建独立的持久会话。原始会话号和工作目录留在电脑。
4. `create_bind` 将不透明会话代号、静默父记录、首轮追问在同一事务中写入。父记录携带 `mobile_start` 标记，不推送、不作为回答计数、不单独进通知中心。首条输入转到 `an_jobs`，不再在新建队列保留副本。电脑保存本机绑定，在 `turn/start` 前复核权限。后续复用追加、心跳、找回及清理通路。
5. 手机用 `create_status` 核对未知结果，禁止自动重发。领取或绑定失败时首条输入和签名清空。删除对应首轮回答时一并清理父记录，保留请求编号的摘要以挡住旧请求。未绑定的任务不能被旧版 `claim` 领取。

首页复用目录刷新，将运行中、置顶和最近对话分组。推送仍只凭消息号定位，登录后按消息类型打开会话或通知中心，不把会话内容写进 URL。推送目标不在最近 200 条消息时，登录后按原消息编号单独查询一次。

### 手机追问与追加

1. `chatComposer` 对可续聊的最新消息提交 `continue`，向运行中允许追加的任务提交 `steer`。两者复用回复路径，由 [server/app.py](server/app.py) 区分普通问答和手机任务。相同请求重试沿用请求编号。
2. 电脑通过 `POST /api/messages` 的 `claim` 领取任务。Bridge 一次提供最多 100 个会话代号。`BridgeWorkers` 可并行处理最多 6 个不同会话，同一会话串行。
3. `validate_job`、`LocalCodex.attach` 等检查项目授权、原始会话、工作目录和最近回合。续聊要求原会话已加载且空闲。提交前持久化防重与跟踪记录。`turn/start` 携带 `clientUserMessageId`，明确追加走 `turn/steer`。
4. `receipt` 报告执行状态。结果由 `publish` 入箱并关联原任务。运行期间 Bridge 核对实际任务后约每分钟发一次心跳。心跳只带必要的代号和状态，省去正文、路径及原始 Codex 标识。

### 长任务与中断

区分数据库中的任务生命周期和手机展示的连接状态。`run_status` 负责后者。手机通过 `server_now` 校准，`tickTasks` 在本地逐秒刷新用时，无需每秒请求服务器。

| 观察到的情况 | 处理方式 |
| --- | --- |
| 等待领取或已领取尚未开始 | 排队、已领取分别有 15 分钟、5 分钟的过期窗口。检查 Bridge 与绑定 |
| 仍在运行或等待审批 | 显示工作时长或审批等待时长。超过 10 分钟仍可正常运行 |
| 曾收到心跳，最新联系已过去约 3 分钟 | 可显示连接中断。已有运行记录继续保留 |
| 从未收到心跳且约 10 分钟无更新 | 显示状态未知。运行中追问连续 24 小时无更新会过期，原消息的保留期仍然适用 |
| Bridge 重启或提交确认丢失 | `recover_job` 用 `heartbeat(probe=true)` 查询云端而不续期。按原 turn 或 `userMessage.clientId` 核对记录，只恢复跟踪或补回结果，不重发输入 |

## 4. 刷新、查找、同步与找回

| 手机操作 | 数据来源与结果 |
| --- | --- |
| 刷新页面 | `sync()` 从云端重新读取目录和消息，不向电脑请求历史 |
| 查找电脑端对话 | `discover` 请求已授权项目的目录，可带 Codex 标题。查看首条提问开头还需输入授权和本次明确选择 |
| 同步历史记录 | `sync` 读取已完成回合，默认只取回答。可选轮数或日期范围。只读历史不扩大权限 |
| 找回最新失败追问的回答 | `recover` 仅读取匹配的原回合，成功后关联原任务并保留原有续聊能力 |
| 新追问 | `continue` 经 Bridge 校验后启动一轮新的 Codex 工作 |

手机通过 `POST /api/preferences` 提交 `history_request`，用 `history_status` 查进度。Bridge 通过 `/api/messages` 的 `history_claim` 领取任务，按需发送 `history_part`、`history_batch` 和 `history_finish`。单次找回成功时在提交批次内完成。请求、领取和写入均需复核作用域与授权。

- **最新追问失败**　`followup.recoverable` 表示可以请求核对。`recovery_target`、`recovery_run` 和 `HistoryUpload.recover` 验证追问及历史权限、本地绑定和原回合。仅当结果匹配时，`recover_answer` 通过 `publish(recovered=True)` 补回一条回答。`resolve_receipt` 处理本地回执。缺少证据时不猜测、不重跑。
- **已产生更新的回合**　普通历史同步可用 `past_reply_id` 将旧回答放回原问题下。`history_result_id` 随缓存清理。最新续聊位置保持不变。遇到授权前旧通知占用编号时，`history_alias` 为对应范围的只读历史生成独立编号。
- **清理和恢复**　普通消息默认保存 7 天，可选 1、7、30 天。导入的只读历史独立保留 24 小时。手机删除只清理云端对应记录。原会话仍在、权限有效时可再次主动读取。详细操作见 [iPhone 指南](docs/iphone.md)。

### v0.8 运行过程

- 本地 `progress_grants` 和 `progress_runs` 记录项目授权及本轮资格。桌面端用 UserPromptSubmit 绑定的原会话与回合，每隔约 15 秒只读查询最近的 `thread/items/list` 项。接口不可用时尝试 `thread/turns/list` 的单轮摘要，严格核对正在运行的同一轮。手机追问复用原连接的事件。观察本身不会恢复会话、发起新回合或提交审批。
- Bridge 只提取公开 `commentary` 和预设工具类别。去重、限制条数与长度，随心跳或单独上报有变化的进展。单独上报不续期，观察失败不影响正式回答。手机复用对话刷新，不新增逐秒请求或推送。
- `an_activity.progress` 与 `an_jobs.progress` 分别暂存桌面和手机回合的进展，完成时按回合移到 `an_notes.progress`。空字符串表示本轮已禁止再同步，防止暂停后迟到的包恢复内容。旧服务回退后仍会写这张库，SQLite 触发器在换轮或结束时清除旧进度。历史导入不补进展。

### v0.8 图表和文件阅读

- Mermaid 代码在手机端按受限流程图语法解析，使用 SVG 图元和文本节点绘制。单条回答最多 8 张，每图最多 12,000 字符、48 个节点、72 条边。不能安全解析时保留源码。图表无需 Bridge 或文件授权。
- v0.8.1 按声明顺序检查连线，将闭合已有路径的边单独绘制，其他边参与拓扑分层。`style` 只解析节点的 `fill`、`stroke`、`color`（三位或六位十六进制）和 `stroke-width`（0.5–4，允许 px）。绘制时写入独立的 SVG 属性，不插入 CSS、链接或脚本。
- 全文同步时，Hook 和手机追问结果投递路径识别 Markdown 文件引用。仅有 `media_grants` 时才把链接摘要绑定到本次授权、消息和会话，保存在本地 `media_refs`。一次回答最多登记 64 个引用。文件内容留在电脑。
- 手机点击后由服务端核对原文和授权并建立一次性请求。只有本机启用了文件预览的项目存在时，Bridge 才每约 6 秒领取请求。核对绑定、目录、文件属性及格式后分片回传。云端使用单进程内存，最多同时中转 4 份，每账号最多 2 份，单文件上限 8 MiB。消费、撤销、超时或服务重启后丢弃中转内容。详见[接口](docs/api.md)和[安全边界](SECURITY.md)。
- 手机仅保留当前预览。PDF 在浏览器按页绘制，画布有像素上限。PDF.js 和 worker 从同源按需加载，随 [服务端](server/app.py) 内嵌发布，避免改变格式 1 的文件集合。保存使用原文件，流程图另导出 PNG。界面不向外部渲染网站发送内容。
- v0.8.2 兼容只放行既有路径的网关。手机通过收件箱、Bridge 通过版本接口发现 `media_actions`。启用后手机走偏好接口，电脑走消息接口，公开阅读器走版本接口。旧接口继续可用。两套入口复用同一组处理函数和单进程队列，先取得中转锁，再核对数据库权限。上传分片共用独立的限流计数。

## 5. 部署、升级和定位问题

[管理器](deploy/manager.py) 协调[客户端](deploy/client_update.py)和[服务端](deploy/server_update.py)的检查、更新与回退。[release.py](deploy/release.py) 先解析 `stable` 的提交，再按该提交读取 `RELEASE.json` 和归档。格式 1 使用固定文件清单。增加静态资源时还要核对安装器、Caddy 白名单和旧更新器。生产操作按[部署](docs/deploy.md)与[升级](docs/upgrade.md)指南执行。

| 现象 | 先区分哪些环节 |
| --- | --- |
| 电脑端有回答，手机没有 | 检查 Stop、项目授权、项目暂停状态和入箱策略。已入箱时再查手机刷新与推送 |
| 能查到标题，读取却失败 | 目录和正文分开读取。核对原会话所在节点、目录、授权代次、读取或分片错误码 |
| 追问没有进展 | `bridge --check` 检查连接条件，`bridge --status` 查看后台进程。确认 Bridge 版本、同节点 daemon、审批和心跳。避免用重新授权或重发问题做探测 |
| 升级后仅部分功能可用 | 分别核对服务器、客户端、实际运行的 Bridge 进程和手机静态资源版本，检查协议能力与兼容判断 |

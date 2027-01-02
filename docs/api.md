# 接入其他 Agent

`GET /api/version` 返回应用版本，例如 `{"version":"0.15.0"}`。v0.7 兼容 v0.2 至 v0.6 的消息接口。若只使用 Codex CLI，优先参考[现成客户端](codex.md)。自行接入时只需实现发送端，不需要访问手机接口或数据库。

v0.15.0 的[一键预设](mobile-client.md#终端菜单和预设)只改变原电脑上的授权流程。无新增协议字段。文件访问仍须独立配对，电脑回合追加仍须核对 `desktop_live.steerable`、项目签名和目标回合。

v0.14.0 可跟踪电脑发起的回合，另经授权后可从手机追加文字。沿用已有路径，详见[电脑回合跟踪与追加](#v0140-电脑回合跟踪与追加)。

### v0.12.0 可选的 Codex 额度摘要

`GET /api/version?bridge=1` 声明 `supports_quota=true` 时，已获本机许可的 Bridge 可在 `claim.presence` 中携带 `quota`。旧服务省略整个字段。后续不带摘要的上报替换该节点的旧记录。

| 字段 | 内容 |
| --- | --- |
| `kind`、`sampled` | `chatgpt`、`apiKey`、`signedOut` 或 `unknown`，采样 Unix 秒 |
| `initial`、`plan` | 可选单个 ASCII 字母或数字及受限套餐枚举 |
| `primary`、`secondary` | 可选窗口，`remaining` 是 0 至 100 的整数，可附正整数 `minutes` 和 Unix 秒 `reset` |

只在已鉴权的 `GET /api/inbox?catalog=1` 的 `bridges[]` 返回符合条件的记录。设备需有效、节点在线且 daemon 可用。采样达到 150 秒或超前超过 30 秒时隐藏。对话响应不含该字段。窗口缺失表示未知，不能按零处理。

### v0.11.0 项目文件端到端加密通道

当 `GET /api/inbox` 返回 `file_actions=true`，新版网页可通过现有网关请求项目文件。原电脑必须在相同节点单独授权，并为每个浏览器签发新的配对码。已有附件授权不自动升级。加密文件项目关闭旧版附件读取，配对、验证或传输失败时均不能切换到明文通道。

**信任边界**　文件操作、相对路径、文件名、目录、缩略图、文件正文和操作结果封装在加密消息内。中转服务仍可见账号、设备、来源、项目名、随机配对编号、请求编号、传输状态、字节数和时间。对话、通知、审批、引用所在的原回答及历史离线副本遵循各自的可见范围。浏览器、电脑和提供 JavaScript 的站点必须可信。页面代码被替换或终端失陷时，攻击者可能接触解密后的内容。

**配对**　电脑端为当前账号、项目授权代次和节点生成随机配对编号及 256 位一次性密钥，配对码有效期 10 分钟。用户仅在可信的目标浏览器中粘贴配对码。配对码不应放进 URL、对话、通知或日志。第一个通过认证的请求只能查询状态，并带有浏览器生成的新 256 位会话密钥。电脑在同一笔本机事务内消耗配对码、替换密钥、绑定当前手机登录凭据指纹并登记请求编号。回应以新密钥加密。后续换手机、清除密钥或配对回执丢失时，从电脑撤销旧配对并生成新码。每个授权最多保留 12 个配对。勾选保持登录时，浏览器尝试将不可导出的密钥存入 IndexedDB。其余情况只保留在页面内存中。

**请求与回应**　两端使用 Web Crypto 和 Python cryptography。每次请求使用新 UUID v4。双向分别使用 HKDF-SHA256 派生 AES-256-GCM 密钥，随机 12 字节 IV，16 字节认证标签。派生盐为配对编号对应的 16 字节。派生上下文及 GCM 附加认证数据均为 UTF-8 编码的紧凑 JSON 数组 `["agentnote.files.v1",方向,请求编号,凭据指纹,设备编号,项目名]`。方向为 `request` 或 `response`，凭据指纹由手机和云端分别计算。密文封装为 IV、密文和标签，按该顺序拼接。整条消息通过验证后再解析，禁止展示或提交部分解密结果。电脑端验证请求时间窗并在执行前将请求编号写入本机 SQLite，授权或设备变化后旧请求失效。两端需保持系统时间准确。

| 角色与路径 | action | 处理 |
| --- | --- | --- |
| 手机 `POST /api/preferences` | `file_open` | 提供 `id, peer, device, source, project, size`，在本账号和当前手机凭据下申请一次中转 |
| 手机 | `file_put`、`file_status` | 前者上传请求密文分片，后者凭 `id` 查看状态、大小和分片计数 |
| 电脑 `POST /api/messages` | `file_claim` | 提供当前 `source` 和已授权配对编号列表 `peers`，仅本账号对应设备可领取完整请求 |
| 电脑 | `file_read`、`file_commit` | 逐片取走请求密文，完成端点认证后再核对双方设备和取消状态。此时尚未写入用户文件 |
| 电脑 | `file_result`、`file_reject` | 逐片提交加密回应，或拒绝无法验证的请求。拒绝不向云端暴露本机错误 |
| 手机 | `file_get`、`file_cancel` | 一次性领取回应分片，或丢弃本次中转。已完成的写入不会自动撤回 |
| 电脑 | `file_revoke` | 本机先撤销，再通知服务端清理对应来源及配对编号的在途请求 |

分片写入使用 `id, index, size, data`，读取使用 `id, index`。序号从零开始，`size` 为该方向整条密文封装的字节数，`data` 为标准 Base64。每片最多 22 KiB，JSON 请求体不超过 32 KiB。单个原件最多 8 MiB，单条加密前 JSON 最多 12 MiB。中转仅用单进程内存，和旧附件合计最多同时处理 4 项、每账号 2 项。等待电脑领取最长约 20 秒，其他活跃传输停滞约 40–60 秒后失效，绝对上限 20 分钟。服务重启后在途请求失效。上传回执丢失时先核实原目录和请求编号，不得重复创建文件。

**对话关联**　解密后通过 `turns` 批量查询已经同步的回合，`origin` 查找文件来源，`prepare` 在原电脑暂存与特定请求编号、正文摘要、父消息和设备绑定的引用。云端对话只额外携带引用数量。原电脑在提交 Codex 前重新检查引用并补入项目内相对路径。正文中由用户或 Codex 自行写出的路径仍按普通消息同步。任何文件操作均不能替代会话、新建、审批或执行权限。

### v0.10.0 前台变更提示

带 `X-AgentNote-View` 的列表或会话快照可返回 `cursor`，包括 `unchanged` 响应。只能使用当前登录最近收到的游标。以同一手机凭据调用 `GET /api/inbox?watch=<cursor>`，不要附加其他参数。正常等待上限约 22 秒。返回 `{"cursor":"…","changed":true}` 时按当前视图补读，超时无变更返回 `changed=false`。游标是失效提示，不含消息内容，不是历史记录或授权凭据。服务重启会换游标。接口不可用时回退条件轮询，恢复连接只发读请求。

目录项和会话详情的 `route` 是按账号和会话范围生成的定位标识。地址片段使用 `#chat/<route>`，可追加消息编号。解析时仍需登录并匹配可见目录。网页资源通过原 `/api/version?web=…&v=…` 请求，新增 `boot.js`、`core.js` 和 `katex.js`，保留独立完整的 `app.js`。

v0.9.8 可选用 `GET /api/inbox` 条件读取。首次发送请求头 `X-AgentNote-View: v1;;`，下次在同一登录及查询下发送 `v1;<view_tag>;<逗号分隔的 text_tag>`，整个值不超过 1600 字符。无此头仍返回完整响应。

- 返回 `unchanged=true` 时保留上次视图，用 `server_now` 和可选的 `cutoff` 校准时间与保留范围。其余情况以新响应为准，仅对带有已知 `text_tag` 且省略 `full_text` 的条目复用内存中的同一正文。缺少本地副本时去掉请求头重新读取。
- 每次读取仍须通过认证及权限检查。标签在服务重启后失效，不能用于授权。审批原文只在有效对话中出现，不应持久缓存。

收件箱返回 `supports_device_push=true` 时，可向 `POST /api/preferences` 提交 `action=device_push` 和本机已订阅的 `endpoint` 查询 `focus`。加布尔字段 `focus` 可修改此订阅。开启后，仅投递原本符合推送规则的 `permission`、`ask` 和 `error`。其他设备及入箱不受影响。取消订阅会清除此选择。

v0.9.7 的双栏界面复用 `GET /api/inbox?catalog=1` 和原有的会话读取接口。目录与对话可以并行读取，授权范围及写入接口不变。未提供 `catalog` 的旧服务端继续使用单栏。

## 手机通知与清理（v0.9.5）

当 `GET /api/inbox` 返回 `inbox_actions: true` 时，可用手机身份向 `POST /api/preferences` 发送以下操作。账号由登录凭据确定。写操作不自动重发。

| action | 参数与结果 |
| --- | --- |
| `read_all` | `archived` 默认 false。标记该文件夹全部保留期内的消息为已读，不受项目筛选或分页影响。返回 `count` 表示本次变更数 |
| `dismiss` | `id` 为消息 UUID。移出通知和归档列表，单条查询仍返回 `dismissed: true`，对话保留。待回复问题和有效审批拒绝移除 |
| `erase` | 新增 `mode: "delete"`。提交 `device, source, project, session` 和目录中的 `erase_revision` 作为 `revision`，一并删除云端记录及入口 |
| `review_project` | 提交 `device, source, project`。返回 `count`（含归档对话）、`notices`（独立通知）及 `revision` |
| `delete_project` | 上述三个范围字段及确认过的 `revision`。内容变更或冲突返回 409，整次回滚，刷新后重新确认 |

自 v0.9.6 起，带项目和会话的 `stop` 收件箱条目增加 `notice_title`（设备 - 项目 - 对话）。原 `title`、消息编号和跳转逻辑保留。带全文且 `body` 为原文、自动截取的开头或完成模板时，服务端从本轮已同步范围内优先摘取现有结论，自动摘要最多 120 字符，保留原 `full_text`。发送端单独编写的 `body` 保留。锁屏「显示摘要」开启且允许同步时，使用同一标题和最多 120 字符的正文，敏感内容降级。

## 消息往返

1. 生成一个新的 UUID v4。向 `POST /api/messages` 发送 JSON，使用 `Authorization: Bearer <发送端令牌>` 和 `Content-Type: application/json`。令牌只出现在请求头中。下例中的编号每次创建新问题都要更换。

```json
{
  "id": "17740ec7-3f79-4367-a71e-74471cb839da",
  "kind": "ask",
  "source": "Workstation",
  "title": "请选择报告格式",
  "body": "你想先看哪一份？",
  "options": ["PDF 报告", "Excel 表格"],
  "ttl_seconds": 3600
}
```

2. 返回的 `status` 为 `pending` 时，保存响应中的 `id`。间隔至少两秒调用 `GET /api/questions/{id}`，直到收到答案、到期或达到自己的等待时限。客户端重试时必须复用原编号和请求体，避免重复发问。MCP 将有效问题的 `id` 命名为 `question_id`。
3. 手机提交一次 `{"answer":"PDF 报告"}` 后，查询会返回 `status="answered"` 和 `answer`。答复始终是用户输入的文本。不要自动执行回复中的命令，也不要把它当作系统权限。

| HTTP 响应字段 | 含义 |
| --- | --- |
| `status` | `notice` 通知已保存，`pending` 等待中，`answered` 已回复，`expired` 已超时，`suppressed` 已过滤 |
| `delivery` | `push` 符合推送规则，`silent` 仅入箱，`off` 不保存该条消息，`duplicate` 已合并，`legacy` 兼容缺少分类信息的历史记录 |
| `answer` | 仅 `answered` 才包含有效答案 |
| `expires_at` | 问题到期的 Unix 秒数，无到期时间时为 null |

`push` 仅说明通知策略允许推送。订阅缺失、推送服务拒绝请求或设备离线时仍可能收不到锁屏提醒。`suppressed` 直接结束，不要换分类重试。过滤和合并的编号会在服务进程内短期保留，用于识别重试，不含正文。

### 字段与限额

- `source` 1–40 字，`title` 1–80 字，`body` 和回复各 1–1000 字。选项最多 6 个，每项 1–80 字，不能重复。允许自由回复。
- 普通通知用 `kind="notify"`，不带选项。`category` 可填 `notify`、`progress`、`error`、`stop` 或 `permission`。提问用 `kind="ask"`，类别省略或填 `ask`。
- `ttl_seconds` 为 60–86400 的整数，默认 3600。发送端每分钟最多新增 20 条入箱记录。单次 JSON 请求最大 32768 字节，需要 Content-Length。
- 同一编号和相同请求会返回原记录。已入箱的编号被用于不同内容时返回 409。合并开启时，同一来源和分类、同一规则版本和投递方式下，60 秒内的重复通知合并计数。普通回合结束按设备、项目与来源归并，带会话代号的最终答复逐轮保留，其他通知还会比较标题与正文。不同问题和独立权限申请永不合并。

## 接口表

| 方法与路径 | 角色 | 用途 |
| --- | --- | --- |
| GET `/healthz`、`/api/version` | 公开 | 健康检查与版本 |
| POST `/api/messages` | 发送端 | 创建通知或问题 |
| GET `/api/questions/{id}` | 发送端 | 按已知编号查询问题 |
| GET `/api/inbox` | 手机 | 最多 200 条，未过期的待答问题优先。附 VAPID 公钥与设置版本 |
| POST `/api/questions/{id}/reply` | 手机 | 提交一次回复 |
| GET、POST `/api/preferences` | 手机 | 获取设置、按版本写入完整设置，或按 `action` 操作对话、任务、收藏及订阅 |
| POST `/api/media`，GET、POST `/api/media/{id}` | 手机 | 按回答请求一个附件、领取一次或取消 |
| POST `/api/media/claim`、`/api/media/upload`、`/api/media/revoke` | 发送端 | 领取附件请求、上传或按项目清理 |
| GET `/api/pdfjs/5.6.205/{asset}` | 公开 | 仅限阅读器模块、worker 和许可文件 |
| POST `/api/subscribe` | 手机 | 登记浏览器生成的订阅对象，最多 5 个 |
| POST `/api/unsubscribe`、`/api/test-push` | 手机 | 参数为只含 endpoint 的对象。测试只发送到已登记的该设备，忽略静音策略 |

更新设置时使用 GET 的结果，去掉只读字段 `server_time`，保留原 `revision`，修改需要的值再 POST。成功后保存新版本。收到 409 需重新获取当前数据，请勿盲目覆盖其他设备的修改。时间格式为 `HH:MM`，按 UTC+8 处理，开始包含、结束不包含。临时暂停用 Unix 秒数 `snooze_until`，最大两天。

## 失败处理

| 状态码 | 建议 |
| --- | --- |
| 401 | 检查令牌和角色，切勿把两类令牌混用 |
| 403 | 根据附件响应的 `detail` 核对全文、回合结束及设备状态。空响应检查网关路径，发送端还需核对出口地址 |
| 404 | 编号未知、记录已清理或从未创建 |
| 409 | 检查编号复用、重复回复、设备上限或设置版本冲突 |
| 410 | 问题已超过回复时限 |
| 413、415、422 | 核对大小、请求类型和字段格式 |
| 429 | 降低频率，有 Retry-After 时按其建议等待 |
| 502 | 测试推送未被接受，检查推送服务连通性及本机订阅 |

## v0.4 账户、项目与消息

沿用旧 HTTPS 入口的路径、方法、请求体限制和角色。发送端所有操作仍受出口地址限制。只有配对与邀请兑换使用短时码作为 Bearer，客户端不要记录请求头、响应令牌或问题正文。

| 方法和路径 | 操作 |
| --- | --- |
| GET `/api/preferences?account=1` | 查看账户和设备，管理员还可查看用户 |
| POST `/api/preferences` | 主手机传 `action=invite` 和 `name` 邀请用户，或传 `action=pair`、`name`、`role=agent/phone` 配对设备。返回 `code`、`expires_at` |
| POST `/api/preferences` 或 `/api/messages` | 分别在手机或发送端带一次性 Bearer 码兑换，正文仅为 `{"action":"exchange"}`，返回 `token` 和 `name` |
| POST `/api/preferences` | 主手机使用 `rename`、`revoke` 加设备 `id` 改名或解绑，改名还要传 `name`。管理员用 `user`、用户 `id`、`enabled` 管理用户 |
| GET `/api/preferences?mobile=1` | 会话偏好。POST 到原偏好接口时增加 `action=mobile`，传回含 revision 的整份设置。与六类通知的保存版本独立 |
| GET `/api/inbox` | 默认未归档，传 `archived=1` 查看已归档，或按 `device` 和 `session` 一同筛选历史。每次最多 200 条。传 `id` 仅取该项及 `full_text` |
| POST `/api/preferences` | 传 `action=mark`、消息 `id`、`read` 和／或 `archived` 更新标记 |

### v0.6 设备、项目与对话

以下查询都使用手机令牌，只能读取当前账户保留期内的消息。旧版 `GET /api/inbox` 和 `?id=消息编号` 继续可用。

- `GET /api/inbox?catalog=1` 保留原有 `items` 和元数据，额外返回按最近活动降序排列的 `catalog`。目录覆盖保留期内带有 `session` 的会话，不受收件箱 200 条消息的限制。全部消息都已归档的会话从目录隐藏。没有会话代号的普通通知仍在收件箱。
- 每个目录项按 `device`、`project`、`session` 识别，原始发送令牌（`device=owner`）额外按 `source` 区分电脑。展示名称 `device_name` 取设备当前配对名，未配对或已解绑时使用消息来源 `source`。同名设备不能合并。项目缺失时 `project` 为空字符串。
- `id` 是最新消息编号，`title` 优先使用自定义名称，默认取保留期内首轮回答的摘要首行。`body` 预览最近消息或手机输入，`created_at` 取最近活动时间。`count` 统计最终回答数，`unread` 仅统计未归档的未读消息。`permission_mode` 和 `state` 对应最近一轮回答的权限与主追问状态，未追问时 `state` 为 null。目录项不含全文和签名。
- `GET /api/inbox?chat=1&device=...&project=...&session=...` 需要同时传入上述三个标识，使用 URL 参数编码。`device=owner` 时请加 `source`，缺少来源且匹配多个对话时返回 409。顶层 `conversation` 返回该对话当前的目录项，记录已清空时为 null。`items` 按消息入库顺序从新到旧排列，包含已归档上下文、每轮可用的 `full_text` 以及手机输入 `followup` 和 `followup.steers`。同一会话中的权限提醒等消息保留原类别。没有上传的电脑端提示词无法从此接口还原。
- 顶层 `cutoff` 是保留期起点的 Unix 秒数，刷新时客户端丢弃早于或等于该时间的已缓存记录。每页最多 20 条，`full_text` 合计最多 120,000 字符。若顶层 `has_more` 为 true，保留当前查询参数并加上 `before`，值为本页最后一条消息的 `id`。下一页不重复该条消息。游标不属于本对话或已过保留期时返回 404，请重新加载最新一页。单独查询不改变已读标记。手机界面在消息进入视野后使用 `action=mark`。

### v0.6 对话管理与任务状态

- 手机向 `POST /api/preferences` 提交 `{"action":"organize","id":"目录项的消息 UUID","title":"新名称"}`。服务器根据实际消息或有效的首轮临时目录项确定账户内的设备、项目和对话。消息已清理或不属于当前账户时返回 404。
- 每次只改一项。可选字段为 `title`（去掉首尾空白后最多 48 个可打印字符，空字符串恢复默认）、`pinned`（对话置顶）、`project_pinned`（项目置顶）、`prompt_sync`（允许接收本机已授权的电脑输入）。后三项为布尔值。项目设置仅适用于同一台电脑的这个项目。目录项和 `conversation` 都包含这些布尔值、`custom_title`（默认空字符串）以及本机最近上报的 `prompt_allowed`（默认 false）。客户端可按置顶标记分组展示。
- `task` 是最近任务的显示状态。手机追问依次为 `queued`、`received`、`running`，终态为 `completed`、`failed` 或 `expired`。电脑端开始和中断分别显示 `running` 和 `failed`，收到最终回答显示 `completed`。等待权限审批显示 `approval`。未收到心跳的回合超过 10 分钟没有新状态则显示 `unknown`。已收到过心跳的回合连续 180 秒失去更新显示 `disconnected`。请在电脑端核对。
- 电脑端可向 `POST /api/messages` 提交 `action=activity`，包含该轮最终回答的 UUID v4 `id`、`project`、`session`、`source`、`prompt_allowed`、`state`（`running` 或 `interrupted`），可携带 Unix 秒数 `started_at`。活动不生成消息或新的回复目标。v0.6.1 支持在获准的运行事件里附带本轮输入，首轮可在目录显示 `temporary=true`、`count=0` 的「新对话」，使用本轮 `id`。从 v0.7.2 开始，无输入的新对话可在首个有效心跳后展示。电脑端运行或等待审批期间不能新建竞争的追问，已在运行的手机任务仍按原有规则处理补充说明。

### v0.7.2 长任务状态

- `POST /api/messages` 的 `policy` 返回 `supports_heartbeat: true` 表示支持跟踪。发送端提交 `action=heartbeat`、`source` 和 `tasks`，最多 100 项，仍需符合请求体大小限制。每项包含 `kind`、`id`、`session`、`project`。手机任务用 `reply` 和已领取任务编号，电脑任务用 `desktop` 和同轮 Stop 编号。每分钟核对实际运行状态后提交 `state=running` 或 `approval`。不发送输入、回答、原始路径或 Codex 会话编号。
- 返回的 `active` 列出已核实的任务编号。指定 `probe=true` 时不续期，另返回仍可确认的 `received` 编号和已完成任务的 `result_ids` 映射。恢复前核对原任务及绑定，不重发输入。运行中追问连续 24 小时无更新会过期。心跳不延长原消息和输入的保留期。
- 收件箱返回 `server_now` 用于校准手机时钟。目录和对话按需提供 Unix 秒数 `started_at`、`last_heartbeat`、`approval_at`，以及结束后的 `duration_seconds`。无可靠时间时字段可为空。计时无需额外轮询。

### v0.6 电脑端输入同步

- 发送端查询 `action=policy` 时增加 `source`，服务端会额外返回 `supports_prompts=true` 与 `prompt_sync`。后者要求全文同步开启且手机没有暂停该项目。手机的项目开关默认允许接收，但电脑本机默认关闭发送，手机无法代替本机授权。未收到服务器明确支持时不发送电脑输入。
- 自 v0.6.1 起，仅当策略同时返回 `supports_live_prompts=true` 和 `live_prompt_sync=true`，且本机已授权时，才在 `running` 活动上附带 `prompt_allowed=true`、`desktop_prompt` 和 `prompt_truncated`。要求未关闭回合结束通知。中断事件不携带文本。
- `chat=1` 的最新页额外返回顶层 `pending_input`，有临时输入时包含 `id`、`text`、`truncated`、`created_at`，否则为 null。临时输入不参与分页和已读计数。中断、暂停或超过 10 分钟不再显示。最终回答沿用同一 `id`，写入时移除临时输入并独立核对该次请求中的输入。
- 电脑本机发起的 `stop` 消息可报告 `prompt_allowed`。仅在本机授权、服务器允许且同时同步回答正文时附带 `desktop_prompt`（1 至 4,000 字符），可用布尔值 `prompt_truncated` 标记截断。手机发起的 `job_id` 回合不接收这些字段。服务端写入前再次检查同步开关，暂停期间丢弃在途输入。
- 电脑输入只在聊天详情的 `pending_input` 或已完成轮次的 `items` 中返回，不进入推送、摘要、目录、普通收件箱或单条详情。未同步时 `desktop_prompt` 为 null。暂停不删除历史，恢复也不补传过去的输入。输入随对应回答过期，重命名和置顶随对应历史清空。为避免自动恢复上传，服务端保留暂停设置，仅使用账户、设备、来源和项目组合的哈希值标识该范围。

### v0.7 按需历史与云端清理

沿用已部署的 HTTPS 路径和角色校验。所有历史请求都按账户、发送设备、项目、会话隔离，旧版 `owner` 设备同时匹配 `source`。手机端使用 `POST /api/preferences`，发送端使用 `POST /api/messages`。以下为 `action` 取值。

| 手机操作 | 字段及结果 |
| --- | --- |
| `history_request` | 传 `device`、`source`、`project` 和 `kind`。`discover` 只请求目录。`sync` 需再传已知 `session`。`limit` 取 10、30、100 或 0（全部），时间可用 Unix 秒 `from_ts` 到 `to_ts`，含起点不含终点。`prompts` 默认 false。返回 `id` 和 `status` |
| `history_status` | 传任务 `id`，返回 `queued`、`running`、`completed`、`failed` 或 `expired`，另有进度 `count` 和错误信息。查找完成时返回 `entries`。排队限 15 分钟，处理时连续 5 分钟无进展会过期 |
| `storage` | 返回 `bytes`、`history_bytes` 和 `rows`。按会话估算文本字节数，含已归档记录。`count` 为合并后的轮数，`history_count` 包括缓存补全的记录。`last_sync` 记录同步历史的时间 |
| `erase` | 传范围四字段、`mode` 和刚读取的 `erase_revision` 作为 `revision`。`selected` 另需 1 到 500 个不重复的 `ids`。`history` 只删缓存，`all` 清空会话，`forget` 移除空入口。数据变化或正在处理任务时返回冲突，请重新读取 |

从 v0.7.1 开始，目录响应中的 `history_titles: true` 表示支持查找标题。手机可在 `discover` 请求传 `titles: true`，发送端按本次任务返回 Codex 的 `name` 作为 `entries[].title`，最多 48 个字符。无标题时，只有本次也请求 `prompts: true` 且项目允许输入同步，才会返回可选的 `entries[].preview`，最多 48 个字符。查找结果随任务在 1 小时后过期，手机自定义名不变。未请求标题时仅返回代号和更新时间。

发送端通过 `history_claim` 上报 `source` 和授权项目快照 `projects`，包含 `project`、`prompts` 与授权变更标记 `generation`。返回的 `job` 为 null 或手机请求。`history_batch` 按任务 `id` 交付目录 `entries` 或问答 `turns`。超长回答先通过 `history_part` 提交 `mid`、`index` 和 `text`，再传分段数 `chunks`。`history_finish` 标记完成或失败。每个请求限制 32 KiB，已接收批次不会因后续传输中断自动撤销。

v0.7.1 的 `history_finish` 在失败时通过 `error` 发送固定代号。可用值包括 `daemon`、`list`、`not_found`、`changed`、`read`、`turns`、`oversize`、`policy`、`access`、`upload`。服务端只返回预设提示，其他内容统一改为通用提示。同步时找不到原会话或会话信息已变化，`history_status` 还会返回 `reselect: true`，供手机提供重新查找入口。

`GET /api/inbox?catalog=1` 返回 `history_projects`，即使项目还没有消息。聊天分页按原时间合并，`history=true` 标识独立历史卡片，`stub=true` 标识没有普通消息的入口。导入不进入普通收件箱、推送或追问队列。`history_revision` 变化时应重新加载分页。历史缓存的 24 小时保留期从导入时计算，不能用日常消息的 `cutoff` 丢弃已导入的旧对话。

### v0.7.3 找回原追问

- 手机收到的 `followup.recoverable` 表示可以发起原回答核对。提交 `history_request` 时指定 `kind=recover`、原追问的 `recover_id` 及原来的 `device`、`source`、`project`、`session`。此操作只读一轮，不传时间范围、输入或数量。
- 在领取和提交时再次核实授权。电脑通过 `history_claim` 取得 `recover_id`、`recover_parent`、`permission_mode` 和 `key_id`，仅当本地绑定和最新回合一致才可提交。使用原有 `history_part` 分片后，以 `history_batch` 提交带 `recover_id` 的单个答案，不得夹带输入。成功即原子完成，返回 `recovered_id`。手机的 `history_status` 也会返回该结果编号。失败沿用 `history_finish` 和固定错误码。
- 普通 `sync` 可下发 `past_replies`，最多包含同一对话的 100 个近期失败追问编号。电脑核对本地回合后可在对应的历史回答上传 `past_reply_id`，省略已知的手机提问。缓存有效时原追问带 `history_result_id`。只读关联随缓存清理，不会改变执行权限或续聊位置。

### 会话往返

1. 发送端向 `/api/messages` 提交 `action=policy` 和项目简称 `project`，取回 `sync`、`reply`。v0.5 还返回 `supports_inherit=true`，仅表示服务器支持继承模式的消息格式。仅在本机也允许时同步。普通消息也可使用 `project` 关联通知规则。
2. 已授权的最终回答使用 `kind=notify`、`category=stop`，包含本机生成的 `session` 代号、`project`、摘要 `body`、`full_text` 和 `can_reply`。超长正文先提交多次 `action=chunk`，含同一消息 `id`、`project`、从 0 开始的 `index` 和 `text`，最后用分段数 `chunks` 代替 `full_text`。单段最多 6,000 字符，总上限 120,000 字符，截断时明确传 `truncated=true`。片段组装有效期十分钟。
3. 手机调用 `POST /api/questions/{消息编号}/reply`，发送 `{"action":"continue","id":"新 UUID v4","text":"追问"}`。追问最多 4,000 字符。相同内容重试复用相同编号。每个可回复的最终回答只保留一个追问位置，必须是该设备和会话的最新回答。
4. 原发送设备提交 `action=claim` 和 `sessions` 代号列表（最多 100 个）。响应 `job` 为空或含 `id`、`parent_id`、`session`、`project`、`text`、`mode`、`permission_mode`、`running_id` 和 `proof`。普通追问的 `running_id` 为 null，向手机发起的回合补充说明时为本次追问编号。任务只领取一次。领取前的等待期限为 15 分钟。领取后五分钟仍未收到开始回执时标记超时，不自动重发。
5. 启动成功后用 `action=receipt`、追问 `id` 和 `status=running` 更新状态，失败传 `failed` 和不含敏感信息的 `error`。新答案按步骤 2 发出，同时携带 `job_id`，完成上一轮。手机在 `followup` 中查看处理状态、`result_id` 和补充说明。
6. 开启补充说明的客户端在运行回执中增加 `steerable=true`。手机只在该轮运行时用 `action=steer` 和 `running_id` 追加。客户端只在领取时指定同一 `running_id` 才能取回，提交补充后发送 `completed` 或 `failed` 回执。每轮最多八次补充。

### v0.5 项目权限

每张会话卡片的 `permission_mode` 由发送端根据[本机项目授权](mobile-client.md)确定。可选值为 `readonly`（默认只读）和 `inherit`（沿用原会话当前的权限和审批设置）。旧消息和缺少该字段的请求按只读处理，已有记录不能通过重试更换模式。

- 发送端只在服务端明确返回 `supports_inherit=true` 且本机已授权时，才能声明 `inherit`。发送 `stop` 通知时，该模式仅用于可回复的通知，必须包含 `project`、`session`、`can_reply=true`、`key_id` 以及 `full_text` 或 `chunks`。分段时在最后一条通知中声明模式和标识。`key_id` 是对完整项目验证码的 UTF-8 字节计算 SHA-256 所得的小写十六进制字符串的前 24 个字符。验证码本身不上传。
- 手机在收件箱、详情和会话历史中读取卡片的 `permission_mode` 和 `key_id`。发起 `continue` 或 `steer` 时回传原模式，继承模式还需发送 `proof`。只读消息不提交 `key_id`，只读追问和补充说明不提交 `proof`。服务端核对模式和签名格式，保留原始签名供发送端验证。相同编号的重试应保持内容、模式和签名不变。模式冲突返回 409，缺少必需的签名或格式错误返回 422。手机接口不返回签名。
- 发送端领取任务后须再次核对本机授权和会话绑定。任务的 `mode` 区分 `reply` 与 `steer`，`permission_mode` 仅供校验。继承模式须由本机使用项目验证码重新计算签名并做常量时间比较，验证失败不得提交给 Codex。禁止把服务端传入的值当作修改本机权限的指令。
- 在连接 Codex 之后、提交继承模式的追问或补充说明之前，再向 `/api/messages` 提交 `action=policy`、`project` 和刚领取的 `job_id`（UUID v4）。只有带任务编号的请求才返回 `job_valid`。服务端复查发送设备、项目、提交手机、回复开关、任务时效和最新消息。补充说明还要求目标回合仍在运行且允许追加。仅在 `job_valid=true` 时继续，字段缺失或请求失败均停止提交。

**签名采用标准 HMAC-SHA256**，密钥为完整的项目验证码（含 `anp_` 前缀）的 UTF-8 字节。签名输入为以下 JavaScript 表达式输出的 UTF-8 字节，不加换行。将结果编码为 64 个小写十六进制字符。

```js
JSON.stringify(["agentnote.inherit.v1", action, id, mid, session, running_id || "", text])
```

`action` 为 `continue`（对应任务的 `mode=reply`）或 `steer`。`id` 是本条追问或补充说明的编号，`mid` 是原消息编号（任务的 `parent_id`），`session` 取自原卡片，UUID 使用小写带连字符的标准形式。`text` 为去掉首尾空白后实际提交的文本。签名只验证本条输入，不加密消息内容。

## v0.8 运行过程

`POST /api/messages` 沿用发送端凭据。`policy` 带 `source` 时可返回 `supports_progress` 与 `progress_sync`，`claim` 返回的追问任务也带有 `progress_sync`。仍需本地项目授权和当前回合绑定。旧端缺少能力标记时保持原有行为。

- `action=heartbeat` 的 `tasks[].progress` 可携带 1–12 个 `{"kind":"commentary","text":"正在核对图例。"}` 或 `kind=tool` 的条目。每条 1–180 字，工具名称限 [RunStep](../server/models.py) 的固定类别。服务端按类型和内容去重，保存最近 12 条，加上服务端时间 `created_at`。响应中 `progress_received` 列出已接受进展的任务编号。
- 仅上报变化时使用 `progress_only=true`，每个任务须有进展且不带 `state`，不能更新联系时间、审批或任务期限。`probe=true` 禁止携带进展。旧端拒收扩展字段时正常心跳可去掉这些字段重试。`action=progress_off` 携带 `source,project`，禁止本轮继续写入。
- 手机 `GET /api/inbox?chat=1` 带原对话定位参数，最新一页的 `pending_progress` 返回运行中的进展，已完成记录用 `items[].progress`。无数据时可省略。列表摘要、单条通知、推送和历史导入不携带这些字段。

## v0.8 图片与 PDF

1. 手机 `POST /api/media`，发送 `{"mid":"原回答 UUID","ref":"figures/Figure%201.pdf"}`。`ref` 保持原 Markdown 目标文本，去掉外围尖括号，保留原有百分号编码。只接受仍有全文、具备同步资格的原回答。返回 `id` 和 `status=pending`。
2. 发送端 `POST /api/media/claim` 携带 `source`，返回 `job=null` 或含 `id,mid,ref,session,project` 的任务。Bridge 必须在本地核对已登记的链接和授权，不接受手机直接指定的任意路径。
3. 发送端 `POST /api/media/upload` 按 `{id,index,size,data}` 回传。`size` 是原文件总字节数，最大 8 MiB。`index` 从零开始，每片编码前为 23 KiB，末片可短，`data` 是 Base64。可乱序，重复索引返回 409。保留 32768 字节请求上限。失败时发送 `{id,error}`，取值 `denied`、`unavailable`、`format`、`size` 或 `transfer`。
4. 原手机约每 2 秒 `GET /api/media/{id}`，202 返回 `status,received,size`。完成后 200 返回原始二进制附件，禁止缓存，消费一次即释放。无法提供时可返回 409，已过期或无权访问可返回 404、410 或 403。取消时向同一路径 POST `{}`。
5. 发送端 `POST /api/media/revoke` 带 `source,project`，清除此范围的在途请求。每次操作均须使用原角色凭据。中转限额与过期时间见[安全说明](../SECURITY.md)。

公开静态资源名称只允许 `pdf.min.mjs`、`pdf.worker.min.mjs` 和 `LICENSE`。这些资源不包含任何用户 PDF。

### v0.8.2 网关兼容

手机从收件箱列表或聊天页响应读取 `media_actions`。有文件授权的 Bridge 通过 `GET /api/version?media=1` 检查同名字段，正常缓存 5 分钟。常规 `GET /api/version` 响应保持不变。仅在明确返回 `true` 时使用下表中的路径，否则沿用上节接口。单次传输固定使用一种方式，不因拒绝或请求超时自动换路重发。

| 调用方 | 路径 | JSON 中的 `action` 及其余字段 |
| --- | --- | --- |
| 手机 | POST `/api/preferences` | `media_request` 带 `mid,ref`，`media_fetch` 或 `media_cancel` 带 `id` |
| 发送端 | POST `/api/messages` | `media_claim` 带 `source`，`media_upload` 带原分片或错误字段，`media_revoke` 带 `source,project` |

原有角色、发送端来源限制、项目授权、分片上限和一次消费规则不变。两套路径共用请求编号、内存队列与上传限流。手机取回成功时直接返回二进制，等待中仍返回 202。阅读器代码由同源 `GET /api/version?pdfjs=5.6.205&asset=pdf.min.mjs` 等提供，限上述三个固定名称。

## v0.9 项目新建对话

以下动作复用原有 HTTPS 路径。项目按账户、设备和项目简称定位。共享旧发送端令牌的设备还须匹配 `source`。字段之外的数据会被拒绝，手机不能指定本机目录、已有会话、命令参数或审批策略。

| 角色与路径 | 操作 | 必要数据及结果 |
| --- | --- | --- |
| 电脑 `POST /api/messages` | `create_claim` | `source`、完整 `projects` 列表和可选 `models`。返回 `job` 或空值。空项目列表撤销公告 |
| 手机 `GET /api/inbox?catalog=1` | 查看目录 | `create_projects` 含设备、来源、项目、`updated`、`epoch`、`access`、`permission_mode`、`key_id`、`models` 和 `project_pinned`。历史目录也返回置顶状态 |
| 手机 `POST /api/preferences` | `project_pin` | `device`、`source`、`project`、布尔值 `pinned`，用于已公告但还没有消息的项目。有消息时仍可使用 `organize` |
| 手机同上 | `create` | `device`、`source`、`project`、本次 UUID v4 `id`、`epoch`、`access`、去首尾空白后 1 至 4000 字符的 `text`。按需包含 `model`、`effort`、`proof` |
| 手机同上 | `create_status` | 仅 `id`。和创建时一样返回 `id`、`status`、可空的 `session` 与 `error`。仅原手机可查。404 时先核对项目，禁止自动重发 |
| 电脑 `POST /api/messages` | `policy` | `source`、`project`、`job_id`。分别在新建本机线程和发送首条输入之前要求 `job_valid=true` |
| 电脑同上 | `create_bind` | `source`、`id`、`epoch` 和由本机生成的 `session`。同一绑定重试返回 `ok=true`。拒绝已有会话或绑定到不同会话 |

- 每次公告最多 50 个项目。每项含 `project`、32 位小写十六进制 `epoch`、`access`（`readonly` 或 `workspace`）和可空的 24 位 `key_id`。每台电脑最多 32 个模型，每项含 `model` 和去重的 `efforts` 数组，支持 `none`、`minimal`、`low`、`medium`、`high`、`xhigh` 中本机可用的子集。v0.9.9 起还可按本机能力提供 `max`、`ultra`。不指定模型时沿用电脑默认且不得单选强度。
- 授权公告有效期 45 秒。每账户每分钟最多 10 次新建。相同手机、编号和内容重试只返回当前状态，内容冲突返回 409。领取前为 `queued`，20 秒内只能领取一次。领取后为 `received`，须在 90 秒内完成绑定。绑定时变为 `bound`，会话详情里的 `mobile_start=true` 表示只展示首条用户输入与任务，不渲染占位回答。绑定前可用 `receipt` 报告 `failed`，超时为 `expired`。绑定后首轮用相同编号复用追问回执、心跳和结果协议。
- 电脑领取的 `job` 包含 `mode=create`、`id`、`parent_id`、`project`、`epoch`、`access`、`permission_mode`、`text`、`model`、`effort`、`proof`、`progress_sync`。授权代次、模式和选项必须匹配。普通只读项目无签名。继承项目无论只读还是写入均要求项目验证码签名。只有电脑在继承项目上明确授权写入时，才允许新建写入会话。
- 签名与续聊同样采用 HMAC-SHA256 和紧凑 UTF-8 JSON。按顺序编码 `["agentnote.create.v1", id, project, epoch, access, model或空字符串, effort或空字符串, text]`，输出 64 位小写十六进制。签名只由电脑校验，项目验证码不上传。

## v0.9.1 设备状态、原会话恢复与手动重试

### 设备与节点

`GET /api/version?bridge=1` 声明 `bridge_presence=true`，默认版本响应不变。支持时普通 `claim` 可携带下列示例中的 `presence`，不与 `running_id` 混用。外层 `sessions` 继续表示可领取的会话，空列表仅配合状态报告使用。

```json
{
  "action": "claim",
  "sessions": [],
  "presence": {
    "source": "Demo",
    "node": "0123456789ab",
    "daemon": true,
    "sessions": {"aaaaaaaaaaaaaaaaaaaaaaaa": "saved"}
  }
}
```

- 节点代号为 12 位小写十六进制。内层 `sessions` 的键是至多 100 个本机绑定代号，值为 `loaded`（已加载）、`saved`（可在追问时尝试恢复）、`manual`（需要手动恢复或授权）或 `unknown`（加载列表不完整或不可用）。不保证会话空闲、仍存在或有执行权限。
- 目录及聊天响应的 `bridges` 返回 `device, source, node, daemon, stamp, online, sessions`。按账户和有效设备筛选，旧 owner 同时匹配来源。聊天仅列对应设备。会话代号限定在当前数据范围内，过期或无权限时不返回相关代号。服务器按接收时刻计算 45 秒在线窗口，不持久化。
- 授权恢复原会话只在电脑配置。手机仍发送原有 `continue`。冷恢复前后两次 `policy` 提供项目、设备来源和追问编号，必须返回 `job_valid=true`。只读追问也要求来源匹配。执行中任务和历史同步不会触发再次提交。

### 明确未提交的追问

电脑发送 `action=receipt, status=failed, not_submitted=true` 需要仍处于 `received` 的普通追问，不能用于新建首轮、追加或已经上报运行的任务。旧服务器返回 422 时可降级为普通失败回执。新服务对旧失败采用保守默认值。回执仅声明失败阶段，不提交或重发模型输入。

手机在 `followup.not_submitted=true` 且 `followup.retryable=true` 时可供用户确认重试。向原父消息的回复接口提交 `action=continue`，保留原文和权限，另传 `retry_of` 为该条失败追问的编号，`id` 取新的 UUID v4。继承模式按新编号重新计算既有格式签名。重复确认同一次传输须复用新编号。服务端在事务内核对最新原回答、设备、权限、失败阶段及原文，保留旧编号摘要防止重复使用。状态不明时沿用 `recoverable` 的只读核对流程。

## v0.9.2 失败后继续与过期核对

沿用原有手机和电脑接口，字段按能力逐步使用。

- 手机只在 `followup.can_continue=true` 时可显式从失败或过期消息继续。向原父消息发 `action=continue`，`id` 用新的 UUID v4，`continue_after` 指向当前失败或过期的追问，正文允许改写。不能与 `retry_of` 或 `running_id` 同用。未指定模型时，继承签名保留原七项，再追加第八项 `continue_after`。同一请求重试沿用同一编号。此前的消息按时间顺序返回在 `followup.previous`，各自带 `steers`。
- `claim` 仅在需要时给出 `continue_after` 或 `after_turn`。后者是已核实中断的手机请求编号，电脑必须从本机定位真实回合。仅在确认该回合仍是原会话最新的失败或中断回合后允许继续。收到后先检查 `policy`，提交前再次核对 `source`、`job_id` 和 `job_valid`，包括只读和追加。
- 电脑对已运行的追问发 `receipt` 时，`status=failed, terminal=true` 表示已核实失败或中断。不得同时设置 `not_submitted`。仅对 `history_claim` 中带 `verify_terminal=true` 的 `recover` 请求，可在重新核实后发送 `history_finish`，字段为 `status=failed, error=not_completed, terminal=true`。没有完整回答时不创建回复。`history_status` 可能给出 `can_continue=true`，手机刷新并核对最新消息后再显示输入框。旧错误文字不改变状态。
- 未领取 15 分钟的普通追问标为未提交。领取超过 5 分钟未确认启动的任务，`heartbeat` 探测可额外返回 `expired` 编号列表。电脑核对原任务后，可在领取后 24 小时内以 `receipt` 的 `status=running, verified_start=true` 恢复跟踪。该操作不会领取任务或启动新回合。
- 关闭回合结束通知时，卡片可带 `stop_disabled=true`，`policy` 不再允许追问或同步输入。恢复通知后未领取的旧任务不会重新派发。已过时的结束通知回执可带 `stale=true`，电脑忽略其绑定变更。已确认中断的回合不会被更早的审批通知阻塞，新的审批请求仍有效。

## v0.9.3 手机启动与订阅兼容

- `GET /api/version?web=app.js&v=0.9.3` 和 `GET /api/version?web=style.css&v=0.9.3` 仅提供本次部署的两个公开文件。版本须与服务端一致，缺失、重复、混用或附加参数会被拒绝。原始静态路径、版本查询、能力探测和 PDF.js 路径保留。
- 上述资源与成功的 `GET /api/inbox` 响应按 `Accept-Encoding` 协商 gzip，保留 `Cache-Control: no-store` 和 `Vary: Accept-Encoding`。不声明支持或明确拒绝 gzip 时返回原文。浏览器的收件箱请求超时为 45 秒，包含响应体下载。通用 API 写请求仍为 15 秒，超时不会自动重发。
- v0.9.3 手机提交 `POST /api/subscribe` 时只发送 `endpoint` 和 `keys` 中的 `auth`、`p256dh`。服务端兼容浏览器附带的 `expirationTime`，限空值或 0 至 2⁵³−1 的整数毫秒时间戳，不入库。其他未知顶层字段、无效端点或密钥仍返回 422。

## 参考实现

路由在 [server/app.py](../server/app.py)，输入结构在 [server/models.py](../server/models.py)，偏好策略在 [server/prefs.py](../server/prefs.py)。具体 MCP 工具参数、超时与返回值见 [client/agentnote_mcp.py](../client/agentnote_mcp.py)。

## v0.9.4 连接导入对话

收件箱 `history_connect: true` 表明云端支持连接。以下为空闲会话的连接流程。

1. 手机向 `POST /api/preferences` 发 `history_request`，指定 `kind=connect`、设备、来源、项目、会话代号及 `latest_id`（正在查看的最新历史消息 UUID）。禁止携带同步范围、输入、标题和找回参数。用 `history_status` 查进度。
2. 发送端从 `POST /api/messages` 的 `history_claim` 取得请求。校验项目、原会话、最新完成回合与授权后，提交 `history_connect`，包含任务 `id`、`source`、本机最新回合的消息 `latest_id`、`permission_mode`，仅继承模式携带 `key_id`。服务器核对当前最新历史及别名，只能为仅有历史的对话创建独立续聊入口。
3. `connected_id` 等于任务编号时才确认绑定。回执不明可提交 `history_connect_status` 和 `id`、`source` 查询，未提交的连接关闭并返回空编号，不重放。连接不会提交模型输入。后续消息使用原追问流程。

## v0.14.0 电脑回合跟踪与追加

手机从 `GET /api/inbox` 读取顶层 `desktop_live=true`，发送端从带 `source` 的 `policy` 读取 `supports_desktop_live=true`。能力标志只说明服务端支持协议。原始 Codex 会话号、回合号和工作目录留在电脑。

### 确认当前回合

- **自动跟踪**　已授权项目的 `UserPromptSubmit` Hook 发送 `activity`，Bridge 核对同一回合后发送 `kind=desktop` 心跳。两者使用该轮最终 Stop 的 UUID v4。跟踪状态无需开启输入同步或历史读取。
- **同步提示**　支持此能力时，`sync` 成功的 `history_finish` 可带 `live_state`，取 `running` 或 `approval`。仅有历史的对话在同步完成后 120 秒内可在详情最新页收到 `conversation.live_hint`。这只是同步时的快照，不能用于追加、审批或停止。
- **手动连接**　原电脑需已授权全文、历史读取和手机追问。仅 `kind=connect` 的 `history_request` 可加 `live=true`。Bridge 在 `history_claim` 声明 `live=true`，双方都声明时才收到 `job.live=true`。空闲时仍走原连接流程。活动中须确认最新回合正在运行，紧邻的上一轮已完成且有真实回答，并复核手机所见的最新历史记录。本轮开始时间须在保留期内，不早于上一轮历史时间，也不能超前服务器超过 60 秒。
- **确认结果**　沿用 `history_connect` 的 `id`、`source`、`permission_mode` 和继承模式的 `key_id`。`latest_id` 取上一轮的 Stop 编号。另须同时传本轮 Stop 编号 `live_id`、开始时间 `started_at`（Unix 秒）、`state`（`running` 或 `approval`）和布尔值 `steerable`。成功返回 `{"ok":true,"live_id":"本轮编号"}`，手机查 `history_status` 得到 `status=completed`、`watching=true`。这表示连接请求完成，回合状态仍看对话详情。回执不明用 `history_connect_status` 核对同一 `live_id`，不重发输入。
- **兼容**　缺少任一端的 `live` 声明时仅支持空闲连接。旧服务以 HTTP 422 拒绝扩展字段时，新 Bridge 可省略 `history_claim.live` 或常规心跳的 `desktop_link` 重试。旧授权不自动获得电脑回合追加权限。

### 向正在运行的电脑回合追加文字

1. 在原电脑用 `anc manage → H → L` 或 v0.15.0 的「完整交互」预设确认「电脑回合追加」，需先开启全文、手机追问、运行时追加和继承电脑权限。仅常规 `desktop` 心跳可在任务中带 `desktop_link`，包含 `permission_mode="inherit"`、`key_id` 和布尔值 `steerable`。省略、关闭或更换密钥会使旧的待处理追加失效。`probe` 和 `progress_only` 均禁止带此字段。
2. 精确定位的 `chat=1` 最新页可返回 `conversation.desktop_live`，含 `id`、`steerable`、`steers`。允许追加时另有 `permission_mode="inherit"` 和 `key_id`。仅使用当前详情中的授权，忽略旧回答或缓存的权限。运行过程仍看 `pending_progress`，审批和停止各需独立授权及有效请求。
3. 手机向 `POST /api/questions/{mid}/reply` 提交 `action=steer`、新 UUID v4 `id`、`running_id`、`text`、`permission_mode="inherit"` 和 `proof`。按[原签名规则](#v05-项目权限)签署，`mid` 和 `running_id` 都取 `desktop_live.id`。每轮最多 8 条，每条最多 4,000 字符。仅支持文字。
4. 心跳响应中的可选 `desktop_pending` 列出有排队追加的电脑回合编号，单独上报进度时也可返回。Bridge 用 `claim` 携带 `source`、`sessions=[session]` 和 `running_id` 领取。核对 `mode=steer`、`parent_id=running_id=mid`、项目、授权和签名。提交前带 `source`、`project`、`job_id` 查询 `policy`，仅 `job_valid=true` 且原回合仍可接收输入时调用 `turn/steer`，再发送 `completed` 或 `failed` 回执。
5. 失联达到 180 秒、待审批或正在停止时禁止追加。排队超过 15 分钟或领取后 5 分钟未确认会过期。真实 Stop 入箱时，仍在排队或已领取但未确认的追加标为失败。记录随回答在详情的 `desktop_steers` 展示。后续 `continue` 仍须有可回复的最终回答。

## 手机审批与权限提醒

- 发送端通过带来源的 `policy` 查看 `supports_approvals`，同时核对本机授权。同步 Hook 或 Bridge 向 `POST /api/messages` 发 `approval_request`，包含新的 UUID v4 `id`、`source`、`project`、`session`、`key_id`、`tool`（`Bash` 或 `apply_patch`）、`command`（1–6000 字符）、`reason`（至多 500 字符）。返回 `waiting` 和 Unix 秒数 `expires_at`。单账户最多 6 条，全局最多 32 条。
- 未携带 `live` 时沿用 v0.9.4 同步 Hook，最长 120 秒。v0.9.8 的 `supports_native_approvals=true` 表示支持原生请求。Bridge 仅在本机核对已加载会话的待处理请求后加 `live=true` 和 `reject`（`decline` 或取消整轮的 `cancel`）。原发送端约每 2.5 秒复核并轮询，等待中每次成功轮询将 `expires_at` 续至约 35 秒后。持续在线没有固定总时限，手机读取不能续期。
- 只有获得 F 授权且 Codex 提供匹配的持久规则选项时，原生 `Bash` 请求才可携带 `prefix`。它是 1–64 个非空、可打印的参数组成的数组，总计最多 2000 字符。手机只能选择这一原始前缀。
- 只有有效对话详情包含 `approval` 的操作、验证标识、到期时间和状态。手机明确确认后向 `POST /api/preferences` 提交 `approval_decide`、`id`、`decision`（`allow`、`deny` 或有前缀时的 `prefix`）、`proof`。旧式签名内容为紧凑 UTF-8 JSON 数组 `["agentnote.approval.v1",id,session,project,tool,command,reason,decision]`，不转义中文。原生请求使用 `["agentnote.approval.v2",reject,id,session,project,tool,command,reason,decision]`。若提供前缀，在 `reject` 和 `id` 之间再放入整个 `prefix` 数组，单次允许或拒绝也须签入该数组。使用项目验证码作为 HMAC-SHA256 密钥，输出小写十六进制。手机不传密钥。
- 原发送端向消息接口发 `approval_poll`、`id`、`source`，返回 `waiting`、`expired` 或带决定与签名的 `decided`。原 Hook 或 Bridge 复核签名与授权后，以 `approval_close`、`id`、`source`、`handled` 确认消费。仅收到明确成功回执且本机仍有效时才输出决定。`approval_handled` 记录电脑确认的决定，无法证明命令成功运行或规则已保存。
- `catalog=1` 时，等待审批的会话可带 `approval_status`（`waiting`、`decided`、`handled`、`desktop` 或 `unknown`）。任务状态不能代替有效的 `approval`。顶层 `approval_delivery` 可返回本手机最近一次权限推送的时间与状态，`accepted` 只表示推送服务已接收。
- 「权限申请」关闭时，有效的审批仍保留在原对话，通知默认已读并移出通知中心，目录可带 `approval_hidden=true`。通知设置不能代替项目授权。
- 操作与签名仅在申请有效期间留在服务进程内存。过期、撤权、重复、服务重启或回执不明不产生新的许可。普通权限提醒不带操作详情。附件沿用原有一次性接口，手机端将等待上传和下载停滞分开计时。

## v0.9.9 能力协商与版本查询

普通 `GET /api/version` 仍只返回服务端版本。Bridge 使用 `GET /api/version?bridge=1` 检查下表的能力。手机从 `GET /api/inbox` 读取对应标志或当前会话的可用选项。缺少标志时请省略新字段，旧版服务端会拒绝未知参数。

| Bridge 能力 | 手机端依据 | 用途 |
| --- | --- | --- |
| `supports_bridge_version` | `supports_versions`、`bridges[].version` | 区分服务端版本、各节点版本和稳定版 |
| `supports_followup_models` | 聊天页的 `bridges[].models` | 指定当前追问的模型与推理强度 |
| `supports_interrupt` | 目录项或 `conversation` 的 `interrupt` | 核对并停止指定回合 |

- 版本上报使用普通 `claim` 的 `presence.version`，格式为三段数字，例如 `0.9.9`。一个账户的不同节点可以运行不同版本。旧节点未上报时保留未知状态。读取目录和聊天不会向 GitHub 发起请求。
- 用户主动检查更新时，手机向 `POST /api/preferences` 提交 `{"action":"check_version"}`，返回 `{"stable":"0.9.9"}` 这样的版本号。服务端仅读取公开仓库 `Witiy/AgentNote` 的 `stable/VERSION`，不跟随重定向，不传用户凭据，不执行安装。额外参数返回 422，查询失败返回 503。进程缓存成功结果 300 秒，失败结果 30 秒。

### 已有对话选择模型

1. Bridge 用 `claim.presence.models` 公告本机可选列表，格式与 `create_claim.models` 相同。每项包含 `model` 和 `efforts`，如 `{"model":"lab.1","efforts":["low","high"]}`。最多 32 项。模型标识须匹配 `^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$`。仅公告本机实际支持的强度。
2. `GET /api/inbox?chat=1&…` 仅在当前设备、来源和会话允许续聊，节点在线、`daemon=true` 且会话为 `loaded` 或 `saved` 时，在对应的 `bridges[]` 中提供非空 `models`。公告沿用 45 秒在线窗口。目录的 `bridges[]` 不含此列表。已有对话无需新建项目授权。
3. 手机向 `POST /api/questions/{父消息编号}/reply` 发送 `action=continue` 时可加 `model` 和可选的 `effort`。省略两者沿用电脑默认。单选强度或对 `steer` 指定模型返回 422。选项过期或不可用返回 409，刷新后重新选择。同一请求的重传和 `retry_of` 重试须保留原模型与强度。
4. 领取时，Bridge 在 `claim` 顶层传入 `model_node`，与公告的 12 位小写十六进制 `node` 相同。只有当前仍支持所选组合的节点可领取指定模型的任务。收到 `job.model` 和可选的 `job.effort` 后，在本机重新核对选项及原会话。不可用时报告失败，禁止静默改用默认值。
5. `followup.model` 和 `followup.effort` 记录手机选择。回答详情可带 `selected_model` 和 `selected_effort`。这些字段仅记录请求参数，不能证明实际运行的模型版本。

继承电脑权限且明确指定模型时，按[项目权限](#v05-项目权限)的 HMAC-SHA256 约定签署以下紧凑 UTF-8 JSON。缺省的 `continue_after` 和 `effort` 各用一个空字符串占位。未指定模型时沿用原 v1 签名规则。只读追问仍不传 `proof`。

```js
JSON.stringify(["agentnote.inherit.v2", "continue", id, mid, session, "", text, continue_after || "", model, effort || ""])
```

### 远程停止当前回合

请先在电脑上[单独授权停止](mobile-client.md#远程停止当前回合)。只向手机提供已绑定、正在跟踪且可核实的活动回合。原生线程编号、回合编号、目录和命令都留在电脑上。发送端操作使用 `POST /api/messages`，手机操作使用 `POST /api/preferences`。

| 角色与 action | 参数与响应 |
| --- | --- |
| 发送端 `interrupt_poll` | `source` 和 1–32 项 `tasks`。每项含 `kind`、任务 `id`、`session`、`project`、`key_id` 和本机生成的随机 UUID v4 `ticket`。返回 `request`（空值或一次性的 `id, ticket, proof`）及需换新票据的 `renew` 列表 |
| 手机 `interrupt` | 用户确认后提交新的请求 UUID v4 `id`、当前 `ticket` 和 `proof`。成功返回 `{"ok":true,"state":"queued"}`。重复、过期、回合变化或已离线均返回 409 |
| 发送端 `interrupt_consume` | 提交 `source`、`ticket` 和手机请求 `id`。仅收到 `ok=true` 后才可继续。若审批决定已经提交，返回 409。尚未决定的关联审批会关闭，停止不会批准操作 |
| 发送端 `interrupt_result` | 同上，另加 `status`。核实原回合已中断用 `interrupted`，核验失败或明确未中断用 `failed`，操作后无法确认用 `unknown`。成功返回 `ok=true` |

`kind=reply` 的任务编号取手机追问编号，`kind=desktop` 取电脑活动消息编号。两者均与手机新生成的停止请求编号分开。只有 `interrupt.state=ready` 时可操作，此时服务器一并返回 `ticket, key_id, kind, target`。其中 `target` 为任务编号。手机用项目验证码按前述 HMAC-SHA256 规则签署下列数组，以 `proof` 发送小写十六进制结果。

```js
JSON.stringify(["agentnote.interrupt.v1", id, ticket, kind, target, session, project])
```

- 票据和请求暂存于进程内存。就绪票据由原电脑轮询续期，20 秒无更新显示 `offline`。提交后依次为 `queued`、`checking` 和 `stopping`。提交后 20 秒仍未通过消费核验会转为 `failed`，消费后 20 秒未确认结果会转为 `unknown`。手机刷新不能续期。
- 原 Bridge 核对签名、授权和本机最新回合，在消费前后分别确认同一回合仍在运行或等待审批。只向该回合调用一次 `turn/interrupt`。断线或回执不明时请核对原会话，禁止自动重发。停止不会撤销已写入的文件，也不保证独立后台进程退出。
- 手机追问仍须用原任务跟踪和终态 `receipt` 确认结束。此时失败记录可带 `followup.stopped=true`。收到 `queued` 或仅消费票据都不能据此开放新的续聊位置。

### 全文搜索与收藏

`GET /api/inbox` 返回 `supports_search=true` 时，手机用 `POST /api/preferences` 提交下表中的操作。查询仅在当前账户已同步的内容中执行，不调用模型，也不主动读取电脑文件。

| action | 参数与结果 |
| --- | --- |
| `find_text` | `query` 去首尾空白后 1–96 字符，按字面匹配，忽略大小写。搜索对话标题、已同步的最终回答和电脑输入、手机追问及补充说明，包含保留期内的归档和有效的历史缓存 |
| `list_favorites` | `query` 可空，按收藏标题、备注或回答内容查找，按收藏时间倒序排列 |
| `add_favorite` | 原回答 UUID v4 `id`、1–80 字符的 `title` 和可选的 `note`（最多 1000 字符）。服务端从仍可见的原文创建副本，不接受调用方传入正文。缺少原文返回 404，重复收藏返回 409 |
| `favorite_detail` | 传 `id`。返回收藏的 `title, note, full_text, truncated, revision, saved_at`、原消息时间与范围。`linked` 表示当前仍能定位原文。返回的 `history` 为真时不应请求附件 |
| `edit_favorite` | 传 `id`、详情中的 `revision`、新 `title` 和 `note`，省略备注将清空。只修改标题和备注 |
| `remove_favorite` | 传 `id` 和详情中的 `revision`，只删除收藏副本。编辑和删除遇到版本冲突均返回 409 |
| `review_favorites` | 传 `device, source, project`，按对话确认时另加 `session`。返回该范围的收藏数 `count` 和整体 `revision` |

两类列表均可指定 `device, source, project, session` 和 `days`（1、7、30）。限定当前对话时传齐范围字段，`device=owner` 的来源必须准确。时间筛选按 Unix 秒滚动计算，标题使用对话活动时间，正文使用消息时间，收藏使用收藏时间。`offset` 默认为 0，最大 100000。每页返回 `items` 和 `more`，最多 25 项，下一页将偏移量加上本次条数。

每个命中项含 `id, device, source, project, session, created_at, title, kind, preview, target`。`kind` 可为 `title`、`answer`、`desktop`、`phone` 或 `favorite`。标题打开对话，回答与电脑输入用消息 `id` 定位。手机输入还要按 `target` 找到对应的追问或补充说明。预览按纯文本显示。聊天中的已收藏消息带 `favorite=true`，首屏响应可带本对话的 `favorite_ids`，以便更新已加载的旧页。

**收藏在同一账户内跨设备共享，独立于原文保留期。** 已截断的回答仅保存同步部分，图片和 PDF 只保留原引用。清理历史或删除单轮消息不会移除收藏。删除项目、删除对话或清空对话时，默认保留收藏。若用户明确勾选一并删除，将 `review_favorites` 的范围版本作为 `favorite_revision` 附加到 `delete_project` 或 `erase`（仅 `mode=delete`、`mode=all`），仍须按原规则提交删除操作自己的 `revision`。收藏范围发生变化时返回 409 并回滚整次删除。

### Edge 推送与订阅核对

`GET /api/inbox` 返回 `supports_push_devices=true` 时，`POST /api/subscribe` 可额外携带 `platform`。可选值为 `iPhone`、`iPad`、`Windows`、`macOS`、`Linux`、`Android`、`浏览器`，默认使用 `浏览器`。保留浏览器原始 `endpoint` 和 `keys.auth`、`keys.p256dh`。新增支持 Edge 生成的单级子域 `https://<节点>.notify.windows.com/…`，服务端仍校验完整主机与密钥，不跟随重定向。

手机向 `POST /api/preferences` 提交 `{"action":"push_devices"}` 获取同账户的 `devices`。核对本机时同时传本机 `endpoint`、`keys` 和 `platform`。仅当前凭据、端点及密钥都对应已登记订阅时，顶层 `registered` 才为真。端点匹配而密钥过期时，设备仍可显示 `current=true`，请以 `registered` 判断是否需要修复。列表不返回任何订阅地址或密钥。

每条记录含 `current, name, platform, provider, focus, last_at, status, category`。服务商可显示 `Microsoft WNS`、`Apple`、`Google FCM`、`Mozilla` 或 `Web Push`。最近投递状态包括 `unknown`、`accepted`（200、201、202）、`auth`（401、403）、`limited`（429）和 `failed`。**accepted 仅表示推送服务已接收**。还需在真实设备上核对系统横幅。推送服务返回 404 或 410 时，服务端移除对应的失效订阅。测试仍向 `POST /api/test-push` 仅提交本机 `endpoint`，失效返回 404，其他投递失败返回 502。

## v0.10.0 推送补偿与设备回执

### 按设备投递

每条符合推送偏好的通知与所选订阅的投递记录在同一事务内保存。云端最多同时向 6 个订阅发送，按设备续投，服务重启后恢复未完成记录。投递有效期取消息的 `ttl_seconds` 和 300 秒中的较小值。真实审批还需原会话仍在等待，单次推送有效期最多 30 秒。每次发送前重新核对当前订阅、权限、预览模式、免打扰、已处理状态及设备规则。更换密钥、取消订阅或删除原消息会清理相应记录。

网络失败、HTTP 408、429 或 5xx 会按间隔逐步延长并加入随机延迟，429 和 503 还会遵守服务商的 `Retry-After`。401、403 不重试，404、410 移除失效订阅。重交已入箱的消息不会新建第二条记录。网络中断或发送后尚未保存响应时可能再次投递同一编号，网页仍须按消息编号去重。

`POST /api/preferences` 的 `push_devices` 响应在 `devices[]` 中增加 `recent`，按入队顺序倒序返回每个订阅最近 5 条。记录不包含正文、订阅地址、密钥或审批内容。超过 24 小时的记录在启动或下次小时清理时删除。

| 字段 | 含义 |
| --- | --- |
| `id`、`category` | 原消息编号与类别 |
| `queued_at`、`attempts` | 入队时间与已完成的尝试次数 |
| `last_at`、`retry_at` | 上次尝试时间、计划下次尝试时间，无相应时间则为空 |
| `status` | `pending` 等待首次投递、`retry` 等待重试、`accepted` 服务商接收、`auth` 鉴权失败、`limited` 限流、`failed` 发送失败、`expired` 超时、`suppressed` 跳过 |
| `received_at`、`clicked_at` | 浏览器上报处理或点击的首次回执时间，缺少回执时为空 |

登录页完成身份核对后，当前设备可向 `POST /api/preferences` 提交 `action="push_receipt"`、`id`、本机 `endpoint` 和 `state`（`received` 或 `clicked`）。仅接受本账号、本手机凭据对应订阅的记录。重复回执保留首次时间。回执不会自动标为已读或确认审批。浏览器没有可用的登录页面时可能无法上报。系统是否显示横幅须另行验证。

### 电脑端通知补交

普通桌面 Stop 在网络异常、408、429 或 5xx 时以原编号暂存，最多 16 条，有效期 10 分钟。运行中的 Bridge 每 6 秒检查一次，下一次及时完成的 Stop 也可触发一次补交。重新核验账号、项目和云端策略后才发送。无项目授权时仅保留固定提醒所需的编号。该机制不会补发命令、审批、用户输入或模型执行请求。已开始新回合时，旧回合尚未发出的提醒可能被丢弃，以免覆盖新对话的续聊位置。

# AgentNote

从 iPhone 阅读 Codex 这一轮的完整答复，继续原会话，或只接收简短提醒。AgentNote 由你自己托管。几个人可以共用一台服务器，每人都有独立的收件箱、设备和推送设置。

## v0.7.2 一条命令启动项目

已安装客户端、配对并配置 Hook 的用户，先[更新云端和电脑端](docs/upgrade.md)。从旧版升级后，第一次在项目根目录执行 `"$HOME/.local/bin/agentnote-client" start`。之后进入项目目录运行 `anc` 即可。它会检查本机 Codex daemon，启动或复用后台 Bridge，打开当前目录的 Codex。

- 新目录核对路径和权限后输入 `y`，开启全文、输入同步、按需读取历史、手机追问和追加。手机继承原会话权限。电脑上已有的项目保留原权限和验证码。若只希望开启部分功能，请使用[分项授权](docs/mobile-client.md#2-选择授权方式)。
- 运行中显示本轮时长，等待审批和失联时分别显示等待时间和上次更新时间。手机本地计时。Bridge 重启后会核对原回合，避免重复提交。支持并行处理不同对话中的手机追问。

## v0.7 对话历史与存储管理

v0.7.1 修复了旧通知导致的历史同步失败，保留 v0.7.0 的公式排版和运行中输入同步。已有 v0.7.0 和 v0.6.x 安装可[直接升级](docs/upgrade.md)，先更新云端，再更新运行 Codex 的电脑。

- 在电脑[按项目开启历史读取](docs/mobile-client.md#按需同步电脑历史)，保持 Bridge 在线。打开手机项目，点「查找电脑端对话」，按 Codex 标题搜索。无标题时可按需查看首条提问开头，选定会话后才同步问答。已有对话也能直接从「⋯」选择同步范围。
- 默认取最近 10 轮的最终回答，可另选 30 轮、100 轮、全部或指定日期。若要读取历史输入，还需电脑授权输入、手机项目开启并在本次请求中勾选。导入的记录只供阅读，云端缓存 24 小时。
- 在「设置 → 存储空间」按设备、项目、对话查看文本占用。在「管理云端记录」中可选择删除、清理历史缓存或清空本对话。清理不改动电脑原件。电脑仍能读取原记录时，可再次手动同步。

## 手机端对话目录

从「对话」页依次选择 **设备 → 项目 → 对话**。点右侧的「⋯」可以给对话改名，也能将常用项目或对话置顶到首页。「最近对话」显示本轮进度，可直接进入聊天。查看普通通知、回复待确认的问题或管理归档时，切到「收件箱」。

<p align="center">
  <img src="docs/images/directory.png" width="265" alt="选择发送设备或打开最近对话">
  &nbsp;&nbsp;
  <img src="docs/images/chat.png" width="265" alt="在同一对话阅读表格、追问和代码">
</p>

手机追问、补充说明和 Codex 最终回答会按时间排列。对话页直接显示已同步的正文，支持标题、列表、引用、表格、代码和数学公式。手动授权时电脑端 Prompt 默认关闭，可[按项目授权](docs/mobile-client.md)后在手机暂停或恢复。双端更新至 v0.7 后，已授权的项目在提交时就能同步本轮输入，回答完成后自动配对，不会自动回传旧记录或工具日志。[查看手机端使用方法](docs/iphone.md)

## 适合怎样的使用场景

- 在办公室或实验室的机器上运行 Codex CLI，离开电脑后仍能收到通知。运行 Codex 的机器只需能向外发起 HTTPS 连接。
- 需要选择下一步时，让 Codex 发出带选项的问题。手机上线后回复，仍在等待的 Codex 可继续工作。
- 在手机上决定哪些消息推送、静默入箱或关闭。支持定时免打扰、临时暂停和合并重复提醒。
- 在手机上按项目筛选、归档、查看同一会话的多轮回复。每个账户最多五个推送订阅，消息默认保留七天，可选一天或三十天。

## 按项目选择手机续聊权限

1. 在电脑上[授权项目目录](docs/mobile-client.md)。未授权的目录仍只发简短提醒。你可以只同步全文，也可以开启追问。**手动开启追问默认只读**，已有项目升级后保留原设置。
2. 想在手机上接着改文件或运行命令时，在这个项目目录运行 `mobile permissions inherit`。原会话的沙箱、联网和审批设置继续生效。其他目录不受影响。
3. 保持电脑上的原 Codex 会话与桥接程序运行。在 iPhone 上打开对话，直接在底部输入。首次使用继承权限时，在手机上验证项目。保持登录并保存验证后，后续回复无需反复切换权限。
4. 在「设置 → 会话与隐私」管理手机续聊开关。将「回合结束」设为推送可收到锁屏提醒，保留静默也能在收件箱阅读。

**审批仍由原会话处理。** 继承权限可能允许无需确认的写入、联网或命令执行。需要人工审批时请回到电脑。追问可能产生模型费用，服务器管理员能读取同步内容。启用前请核对[信任范围与撤销方式](SECURITY.md)。

## 已经安装过 AgentNote？

使用新版手机端前，请[先升级云端，再更新运行 Codex 的客户端](docs/upgrade.md)，然后重新打开手机应用。无需重新配对。已用 v0.4.1 验证过的控制套接字设置可继续使用。

从 v0.3 升级时，原离线服务器和学校客户端可以保留现有运行时及密钥。先在云端预检，再迁移客户端。已经迁移的用户可用 `sudo /usr/local/bin/agentnote status` 和 `~/.local/bin/agentnote-client status` 分别检查稳定版。更新需要手动确认。

一台公网服务器可以承载独立的收件箱。需要和同学分别收发消息时，请先看[共享服务器与隐私隔离](docs/sharing.md)。

## 先在电脑上试一遍

在 Linux 或 macOS 上准备 Python 3.11 或 3.12，已有源码时直接在项目根目录从第三行开始。以下演示无需公网服务器、Codex 账号或 iPhone。

```bash
git clone --branch stable https://github.com/Witiy/AgentNote.git
cd AgentNote
python3 -m venv .venv
.venv/bin/python -m pip install -r server/requirements.txt -r client/requirements.txt
.venv/bin/python -IB demo.py
```

打开终端打印的本机地址，用临时手机令牌登录。打开「报告格式」并确认回复，回到终端应看到 **MCP 已收到回复**。按 Ctrl+C 结束并清理临时数据。该演示仅在本机提供网页，锁屏推送需完成下方 HTTPS 部署。

## 正式部署

以下三步分别在不同设备上完成。安装所需的源码都在本仓库里。初次部署无需旧版本、个人配置包或历史补丁。

| 顺序 | 在哪里做 | 操作与验收 |
| --- | --- | --- |
| 1 | [公网 Linux 服务器](docs/deploy.md) | 准备 Caddy 和独立域名或固定公网 IPv4。运行首次安装，保存两把令牌。外网访问 `/healthz` 成功，未登录收件箱返回 401 |
| 2 | [iPhone](docs/iphone.md) | iOS 16.4+，Safari 添加到主屏幕，从图标打开。用 `an_phone_` 令牌登录，订阅本机推送，测试锁屏提醒 |
| 3 | [运行 Codex 的机器](docs/codex.md) | 用 `an_agent_` 令牌配置并注册 MCP，发出真实问题，验证手机回复。按需启用提醒和电脑输入 Hook |

推荐使用 Debian 12 或 Ubuntu 24.04 的独立 systemd 环境。默认 TCP 8443 提供 HTTPS，TCP 80 用于申请和续签证书。可选择标准 HTTPS 端口 443。后端 8765 始终只监听本机。已有同名服务的主机请先阅读[维护和升级说明](docs/upgrade.md)，不要在原安装上重复初始化。

### 第一个 Codex 测试

将下面这段文字发给已接入的 Codex。

> 只调用一次 agentnote.ask，问我“接下来先看什么？”，提供“报告”和“图表”两个选项。如果状态是 pending，用原 question_id 调用 wait_for_reply，最多等两分钟。只显示实际回复。若返回 suppressed 或 expired 就停止等待。不要执行任何操作。

锁屏上会出现通用提示。打开手机收件箱，回复「图表」。看到终端显示同一答案，即完成双向验证。

## 通知行为

| 类别 | 默认科研模式 | 谁触发 |
| --- | --- | --- |
| 回合结束 | 静默入箱 | 可选 Stop Hook，只代表一轮回复结束 |
| 权限申请 | 推送 | 可选 PermissionRequest Hook，只提醒回到终端 |
| 主动提问 | 推送 | MCP `ask` |
| 普通通知 | 静默入箱 | MCP `notify` |
| 中间进度 | 关闭 | MCP `notify` 指定 `category="progress"` |
| 异常与错误 | 推送 | MCP `notify` 指定 `category="error"` |

分类规则保存在服务器上，同一账户的订阅设备共用。「静默」只入箱。「关闭」丢弃新消息，已发出的问题仍可回复。关掉全局推送不会重新启用已经关闭的类别。未授权项目的 Hook 仍会发送简短事件到服务器，若想停止它联网，请在 Codex 的 `/hooks` 中停用。

## 主动提问的工作原理

```mermaid
sequenceDiagram
    participant C as Codex CLI
    participant M as 本机 MCP
    participant S as 自托管服务
    participant P as iPhone
    C->>M: ask
    M->>S: HTTPS 提交问题
    S-->>M: 问题编号
    opt 类别允许推送且已订阅
        S-->>P: 通过 Web Push 提醒
    end
    P->>S: 登录后查看并回复
    M->>S: 按原编号查询
    S-->>M: 回复内容
    M-->>C: answered
```

正文和回复保存在你的 SQLite 数据库内。锁屏提醒通过浏览器厂商的推送服务送达。服务端能读取消息内容，因此请只发送适合存放在该服务器上的信息。详见[安全和数据边界](SECURITY.md)。

## 项目导航

| 目录 | 内容 |
| --- | --- |
| [server/](server/) | FastAPI 路由、角色鉴权、SQLite、通知规则和 Web Push |
| [web/](web/) | 无构建步骤的 PWA、Service Worker、手机通知设置 |
| [client/](client/) | MCP、Hook、项目授权和手机续聊桥接程序 |
| [deploy/](deploy/) | 首次安装、版本管理、备份与回退、Caddy 和 systemd 模板 |
| [tests/](tests/) | 自动化测试、浏览器交互和本地 HTTPS 测试 |

[开发与测试](CONTRIBUTING.md) · [HTTP 和 MCP 接口](docs/api.md) · [安全说明](SECURITY.md) · [版本记录](CHANGELOG.md)

## 许可证

[MIT License](LICENSE) · Copyright © 2026 Witiy and AgentNote contributors

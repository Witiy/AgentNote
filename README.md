# AgentNote

从 iPhone 阅读 Codex 这一轮的完整答复，继续原会话，或只接收简短提醒。AgentNote 由你自己托管。几个人可以共用一台服务器，每人都有独立的收件箱、设备和推送设置。

<p align="center">
  <img src="docs/images/inbox.png" width="265" alt="收件箱中选择报告格式，准备回复 Codex">
  &nbsp;&nbsp;
  <img src="docs/images/conversation.png" width="265" alt="在手机上展开 Codex 的完整回答，查看表格和回复入口">
</p>

<p align="center"><em>回复待确认的问题和查看 Codex 全文 · 移动浏览器演示数据</em></p>

## 适合怎样的使用场景

- 在办公室或实验室的机器上运行 Codex CLI，离开电脑后仍能收到通知。运行 Codex 的机器只需能向外发起 HTTPS 连接。
- 需要选择下一步时，让 Codex 发出带选项的问题。手机上线后回复，仍在等待的 Codex 可继续工作。
- 在手机上决定哪些消息推送、静默入箱或关闭。支持定时免打扰、临时暂停和合并重复提醒。
- 在手机上按项目筛选、归档、查看同一会话的多轮回复。每个账户最多五个推送订阅，消息默认保留七天，可选一天或三十天。

## v0.4 手机续聊

1. 在运行 Codex 的机器上[授权一个项目目录](docs/mobile-client.md)，选择只同步全文，或同时允许手机追问。默认沿用原先的简短通知，升级不会自动上传回答。
2. 在 iPhone 的「设置 → 会话与隐私」确认偏好。将「回合结束」设为推送即可收到锁屏提醒，保留静默也能在收件箱阅读。点「展开全文」可查看表格、复制代码和正文。
3. 如需追问，保持本机桥接程序和原只读会话可用。点最新回复下的「回复」，手机会显示是否已领取、开始处理及收到下一轮回答。可选的「补充说明」仅针对本机桥接程序发起的当前轮次。

**权限申请只提醒。** 仍需回到原客户端审批。手机追问会作为新提示提交给已授权的 Codex 会话，可能产生模型费用。只读沙箱不能限制所有外部工具，请先核对所在目录、MCP 和 Hook。只在接受服务器管理员能读取已同步内容时使用。

## 已经安装过 AgentNote？

**v0.4.1 修复 Codex 控制套接字链接兼容性**。已有 v0.4.0 服务端的用户只需更新运行 Codex 的客户端。详见[升级与回退](docs/upgrade.md)。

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
| 3 | [运行 Codex 的机器](docs/codex.md) | 用 `an_agent_` 令牌配置并注册 MCP，发出真实问题，验证手机回复。按需启用两个 Hook |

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

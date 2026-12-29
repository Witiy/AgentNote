# AgentNote

让运行中的 Codex 在需要你时给 iPhone 发消息。手机上可以选择选项或直接输入回复，Codex 通过同一个问题编号取回答案。你可以在自己的 Linux 服务器上托管整个收件箱。

<p align="center">
  <img src="docs/images/inbox.png" width="265" alt="收件箱中选择报告格式，准备回复 Codex">
  &nbsp;&nbsp;
  <img src="docs/images/settings.png" width="265" alt="手机通知设置，按六类消息控制提醒">
</p>

<p align="center"><em>收件箱和通知设置 · 移动浏览器演示数据</em></p>

## 适合怎样的使用场景

- 在办公室或实验室的机器上运行 Codex CLI，离开电脑后仍能收到通知。运行 Codex 的机器只需能向外发起 HTTPS 连接。
- 需要选择下一步时，让 Codex 发出带选项的问题。手机上线后回复，仍在等待的 Codex 可继续工作。
- 在手机上决定哪些消息推送、静默入箱或关闭。支持定时免打扰、临时暂停和合并重复提醒。
- 一套实例对应一个人、一个收件箱。支持最多五个订阅设备。消息保留约七天。默认中文界面，免打扰按北京时间计算。

**权限申请只提醒。** 在原 Codex 客户端完成审批。AgentNote 不提供远程终端，不执行手机回复，也不会唤醒已经退出的 Codex 会话。

## 已经安装过 AgentNote？

**v0.3.0** 提供[旧版迁移、更新与回退](docs/upgrade.md)。原离线服务器和学校客户端可以保留现有运行时及密钥。先在云端预检，再迁移客户端。已经迁移的用户可用 `sudo /usr/local/bin/agentnote status` 和 `~/.local/bin/agentnote-client status` 分别检查稳定版。更新需要手动确认。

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

分类规则保存在服务器上，所有订阅设备共用。「静默」只入箱。「关闭」丢弃新消息，已发出的问题仍可回复。关掉全局推送不会重新启用已经关闭的类别。Hook 仍会发送简短事件到服务器，若想停止它联网，请在 Codex 的 `/hooks` 中停用。

## 工作原理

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
| [client/](client/) | MCP stdio 服务、Hook、配置和注册命令 |
| [deploy/](deploy/) | 首次安装、版本管理、备份与回退、Caddy 和 systemd 模板 |
| [tests/](tests/) | 自动化测试、浏览器交互和本地 HTTPS 测试 |

[开发与测试](CONTRIBUTING.md) · [HTTP 和 MCP 接口](docs/api.md) · [安全说明](SECURITY.md) · [版本记录](CHANGELOG.md)

## 许可证

[MIT License](LICENSE) · Copyright © 2026 Witiy and AgentNote contributors

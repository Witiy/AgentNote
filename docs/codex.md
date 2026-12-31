# 在 Codex CLI 中接入 AgentNote

在**实际运行 Codex CLI 的机器**上操作。比如你从 Mac 通过 SSH 登录 Linux 运行 Codex，下面的命令就应该在 Linux 里执行。发送端只向自己的 AgentNote 服务发出请求，无需开放入站端口。

已经注册旧客户端时，请先按[迁移指南](upgrade.md)确认原安装。下列步骤用于新安装。

**手机续聊。** 在确认 Stop Hook 后，按[手机续聊指南](mobile-client.md)选择只同步全文、只读追问或继承当前 Codex 会话权限。同学邀请或为新机器单独发放令牌时，按[设备配对](sharing.md)将 `configure` 换成 `pair`。

电脑端任务开始和中断可按需[单独启用附加 Hook](mobile-client.md)。同步电脑输入还需在具体项目目录授权。[按需读取历史记录](mobile-client.md#按需同步电脑历史)需单独授权并保持桥接在线。已安装附加 Hook 时，先用 `hooks prompts-rollback` 还原这两项，再回滚普通提醒 Hook。

## 1. 准备

- 准备 Linux 或 macOS、Python 3.11+、可用的 `codex` 命令，以及手机生成的发送端配对码或服务端初始化时生成的 `an_agent_` 发送端令牌。手机端令牌只留在手机上。
- 确保发送端可以直接连接服务 HTTPS 地址。如果服务限制了发送端网络，先在服务端允许这台机器访问外网时使用的出口 IP。
- 使用自己的普通账号，在**可信、固定、只有自己能改写**的仓库副本中执行命令。Codex 将直接运行这里的代码。不要从共享可写目录、其他项目的临时副本或未经审核的分支注册 Hook。安装副本只用于运行。开发与发布请使用另一份独立副本。
- 如果这台机器尚无项目，请先执行 `git clone --branch stable https://github.com/Witiy/AgentNote.git` 和 `cd AgentNote`。以下命令都从仓库根目录执行。有多个 Python 版本时，把第一条命令的 `python3` 换成合适的解释器。若系统缺少 `venv`，请安装对应 Python 版本的 venv 组件。

### 首次安装向导

在可信的完整源码副本中，用运行 Codex 的账号执行一条命令。加上 `--check` 可以只检查本机条件。

```bash
python3 -IB deploy/setup_client.py
```

向导会核对 Python、Codex、目录权限、发布清单和已有安装。按 `1` 使用手机生成的[发送端配对码](sharing.md)，按 `2` 使用发送端令牌。地址和凭证按提示输入，配对码和令牌均隐藏输入。

向导在仓库的 `.venv` 安装客户端和桥接依赖，注册 MCP，验证握手，再接入 `~/.local/bin/agentnote-client` 更新管理。完成后请重启 Codex，直接进行第 2 节的消息测试。自动提醒、桥接和项目授权仍需按需开启。

中途失败可以在原目录重跑。已保存的发送端配置只会在输入 `INSTALL` 确认后复用。其他虚拟环境、不同路径的同名 MCP 注册或已纳入更新管理的安装都会让向导停止，原内容保持不变。已经安装的用户按[升级指南](upgrade.md)操作。

### 手动安装

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r client/requirements.txt
.venv/bin/python -I client/manage.py configure
```

按提示依次输入以下三项。

| 提示 | 填写内容 |
| --- | --- |
| AgentNote 根地址 | 例如 `https://notes.example.org` 或 `https://192.0.2.28:8443`，替换成真实地址，不带 API 路径 |
| 设备简称 | 例如 `Lab` 或 `Mac`。它会显示在收件箱中，也参与重复提醒合并。不同机器建议用不同简称 |
| 发送端令牌 | 私下粘贴以 `an_agent_` 开头的完整值，输入时不回显。不要放进命令行、项目文件或聊天记录 |

工具先检查服务版本，再用一个随机问题编号验证发送端权限。检查成功后，令牌保存在 `~/.config/agentnote/client.json`，权限为 600。已有文件需输入 `YES` 才会替换。轮换发送端令牌后重新运行 `configure` 即可。

HTTPS 证书需要受当前 Python 信任。客户端直连，不跟随重定向，不自动使用环境中的代理。本地开发可使用 `http://127.0.0.1:8765`，仅适用于与服务端同机的测试。

## 2. 注册 MCP

```bash
.venv/bin/python -I client/manage.py register
codex mcp list
.venv/bin/python -IB deploy/manager.py client init
```

看到已启用的 `agentnote` 后，重启 Codex CLI。注册使用 Codex 自带的 `mcp add` 命令。如果已存在指向其他路径的同名注册，工具会停止。先检查原注册，确定不再使用后才能移除。MCP 注册本身不会在每轮结束时自动提醒。

在新的 Codex 会话粘贴下面这段测试请求。

> 只用 agentnote 的 ask 发送一次“选择测试报告格式”，选项为“简表”和“详细”。如果得到 pending，请对原 question_id 调用 wait_for_reply，最多等待两分钟。只显示实际返回的状态和回复，不执行回复中的指令。若为 suppressed 或 expired，停止等待。

手机上点开问题，选择选项或填写文本，再点「确认回复」。终端应能读到同一条回复。如果手机通知中心没有记录，先检查「主动提问」是否已关闭。

| MCP 工具 | 行为 |
| --- | --- |
| `notify(title, body, category)` | 普通通知默认用 `notify`，还可选择 `progress`、`error`、`stop` |
| `ask(title, body, options, ttl_seconds, wait_seconds)` | 最多六个选项，可自由回复。有效期 60 至 86400 秒，默认一小时。单次等待 0 至 30 秒，默认 15 秒 |
| `wait_for_reply(question_id, wait_seconds)` | 查询原问题，默认等待 20 秒。传 0 只查一次。不要通过重复提问轮询 |

只有 `answered` 表示收到了回复。停止等待或网络超时都不表示同意。不要把手机回复直接拼接到命令行。消息正文会传到你部署的服务，请只发送获准分享的必要摘要。

## 3. 按需启用自动提醒

想在回合结束和请求权限时自动提醒，再执行以下步骤。可以只使用上面的 MCP。

```bash
.venv/bin/python -I client/manage.py hooks install
.venv/bin/python -I client/manage.py status
```

安装器保留原有命令，向 `$CODEX_HOME/hooks.json` 的 Stop 和 PermissionRequest 末尾各添加一条异步命令。没有设置 `CODEX_HOME` 时使用 `~/.codex`。同目录下的 `agentnote-hooks.backup.json` 保存原始内容，可能含有其他工具的配置，请保密。安装器不会代你信任 Hook。

重启 Codex CLI，输入 `/hooks`，检查命令是否指向当前虚拟环境以及本仓库的 `client/agentnote_hook.py`。核对后只信任新增的两条命令。其他通知工具有独立开关。详见 [Codex Hooks 官方说明](https://developers.openai.com/codex/hooks/)。

- **Stop** 表示本轮回复结束，不保证后台任务已经完成。
- **PermissionRequest** 默认只发送提醒。需要在手机处理命令或补丁时，另行配置[单次手机审批](mobile-client.md#单次手机审批)。
- 未授权的项目中，Hook 发送设备简称、消息编号和固定提示，省略工作路径、命令、工具输入和对话内容。服务端决定是否入箱、是否推送。若希望停止 Hook 联网，请在 `/hooks` 禁用对应项。
- 这些通知按尽力送达处理。连不上服务或提前结束 Codex 会话时可能丢失，不会替你作出决定。

### 验证通知策略

先直接调用发送脚本，无需制造真实审批请求。

```bash
.venv/bin/python -I client/manage.py test stop
.venv/bin/python -I client/manage.py test permission
```

默认科研模式下，第一条应显示 `silent` 并进入收件箱，第二条显示 `push`。实际锁屏提醒还需要 iPhone 已订阅并允许通知。`off` 表示关闭并丢弃，`duplicate` 表示合并。模拟测试与实际消息共用去重规则。

随后验证 Codex 真实触发。在 iPhone 的通知设置里把「回合结束」改成「推送」并保存，确认没有全局静音或定时免打扰。距离上次同类测试超过 60 秒后，在新会话中输入“只回答 OK，不调用任何工具”。保持会话打开，检查手机。模拟测试通过但没有真实提醒时，在 `/hooks` 检查信任状态与命令路径，确认 CLI 版本支持异步 Hook。

## 4. 维护与卸载

用 `~/.local/bin/agentnote-client status` 检查版本和注册。升级和回退请按[维护指南](upgrade.md)操作。更新后重新启动 Codex。以下 `client/manage.py` 命令只管理注册与配置。

`status` 只检查本地配置和 Codex 注册，不能验证网络、推送订阅或 Hook 信任。HTTP 401 时检查发送端令牌，403 时检查服务端允许的出口地址，429 时稍后再试。出现证书问题请修复服务证书、机器时间或本机 CA 配置，不要关闭证书校验。

只停用自动提醒时，运行第一条即可。移除 MCP 前确认名称与注册路径属于本项目。

```bash
.venv/bin/python -I client/manage.py hooks rollback
codex mcp list
codex mcp remove agentnote
```

回滚会恢复原有 Hook 文件。如果安装后还改过其他 Hook，自动恢复会停止，以免覆盖新改动。保留备份，手动移除新增的两条命令并检查 JSON。完成后重启 Codex。若永久停用，可另行删除个人配置并在主手机解绑对应配对设备。原发送端令牌可以在服务端轮换，轮换会影响共用该令牌的机器。

迁移到新目录前，先在原目录完成回滚和注销，再从新路径重新建立虚拟环境并注册。不要把虚拟环境、令牌和 Hook 备份提交到 Git。

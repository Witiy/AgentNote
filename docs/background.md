# 在电脑上常驻 Bridge

从 v0.9.1 开始，可以让 Bridge 在后台为本机已授权的多个项目服务，无需为每个项目保持一个 Codex 窗口。先按[升级指南](upgrade.md)升级两端，并确保电脑在线、Codex 已登录、AgentNote 已配对。在科研集群上，请用运行 Codex 的普通账号，在原节点执行下列操作。

## 只启动后台桥接

在任意目录执行以下命令。重复执行会复用当前版本的桥接，不会打开项目、启动模型或变更授权。

```bash
~/.local/bin/agentnote-client bridge --start
~/.local/bin/agentnote-client bridge --status
~/.local/bin/agentnote-client bridge --check
```

- `--start` 核对本机 Codex daemon 和云端连接。仅在本机控制入口缺失或拒绝连接时尝试启动 daemon。连接恢复后重新握手。路径、归属、权限或协议检查失败时直接停止。
- `--status` 检查桥接进程并显示本机节点代号。可与手机上的节点代号对照。代号由节点名和 Codex 配置目录计算，改变节点或 `CODEX_HOME` 可能改变代号。
- `--check` 核对 daemon、云端版本和发送端鉴权，不启动 daemon、不领取请求。电脑能连接云端并不代表所有原会话都可继续。
- 若 daemon 后来退出，Bridge 在处理已核验的请求时按需尝试启动，多条请求共享启动检查。一次启动失败后等待 30 秒才再次尝试。不会自动重发提交状态未确认的问题。

原项目仍须开启追问。已卸载原会话的恢复需要单独的[本机项目授权](mobile-client.md)，同步的只读历史不会因此变成可执行的对话。新建也有独立开关。若要求人工审批，可用[单次手机审批](mobile-client.md#单次手机审批)处理有审批卡的操作，其余请在原电脑核对。用 `anc` 进入项目时可复用已在运行的 Bridge。

手动后台进程与当前终端分离，进程异常退出、节点重启或集群清理任务后需要再次运行 `bridge --start`。若希望系统监督进程，可使用下节的可选服务。

## 可选的 Linux 用户服务

仅适用于允许常驻进程、能使用 `systemctl --user` 并采用默认 `~/.config` 的 Linux 普通账号。安装服务前先等任务、同步和文件传输结束。前台桥接在原终端按 Ctrl+C 退出，已有后台桥接按下列命令停止，确认「桥接未运行」后再安装。

```bash
~/.local/bin/agentnote-client bridge --stop
~/.local/bin/agentnote-client bridge --status
```

```bash
~/.local/bin/agentnote-client bridge --install-service
~/.local/bin/agentnote-client bridge --status
systemctl --user status agentnote-bridge.service
```

安装命令写入本账号的 `~/.config/systemd/user/agentnote-bridge.service` 并立即启用。只保存启动程序、Codex 配置目录、节点代号和必要的命令搜索路径，不复制当前终端的令牌或代理变量。服务使用用户管理器提供的运行环境。命令行能访问的临时代理、挂载或计算资源可能无法在用户服务中使用。必要时使用已有的作业环境和手动桥接。

用户管理器启动时会自动运行服务。桥接异常退出后约 30 秒重启。是否能在开机后登录前、退出最后一个终端后或作业结束后继续运行取决于服务器策略。AgentNote 不修改系统级服务、登录策略或集群调度设置。

共享家目录时，仅安装时的节点和 Codex 目录组合会运行该服务。已有另一节点的 Bridge 占用共享配置时，不再启动第二份。若需要迁移，先在原节点停用并移除服务，再到目标节点重新安装，核对项目授权和节点代号。切勿删除锁文件或放宽套接字权限。

## 暂停、升级和移除

- 暂停时执行 `~/.local/bin/agentnote-client bridge --stop`，再用 `bridge --status` 核对。已安装的用户服务保留下一次自动启动设置。恢复时执行 `bridge --start`。停止 Bridge 会暂停跟踪，不会向 Codex 发送取消任务的指令。
- 更新时先停止 Bridge，按[升级指南](upgrade.md)检查两端版本并完成更新，再执行 `bridge --start`。若要回退到 v0.9.0 或更早版本、迁移 Python 环境或更换 Codex 路径，请先移除服务。
- 移除只停用和删除当前节点由 AgentNote 创建的用户服务，不清除客户端配置、会话、配对或授权。服务文件已修改或存在其他附加配置时，先核对现有配置，程序不会直接覆盖。

```bash
~/.local/bin/agentnote-client bridge --remove-service
```

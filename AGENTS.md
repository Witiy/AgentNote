# AgentNote 开发指南

这里是 [Witiy/AgentNote](https://github.com/Witiy/AgentNote) 的开发入口。AgentNote 把电脑上的 Codex 消息送到手机，并让用户在授权范围内继续原对话。仓库公开，示例、日志和预览都使用虚构数据。

## 接手一个任务

1. 在开发副本根目录运行 `git status -sb`、`git log -1 --oneline` 和 `cat VERSION`。核对目标分支、未提交改动和远端进度，保留用户已有的工作。在线安装目录和开发副本分开。
2. 先读 [架构与数据流](ARCHITECTURE.md) 中相关路径，再对照 [路线图](ROADMAP.md)、[版本记录](CHANGELOG.md) 和当前代码。路线图里的候选方案等待产品决策。用户只要分析、计划或预览时，按该范围交付。
3. 从现象出发，找到对应测试。修复缺陷时优先构造可重复的失败场景，验证补丁后再跑相关回归。跨端改动同时检查旧客户端、旧数据和升级顺序。
4. 用中文说明结果，列出实际执行的检查、跳过项和未验证的环境。交接时写清分支、提交、是否发布及下一步。产品操作看 [README](README.md)，开发和发布细节看 [CONTRIBUTING](CONTRIBUTING.md)。

## 按改动选择入口

下表中的测试文件位于 [tests/](tests/)。

| 改动 | 先读 | 优先运行 |
| --- | --- | --- |
| Codex 启动、授权和本机套接字 | [manage.py](client/manage.py)、[agentnote_common.py](client/agentnote_common.py) | `test_launcher.py`、`test_daemon_socket.py`、`test_mobile_client.py` |
| MCP 提问、Hook、输入和最终回答 | [MCP](client/agentnote_mcp.py)、[Hook](client/agentnote_hook.py)、[API](server/app.py) | `test_client.py`、`test_server.py`、`demo.py --check`（仓库根目录） |
| 交互授权与新建对话 | [本机授权](client/agentnote_common.py)、[Bridge](client/manage.py)、[云端队列](server/app.py) | `test_mobile_manage.py`、`test_creation.py`、`test_create_bridge.py`、`workspace_smoke.py` |
| 追问、追加、心跳与断线恢复 | [Bridge](client/manage.py)、[服务端](server/app.py) | `test_bridge_tracking.py`、`test_mobile_client.py`、`test_history_recovery.py` |
| 后台服务、恢复和重试 | [后台指南](docs/background.md)、[Bridge](client/manage.py)、[队列](server/app.py) | `test_background.py`、`test_resume_bridge.py`、`test_reply_retry.py`、`workspace_smoke.py` |
| 历史、清理、账号隔离 | [数据层](server/database.py)、[请求模型](server/models.py)、[鉴权](server/access.py) | `test_history*.py`、`test_accounts.py`、`test_conversations.py`、`test_legacy_api.py` |
| 连接导入对话和单次审批 | [本机 Hook](client/agentnote_hook.py)、[Bridge](client/manage.py)、[接口](docs/api.md) | `test_history_connect_client.py`、`test_history_server.py`、`test_approval*.py`、`workspace_smoke.py` |
| 手机界面、公式和推送 | [页面](web/index.html)、[交互](web/app.js)、[样式](web/style.css)、[通知](web/sw.js) | `browser_smoke.py --conversations`，推送另看 [iPhone 指南](docs/iphone.md) |
| 运行过程、图表与项目文件 | [Bridge](client/manage.py)、[Hook](client/agentnote_hook.py)、[接口](docs/api.md)、[阅读界面](web/app.js) | `test_progress.py`、`test_media.py`、`diagram_smoke.py`、`reader_smoke.py` |
| 安装、更新、回退 | [发布清单](deploy/release.py)、[管理器](deploy/manager.py)、[升级指南](docs/upgrade.md) | `test_*update.py`、`test_manager.py`、`test_deploy.py`，代理改动可加 `https_smoke.py` |

## 保持这些行为

- 权限按账号、设备和项目隔离。沿用原项目授权，新能力单独核对授权范围。禁止通过放宽目录、套接字校验或自动提权解决连接问题。
- 新建必须单独按项目授权。不能把手机提交的路径、模型配置或原会话编号传给 Codex。新建丢失回执时只查状态。追问只进原会话。断线恢复、历史同步和找回答复不能重发问题。历史只读，显式连接需单独核对原会话。审批仅限已验证的单次决定。持久化命令前缀另需本机 F 授权、Codex 提供的原始规则和用户单独确认。迟到的事件不能覆盖新的续聊位置。保留去重、撤权、删除和并发测试。
- 遵循 [安全说明](SECURITY.md)。不提交真实主机信息、令牌、配对码、订阅端点、消息正文或生产数据库。服务端测试使用独立的 `AGENTNOTE_HOME`。手动测试客户端另设临时 `HOME` 和 `CODEX_HOME`，避免读写真实授权与会话。
- 表结构变更提供幂等迁移、旧库测试与回退说明。保留单进程部署约束，原因见架构文档。
- 前端无需打包。保留 `web/app.js` 尾部的 KaTeX 和 `server/app.py` 尾部的 PDF.js 生成区及许可，避免整文件格式化。保持本地渲染和 CSP。排查源码可用 `rg --max-columns 200`。

## 本地验证

在仓库根目录使用 Python 3.11 或 3.12、Node.js 和 Bash。已有隔离开发环境时可直接沿用。下面以历史模块为例演示专项测试。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pip check
python -IB -m unittest discover -s tests -p 'test_history*.py' -v
```

功能改动按 [GitHub Checks](.github/workflows/ci.yml) 做回归。涉及发布载荷时先按下节刷新清单。

```bash
ruff check .
ruff format --check .
bash -n deploy/install.sh
node --check web/app.js
node --check web/sw.js
python -IB -m unittest discover -s tests -v
python -IB demo.py --check
python -IB deploy/release.py check
```

手机改动还要检查窄屏、长内容、加载失败和恢复路径。有预览需求时提供使用演示数据的手机尺寸截图。`--screenshots` 会改写文档图片，注意检查差异。

```bash
python -m pip install playwright
python -m playwright install chromium
python -IB tests/login_smoke.py
python -IB tests/browser_smoke.py --conversations
python -IB tests/workspace_smoke.py
python -IB tests/diagram_smoke.py
python -IB tests/reader_smoke.py
# 使用临时数据、浏览器和本地中转验证项目文件
python -IB tests/files_ui_smoke.py
python -IB tests/turn_files_smoke.py
python -IB tests/file_transport_smoke.py --large

# 弱网附件专项
python -IB tests/reader_smoke.py --slow
```

CI 在 Python 3.12 上跑 Chromium。模拟推送无法验证真机订阅、锁屏通知、点击唤起和 iOS 前后台切换。单独标明真机验证情况。

## 提交和发布

- **仅改文档**时核对路径、命令、链接和 `python -IB deploy/release.py check`，无需升版本或重建清单。提交前检查 `git diff --check`、`git diff --cached --check` 和暂存内容。
- **修改程序**时同步相关测试、[API](docs/api.md) 和使用指南。变更数据边界时更新安全说明。改动 `PAYLOAD` 中的文件后运行 `python -IB deploy/release.py build`，提交 `RELEASE.json` 并验证。新增文件或依赖须评估旧更新器能否安装和回退。
- **准备版本**时使用递增的三段版本号，核对 `VERSION`、客户端上报版本、前端静态资源版本、兼容检查和 `CHANGELOG.md`，最后生成清单。发布过的版本号不可复用。
- **推送与发布分开处理**。按当前任务授权执行。仅授权本地或预览时不推送。仅授权推送 `main` 时停在该分支。已授权发布时，确认同一提交的两项 GitHub Checks 全部通过，再按贡献指南快进 `stable`，复核两端提交和版本。禁止强推。用户安装通过 `stable` 检测更新。
- 组件职责、数据约束改变时更新 [ARCHITECTURE.md](ARCHITECTURE.md)。确认范围、完成验收或调整优先级时更新 [ROADMAP.md](ROADMAP.md)，将已交付的细节放进版本记录。

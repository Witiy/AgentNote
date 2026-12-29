# 开发与测试

## 在干净环境运行

从自己的仓库副本根目录开始。建议使用 Linux 或 macOS 和 Python 3.11 或 3.12。开发依赖包含服务器、客户端及 Ruff。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pip check
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/python -IB -m unittest discover -s tests -v
.venv/bin/python -IB demo.py --check
```

最后一条会创建临时收件箱并启动真实的 MCP stdio 子进程和仅回环可达的 Uvicorn。它发送通知和问题，用手机角色答复，切换提问开关，检查 MCP 返回的状态。测试结束自动关闭进程。不需要云端账号、Codex 登录、长期密钥或真实推送。

### 手机端回归

```bash
.venv/bin/python -m pip install playwright
.venv/bin/python -m playwright install chromium
.venv/bin/python -IB tests/browser_smoke.py
```

已有 Chromium 时可以用 `CHROMIUM_PATH` 指定可执行文件。测试模拟推送权限和订阅，不会给真实设备发消息。加 `--screenshots` 会使用演示数据重新生成文档截图。修改推送逻辑后，请另用 iPhone 主屏幕应用验证订阅、锁屏提醒、点击定位与回复。

### 可选的本机 HTTPS 检查

在 Linux 系统上将 Caddy 2.11+ 放入 PATH，确保本机 18765–18767 端口空闲。执行 `.venv/bin/python -IB tests/https_smoke.py`。脚本使用临时证书机构验证反向代理、手机鉴权和发送端网络限制，不申请公网证书，也不向系统安装根证书。

## 改代码时先找哪里

| 目标 | 主要位置 |
| --- | --- |
| 增加一种通知 | `server/prefs.py`、`server/push.py`、`web/app.js`、`client/agentnote_mcp.py`，同时考虑已有偏好记录 |
| 调整接口 | `server/app.py`、`server/models.py`、[接口文档](docs/api.md) |
| 调整登录和来源校验 | `server/access.py`、`deploy/Caddyfile.in`、`deploy/render.py`，同步反向代理测试 |
| 修改消息生命周期 | `server/database.py` 管理连接与清理，`server/app.py` 负责入箱与回复，`server/prefs.py` 维护通知状态 |
| 修改手机交互 | `web/index.html`、`web/style.css`、`web/app.js`。推送点击和通知展示由 `web/sw.js` 处理 |
| 添加 Codex 事件 | `client/agentnote_hook.py`、`client/manage.py`。只发送约定的摘要，不转发原始事件 |
| 新增部署文件 | 修改 `deploy/install.sh` 的安装文件清单，并更新模板和[部署指南](docs/deploy.md) |

保持 Uvicorn 单进程运行。速率限制和被过滤请求的短期回执保存在进程内。并发保存依赖 SQLite 事务与版本号。涉及表结构时，请增加可重复运行的迁移、旧数据库测试和回退说明。开发与生产请使用不同的 AGENTNOTE_HOME。

## 提交前

检查 `git diff --check` 和 `git diff --cached`。不要提交令牌、服务器真实地址、订阅端点、私钥或消息数据。示例请使用保留地址和虚构内容。涉及数据边界的改动请更新 [SECURITY.md](SECURITY.md)。涉及用户操作的改动同步更新 [README](README.md) 和对应指南。持续集成配置见 [.github/workflows/ci.yml](.github/workflows/ci.yml)。

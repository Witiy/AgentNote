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
.venv/bin/python -IB tests/login_smoke.py
.venv/bin/python -IB tests/browser_smoke.py --conversations
.venv/bin/python -IB tests/workspace_smoke.py
.venv/bin/python -IB tests/directory_ui_smoke.py
.venv/bin/python -IB tests/conversation_ui_smoke.py
.venv/bin/python -IB tests/desktop_live_ui_smoke.py
.venv/bin/python -IB tests/settings_ui_smoke.py
```

已有 Chromium 时可以用 `CHROMIUM_PATH` 指定可执行文件。测试模拟推送权限和订阅，不会给真实设备发消息。加 `--screenshots` 会使用演示数据重新生成文档截图。装齐开发依赖会额外启动临时服务测试设备和项目隔离、对话搜索、历史分页、聊天草稿和 Markdown 渲染、只读追问、继承权限的项目验证与签名、刷新和退出登录、追加、归档和配对。可显式加 `--conversations` 强制运行。修改推送逻辑后，请另用 iPhone 主屏幕应用验证订阅、锁屏提醒、点击定位与回复。

登录回归覆盖脚本未加载、连接超时、设备存储受限、通知定位失败、退出后的迟到响应和重试。安装 Playwright WebKit 后，可用 `tests/login_smoke.py --webkit --screenshots /临时目录` 生成 390 × 844、3 倍像素密度的预览。可用 `WEBKIT_PATH` 指定可执行文件。

工作台回归使用虚构数据和本机临时服务，涵盖多设备、通知定位、空项目置顶、新建签名、丢失提交响应和草稿隔离。使用 `tests/workspace_smoke.py --screenshots /临时目录` 生成 390 × 844、3 倍像素密度的预览。新建协议改动请同时检查 `test_mobile_manage.py`、`test_creation.py`、`test_create_bridge.py`。

### 电脑任务与手机续聊

本机需有支持 App Server、直接输入和 Hook 的 Codex CLI、Chromium 与 Playwright。使用两个独立连接、临时用户目录、本地模型响应和手机视口。第一条命令验证历史连接，第二条让 Codex 实际触发开始和完成 Hook。检查公开进展、同一轮的签名追加、最终回复去重和原会话下一轮。GitHub 的浏览器测试使用模拟状态，两项原生检查在本地单独运行。

```bash
.venv/bin/python -IB tests/native_desktop_smoke.py
.venv/bin/python -IB tests/native_desktop_smoke.py --hook
```

### 图表、运行过程和文件预览

```bash
.venv/bin/python -IB tests/diagram_smoke.py
.venv/bin/python -IB tests/reader_smoke.py
.venv/bin/python -IB tests/turn_files_smoke.py
.venv/bin/python -IB tests/file_transport_smoke.py
.venv/bin/python -IB tests/files_ui_smoke.py
```

项目文件专项使用临时项目与账号，验证回合归属、预览、上传冲突和新窗口并发读取配对记录。给 `file_transport_smoke.py` 加 `--large` 可测试 8 MiB 原件双向传输。

附件测试覆盖旧客户端使用的直接路径，以及仅转发收件箱、偏好、版本和消息接口的本机网关。检查手机和 Bridge 全链路、拒绝访问的原因提示、取消后的票据失效和 PDF worker 加载。无需访问线上实例。

第一项验证流程图布局、恶意或不支持的输入、导出和 CSP。第二项在独立本机服务上走 Hook、Bridge 和手机界面，验证下载原件和模拟分享接口收到的文件，覆盖运行过程、PDF 页面绘制与翻页、缺失文件和窄屏。用 Chromium 加 `--output /临时目录` 保存模拟数据截图。已安装 Playwright WebKit 时可单独加 `--webkit` 复测，生成测试 PDF 仍需 Chromium。WebKit 截图时 Playwright 自身可能注入临时样式，触发页面 CSP 告警。将截图和 WebKit 校验分开运行，保留 CSP 断言。真机另验主屏幕应用和「存储图像」。

PDF 阅读器使用 Mozilla PDF.js 5.6.205（Apache-2.0）。同源许可见 `/api/pdfjs/5.6.205/LICENSE`。部署不需要 npm 或额外文件。仅在维护内嵌资源时，取可信的同版 `pdfjs-dist` 解包目录，运行 `python -IB deploy/embed_pdfjs.py /path/to/pdfjs-dist`。脚本校验两个 legacy 模块与 LICENSE 的 SHA-256，压缩后替换 `server/app.py` 尾部生成区。变更版本时同步审查依赖、摘要、许可和浏览器兼容性，检查 1 MiB 单文件上限及更新器兼容性，再重建清单。不要手工编辑生成区或整文件格式化前端资源。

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
| 添加 Codex 事件 | `client/agentnote_hook.py`、`client/manage.py`。未授权目录仅发送固定文案，授权目录可同步最终回答和回合状态，电脑端输入还须独立授权，不转发原始事件 |
| 新增部署文件 | 修改 `deploy/install.sh` 的安装文件清单，并更新模板和[部署指南](docs/deploy.md) |

保持 Uvicorn 单进程运行。速率限制和被过滤请求的短期回执保存在进程内。并发保存依赖 SQLite 事务与版本号。涉及表结构时，请增加可重复运行的迁移、旧数据库测试和回退说明。开发与生产请使用不同的 AGENTNOTE_HOME。

## 提交前

为兼容已有更新器的固定文件清单，`web/app.js` 末尾内嵌 KaTeX 0.19.5 的 MIT 许可和 npm 包中的原版 `dist/katex.min.js`（SHA-256 `0a286f25c75d7a63975a52e146b022e0df4913952f45b29286bf3755986c2ccd`）。编辑前端时保持该段原样。更新依赖时核对来源、许可证和摘要，保留本地 MathML 渲染与现有 CSP，无需 CDN。

检查 `git diff --check` 和 `git diff --cached`。不要提交令牌、服务器真实地址、订阅端点、私钥或消息数据。示例请使用保留地址和虚构内容。涉及数据边界的改动请更新 [SECURITY.md](SECURITY.md)。涉及用户操作的改动同步更新 [README](README.md) 和对应指南。持续集成配置见 [.github/workflows/ci.yml](.github/workflows/ci.yml)。

## 发布一个兼容更新

开发用 `main`，安装和更新使用 `stable`。稳定分支只推进到已经审查、CI 全部通过且明确发布的提交。不自动把每次推送部署到用户机器。请为两条分支启用符合团队需要的审核及写入限制。

1. 修改程序后，在仓库根运行 `python3 -IB deploy/release.py build`，提交更新后的 `RELEASE.json`。CI 会核对清单。只改文档不用重建。
2. 发布前把 `VERSION` 改为更高的三段数字版本，在 CHANGELOG 记录兼容范围与迁移说明，再生成清单。先验证旧实例升级、旧客户端互通、新装以及回退。更新器当前只支持格式 1，依赖、文件清单、存储格式和回退逻辑必须兼容。非兼容版本请先提供专门的迁移说明及工具。
3. 将发布提交合入 `main`。查看对应提交的 GitHub Actions 检查结果。仅在通过后，从干净的开发副本按下列步骤推进 `stable`。确认命令中的提交与检查结果完全一致，不要强制推送。

```bash
git fetch origin main stable
git log -1 --oneline origin/main
git diff --stat origin/stable..origin/main
git show origin/main:VERSION
git push origin refs/remotes/origin/main:refs/heads/stable
```

必要时在同一提交另建版本标签，更新器只跟随 `stable`。一旦发布，请用更高的版本修复，不要复用同一个版本号改变文件内容。修改文件清单时同步检查 `deploy/release.py`、两个更新模块、首次安装器和迁移回归测试。派生仓库请在首次分发前设置 `deploy/release.py` 中的 `REPO`、重新生成清单，并建立自己的稳定分支。

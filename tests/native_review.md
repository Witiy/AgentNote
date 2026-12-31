# 复现手机审批 Codex 原生命令

先在仓库根目录跑 `python -IB -m unittest discover -s tests -p 'test_approval*.py' -v`。下面的独立实验会再启动真实的 Codex CLI App Server、Bridge、Uvicorn 和 Chromium，验证手机的决定能否送达正在等待的原会话。测试用 WebSocket 客户端代替桌面终端，390 × 844 触屏视口代替手机。模型由回环地址上的固定 Responses 事件流代替，无需登录。

## 场景和判据

| 场景 | 手机操作 | 原会话应观察到的结果 |
| --- | --- | --- |
| `quick` | 发送「继续」，核对完整命令和原因，仅允许一次 | 原请求收到 `serverRequest/resolved`，同一回合继续，最终显示 `Demo done.` |
| `long` | 将「权限申请」通知关闭，出现审批卡后等 126 秒，刷新再允许 | 对话内仍能处理同一请求，没有重发追问 |
| `double` | 第一条允许，紧接着核对第二条并拒绝取消 | 同一回合的两个请求 ID 不同，各自收到对应回执，第二条使本轮中断 |

只看到 `waitingOnApproval` 不能证明可以审批。应核对 `item/commandExecution/requestApproval` 的会话、回合、命令和原因，再比对原连接的回执 ID。首个请求 ID 可能是数字 0。固定回答仅证明回合继续，命令执行成功还要单独检查工具输出。嵌套容器可能因 `bwrap` 无法创建回环接口而返回非零退出码，应记录该限制并保留隔离。

## 本机复现

按[开发指南](../CONTRIBUTING.md)准备依赖、Playwright 和 Chromium，另需 PATH 中的 `codex`（验证版本 `0.172.0-alpha.2`）。只在本机独占的测试环境运行。在仓库根目录运行[本机测试](native_smoke.py)，将浏览器路径替换为本机 Chromium 的绝对路径。每次使用独立临时目录。

```bash
CHROMIUM_PATH=/path/to/chromium python -IB tests/native_smoke.py quick
# 还可测试 long、double、prefix、model、stop
```

## v0.9.9 专项

- `model` 复用电脑发起的原会话，通过真实网页提交不同模型和高推理强度。核对同一个 thread、首轮上下文、第二轮请求以及电脑第三轮沿用的选项。模型服务由本机回环模拟，不需要真实账号或额度。
- `stop` 在真实 Codex 原生审批等待时，从手机对话中断手机追问，再从任务列表中断同一对话下一轮电脑发起的任务。逐轮核对实际 turnId 和 interrupted 回执。
- `python -IB tests/edge_smoke.py` 自动寻找 Microsoft Edge，也可指定 `EDGE_PATH`。没有时改用 Chromium。网页和 Service Worker 使用本机真实服务，模拟浏览器授权、WNS 订阅及系统通知托盘。另用 `test_edge_push.py` 核对加密 Web Push 请求、错误和过期。实际 Windows 通知仍需单机验收。

## 可选检查和边界

- 电脑先处理时，在手机展开详情后由原连接回复该请求的 `{"decision":"cancel"}`，确认卡片失效、手机无法再次决定。
- `prefix` 用例只在临时项目开启 F，核对页面勾选前无法保存，并检查 Codex 实际写入的用户级规则只有 `["printf"]`。测试结束删除临时目录。
- 这个实验用回环 WebSocket 代替正式 Unix 套接字，手工投递首轮 Stop 事件。未覆盖终端界面、实际 Hook 安装和信任、远端服务器、文件补丁、iOS 真机和锁屏推送。真机通知按 [iPhone 指南](../docs/iphone.md) 另验。

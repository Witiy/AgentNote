"""Optional loopback test with Codex app-server. See native_review.md."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright
from websockets.sync.client import connect

if (
    __name__ != "__main__"
    or len(sys.argv) != 2
    or sys.argv[1] not in ("quick", "long", "double", "prefix")
):
    raise SystemExit("python -IB tests/native_smoke.py quick|long|double|prefix")
case = sys.argv[1]
commands = ["PYTHONPATH=src OMP_NUM_THREADS=1 TMPDIR=$PWD printf AGENTNOTE_DEMO"]
if case == "prefix":
    commands = ["printf AGENTNOTE_DEMO"]
if case == "double":
    commands.append("printf DEMO_SECOND")
reason = "需要在沙箱外执行一条命令，打印本次测试标记。"


class Fixture(BaseHTTPRequestHandler):
    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        for item in data.get("input", []):
            if item.get("type") == "function_call_output":
                print("工具返回", item["output"])
        self.server.count += 1
        n = self.server.count
        msg = dict(
            type="message",
            role="assistant",
            id=f"msg_{n}",
            phase="final_answer",
            content=[dict(type="output_text", text="Demo done.", annotations=[])],
        )
        if 2 <= n <= len(commands) + 1:
            args = dict(
                cmd=commands[n - 2],
                sandbox_permissions="require_escalated",
                justification=reason,
                prefix_rule=["printf"],
            )
            msg = dict(
                type="function_call",
                name="exec_command",
                id=f"fc_{n}",
                call_id=f"call_{n}",
                arguments=json.dumps(args),
            )
        meta = dict(id=f"resp_{n}", object="response", created_at=int(time.time()))
        events = [
            ("response.created", dict(response=dict(meta, status="in_progress"))),
            ("response.output_item.added", dict(output_index=0, item=msg)),
            ("response.output_item.done", dict(output_index=0, item=msg)),
            ("response.completed", dict(response=dict(meta, status="completed", output=[msg]))),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for kind, fields in events:
            body = json.dumps(dict(type=kind, **fields))
            self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())


def check(page, origin, tokens, http):
    import agentnote_common as common
    import agentnote_hook as hook
    import manage

    manage.daemon = lambda **kw: connect(url, proxy=None, compression=None)
    conf = common.config_file()
    conf.parent.mkdir(mode=0o700, parents=True)
    manage.atomic(conf, manage.encode(dict(url=origin, source="演示服务器", token=tokens["agent"])))
    cfg, scope = common.configuration(), uuid4().hex
    with common.mobile_db(create=True) as db:
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?,1,0)",
            (scope, common.profile_id(cfg), str(work), "报告校验"),
        )
        db.execute("INSERT INTO inherited_grants VALUES(?,?)", (scope, CODE))
        epoch = uuid4().hex
        db.execute("INSERT INTO approval_grants VALUES(?,?)", (scope, epoch))
        if case == "prefix":
            db.execute("INSERT INTO prefix_grants VALUES(?,?,?)", (scope, epoch, uuid4().hex))

    def receive(method):
        while True:
            obj = json.loads(ws.recv(timeout=12))
            if obj.get("method") == method:
                return obj
            if obj.get("id") == method:
                return obj["result"]

    def call(method, **params):
        ws.send(json.dumps(dict(id=method, method=method, params=params)))
        return receive(method)

    call(
        "initialize",
        clientInfo=dict(name="demo_terminal", version="1.0"),
        capabilities=dict(experimentalApi=True, requiredHumanApproval=True),
    )
    ws.send(json.dumps(dict(method="initialized")))
    tid = call(
        "thread/start",
        cwd=str(work),
        approvalPolicy="on-request",
        approvalsReviewer="user",
        sandbox="read-only",
    )["thread"]["id"]
    call("turn/start", threadId=tid, input=[dict(type="text", text="准备文件")])
    turn = receive("turn/completed")["params"]["turn"]["id"]
    hook.deliver(
        dict(
            hook_event_name="Stop",
            session_id=tid,
            turn_id=turn,
            cwd=str(work),
            last_assistant_message="Demo done.",
        ),
        "Stop",
    )
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.wait_for_selector("#recentRows .session-row")
    if case == "long":
        page.click("#settings")
        page.click("[data-key=permission][data-mode=off]")
        page.click("#save")
        page.wait_for_selector('#message:has-text("通知设置已保存")')
        page.click("#back")
    page.click("#directory .session-row")
    page.fill("#composer textarea", "继续")
    page.fill("#composer .project-verify input", CODE)
    with page.expect_response(lambda r: "/reply" in r.url and r.request.method == "POST"):
        page.click("#composer .solid")
    workers = manage.BridgeWorkers(cfg, advertise=False)
    assert workers.poll()
    ids = set()
    for index, cmd in enumerate(commands):
        req = receive("item/commandExecution/requestApproval")
        p = req["params"]
        assert req["id"] not in ids and p["threadId"] == tid
        ids.add(req["id"])
        if index == 0:
            current = p["turnId"]
            assert current != turn
        assert p["turnId"] == current and cmd in p["command"] and p["reason"] == reason
        card = page.locator(".approval-card button:enabled").first
        for _ in range(24):
            page.evaluate("sync()")
            if card.is_visible():
                break
            page.wait_for_timeout(500)
        assert card.is_visible()
        if case == "long":
            page.wait_for_timeout(126000)
            page.reload()
            page.click("#directory .session-row")
        card.click()
        assert page.locator(".approval-review pre").first.text_content() == p["command"]
        assert reason in page.inner_text(".approval-review")
        code = page.locator(".approval-review .project-verify input")
        if code.is_visible():
            code.fill(CODE)
        buttons = (
            ("拒绝并取消本轮", "确认拒绝并取消") if index else ("仅允许这一次", "确认允许一次")
        )
        if case == "prefix":
            page.locator(".prefix-choice").click()
            assert page.locator(".prefix-rule pre").inner_text() == '["printf"]'
            assert page.get_by_role("button", name="确认永久允许").is_disabled()
            page.locator(".prefix-ack input").check()
            buttons = ("确认永久允许",)
        for label in buttons:
            page.get_by_role("button", name=label, exact=True).click()
        ack = receive("serverRequest/resolved")["params"]
        assert ack == dict(threadId=tid, requestId=req["id"])
        print("收到原生回执", req["id"])
        if page.is_visible("#historyClose"):
            page.click("#historyClose")
    end = receive("turn/completed")["params"]["turn"]
    assert end["id"] == current
    assert end["status"] == ("interrupted" if case == "double" else "completed")
    workers.workers[common.session_key(scope, tid)].join(8)
    page.evaluate("sync()")
    assert not card.is_visible() and fixture.count == 3
    if case != "double":
        assert page.inner_text("#cards").count("Demo done.") == 2
    if case == "prefix":
        assert (
            codex / "rules" / "default.rules"
        ).read_text().strip() == 'prefix_rule(pattern=["printf"], decision="allow")'
    print("通过", case, end["status"])


with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp).resolve()
    home, codex, work = base / "home", base / ".codex", base / "work"
    for folder in (home, codex, work):
        folder.mkdir(mode=0o700)
    clean = {k: os.environ[k] for k in ("PATH", "CHROMIUM_PATH") if k in os.environ}
    os.environ.clear()
    os.environ.update(clean)
    os.environ.update(
        HOME=str(home),
        CODEX_HOME=str(codex),
        NO_PROXY="127.0.0.1,localhost",
        HTTP_PROXY="http://127.0.0.1:1",
        HTTPS_PROXY="http://127.0.0.1:1",
    )
    sys.path[:0] = [str(Path("client").resolve()), str(Path("tests").resolve())]
    from browser_smoke import CODE, loopback

    fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    fixture.count = 0
    threading.Thread(target=fixture.serve_forever, daemon=True).start()
    (codex / "config.toml").write_text(f"""
model = "gpt-5.2"
model_provider = "demo"
project_doc_max_bytes = 0
check_for_update_on_startup = false
web_search = "disabled"
[analytics]
enabled = false
[feedback]
enabled = false
[model_providers.demo]
name = "demo"
base_url = "http://127.0.0.1:{fixture.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
[projects.'{work}']
trust_level = "trusted"
""")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{sock.getsockname()[1]}"
    proc = subprocess.Popen(["codex", "app-server", "--listen", url], cwd=work)
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ["CHROMIUM_PATH"])
            page = browser.new_page(
                viewport=dict(width=390, height=844),
                is_mobile=True,
                has_touch=True,
                service_workers="block",
            )
            with connect(url, proxy=None) as ws:
                loopback(page, check)
            browser.close()
    finally:
        proc.terminate()
        proc.wait(timeout=10)
        fixture.shutdown()
        fixture.server_close()

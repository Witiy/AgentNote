"""Offline browser checks for AgentNote. Run from the repository root.

    python -m pip install playwright
    python -m playwright install chromium
    python tests/browser_smoke.py

To use an existing browser, set CHROMIUM_PATH to its executable. Add --screenshots
to refresh the two example screenshots in docs/images. With the server dependencies
installed, exercise a disposable loopback API as well. Use --conversations to make
this check mandatory. Tests use no external push, Codex account or production configuration.
"""

import argparse
import hashlib
import hmac
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ORIGIN = "https://agentnote.example.invalid"
NOW = datetime.fromisoformat("2026-05-20T16:32:00+08:00")
SECONDS = int(NOW.timestamp())
CODE = "anp_0123456789ABCDEFGHIJKLMN"
INHERIT = dict(permission_mode="inherit", key_id=hashlib.sha256(CODE.encode()).hexdigest()[:24])

MOCK_BROWSER = """
window.mockSubscribed=true;
const sub = {
  endpoint:'https://example.invalid/mock',
  unsubscribe:async()=>{window.mockSubscribed=false;return true;},
  toJSON:()=>({endpoint:'https://example.invalid/mock'})
};
const pushManager = {
  getSubscription:async()=>window.mockSubscribed?sub:null,
  subscribe:async()=>{window.mockSubscribed=true;return sub;}
};
Object.defineProperty(navigator,'serviceWorker',{value:{
  register:async()=>{},ready:Promise.resolve({pushManager}),
  addEventListener:(event,fn)=>{window.openNotice=fn;}
}});
Object.defineProperty(window,'Notification',{value:{
  permission:'granted',requestPermission:async()=>'granted'
}});
"""


class Fixture:
    def __init__(self):
        self.conflict = False
        self.stale_subscription = False
        self.actions = []
        self.prefs = dict(
            revision=0,
            enabled=True,
            server_time=SECONDS,
            dedup=True,
            levels=dict(
                stop="silent",
                permission="push",
                ask="push",
                notify="silent",
                progress="off",
                error="push",
            ),
            snooze_until=0,
            quiet_enabled=False,
            quiet_start="23:00",
            quiet_end="08:00",
        )
        self.items = [
            dict(
                id="question",
                category="ask",
                source="Codex",
                status="pending",
                title="选择报告格式",
                body="测试已完成。报告需要导出哪种格式？",
                options=["PDF 报告", "Excel 表格", "两份都要"],
                created_at=SECONDS - 120,
                expires_at=SECONDS + 3480,
            ),
            dict(
                id="report",
                category="notify",
                source="Codex",
                status="notice",
                title="测试报告已生成",
                body="全部 42 项测试通过，报告已保存到项目目录。",
                created_at=SECONDS - 540,
            ),
            dict(
                id="done",
                category="stop",
                source="Codex",
                status="notice",
                title="本轮回复已结束",
                body="打开 Codex 查看详情。",
                created_at=SECONDS - 2100,
                count=3,
            ),
        ]

    def serve(self, route):
        req = route.request
        if not req.url.startswith(ORIGIN + "/"):
            raise AssertionError("Unexpected network request")
        path = urlsplit(req.url).path
        if not path.startswith("/api/"):
            asset = WEB / (path[1:] or "index.html")
            assert asset.resolve().parent == WEB.resolve()
            if not asset.is_file():
                return route.fulfill(status=404)
            return route.fulfill(path=str(asset))
        if req.headers.get("authorization") != "Bearer example":
            return route.fulfill(status=401, json={})
        if path == "/api/inbox":
            data = dict(
                items=self.items,
                settings_revision=self.prefs["revision"],
                vapid_key="ZmFrZQ",
                version=(ROOT / "VERSION").read_text(encoding="ascii").strip(),
            )
        elif path == "/api/preferences":
            if req.method == "POST":
                if self.conflict:
                    return route.fulfill(status=409, json={})
                new = req.post_data_json
                assert set(new) == set(self.prefs) - {"server_time"}
                assert new["revision"] == self.prefs["revision"]
                self.prefs = dict(new, server_time=SECONDS)
                self.prefs["revision"] += 1
            data = self.prefs
        elif path in ("/api/test-push", "/api/subscribe", "/api/unsubscribe"):
            self.actions.append(path)
            if path == "/api/test-push" and self.stale_subscription:
                return route.fulfill(status=404, json={})
            data = {"ok": True}
        elif path == "/api/questions/question/reply":
            self.items[0].update(status="answered", answer=req.post_data_json["answer"])
            data = {"ok": True}
        else:
            raise AssertionError(path)
        return route.fulfill(json=data)


def smoke(page, screenshots):
    fixture = Fixture()
    errors = []
    page.set_default_timeout(6000)
    page.on("pageerror", lambda err: errors.append(err))
    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/*", fixture.serve)
    page.clock.set_fixed_time(NOW)
    page.add_init_script(MOCK_BROWSER)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    # An upgraded home-screen app should recognize the remembered v0.2 key.
    page.evaluate("""() => {
        sessionStorage.clear();
        localStorage.setItem("agentnote.phone", "example");
    }""")
    page.reload()
    page.wait_for_selector("#quickState")
    assert not fixture.actions
    assert "×3" in page.inner_text("#cards")
    page.click(".choice:first-child")
    page.mouse.move(0, 0)
    if screenshots:
        directory = ROOT / "docs/images"
        directory.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=directory / "inbox.png")
    page.click("#pending")
    assert page.locator("article:visible").count() == 1
    page.click("#settings")
    page.wait_for_selector("#prefs")
    assert page.inner_text("footer") == "AgentNote · v" + (ROOT / "VERSION").read_text().strip()
    if screenshots:
        page.mouse.move(0, 0)
        page.screenshot(path=directory / "settings.png")
    for width in (320, 375, 390, 430, 760, 390):
        page.set_viewport_size(dict(width=width, height=844))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("[data-key=stop][data-mode=off]")
    page.click("#save")
    page.wait_for_selector("#save:disabled")
    assert fixture.prefs["levels"]["stop"] == "off"
    page.click("#presets button:nth-child(3)")
    page.click("#quiet")
    page.click("[data-pause=morning]")
    page.click("#dedup")
    page.fill("#start", "08:00")
    page.click("#save")
    assert fixture.prefs["revision"] == 1
    page.fill("#start", "22:30")
    page.click("#master")
    page.click("#save")
    page.wait_for_selector("#save:disabled")
    assert fixture.prefs["snooze_until"] == ((SECONDS + 28800) // 86400 + 1) * 86400
    assert fixture.prefs["quiet_start"] == "22:30"
    assert not fixture.prefs["enabled"] and not fixture.prefs["dedup"]
    page.click("#resume")
    page.click("[data-key=ask][data-mode=off]")
    page.click("#save")
    page.wait_for_selector("#save:disabled")
    assert fixture.prefs["snooze_until"] == 0
    assert fixture.prefs["levels"]["ask"] == "off"
    fixture.conflict = True
    page.click("#master")
    page.click("#save")
    page.wait_for_selector("#prefError")
    page.click("#retry")
    page.wait_for_selector("#prefs")
    assert page.get_attribute("#master", "aria-checked") == "false"
    page.click("#back")
    assert page.locator("textarea").input_value() == "PDF 报告"
    page.click(".send")
    page.wait_for_selector("#empty")
    page.click("#all")
    page.wait_for_selector(".answer")
    assert "PDF 报告" in page.inner_text(".answer")
    page.click("#settings")
    page.wait_for_selector("#prefs")
    fixture.stale_subscription = True
    page.click("#testPush")
    page.wait_for_selector('#message:has-text("服务器找不到本机订阅")')
    fixture.stale_subscription = False
    page.click("#disable")
    page.click("#enable")
    page.wait_for_selector("#testPush")
    page.click("#testPush")
    page.wait_for_selector('#message:has-text("测试请求已提交")')
    page.evaluate("window.openNotice({data:{reload:true,id:'report'}})")
    page.wait_for_selector("article.focused")
    assert page.locator("article.focused").get_attribute("data-id") == "report"
    page.click("#settings")
    page.wait_for_selector("#prefs")
    page.click("#logout")
    page.wait_for_selector("#intro")
    assert fixture.actions == [
        "/api/test-push",
        "/api/unsubscribe",
        "/api/subscribe",
        "/api/test-push",
        "/api/unsubscribe",
    ]
    assert not errors, errors


def permission_smoke(page):
    """A stale or older inbox must not reuse a draft for a different permission."""
    fixture = Fixture()
    item = fixture.items[-1]
    item.update(session="s" * 24, project="Demo", can_reply=True)
    fixture.items = [item]
    page.set_default_timeout(8000)
    errors = []
    page.on("pageerror", lambda err: errors.append(err))
    page.route("**/*", fixture.serve)
    page.add_init_script(MOCK_BROWSER)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector(".permission-mode.readonly")
    page.click(".respond")
    page.fill(".continue textarea", "只读草稿")
    item.update(INHERIT)
    page.click("#refresh")
    page.wait_for_selector(".permission-mode.inherit")
    assert page.is_hidden(".continue")
    page.click(".respond")
    assert page.input_value(".continue textarea") == ""
    page.fill(".continue textarea", "新草稿")
    item["key_id"] = "b" * 24
    page.click("#refresh")
    page.wait_for_selector(".continue", state="hidden")
    page.click(".respond")
    assert page.input_value(".continue textarea") == ""
    item["permission_mode"] = "unknown"
    page.click("#refresh")
    page.wait_for_selector(".permission-mode.unknown")
    assert not page.locator(".respond").count()
    del item["permission_mode"]
    del item["key_id"]
    page.click("#refresh")
    page.wait_for_selector(".continue textarea")
    assert page.input_value(".continue textarea") == "只读草稿"
    assert not page.locator(".permission-note").count()
    requests = []

    def old_api(route):
        requests.append(route.request.post_data_json)
        route.fulfill(status=200, json={"ok": True})

    page.route("**/api/questions/done/reply", old_api)
    with page.expect_response("**/api/questions/done/reply"):
        page.click(".continue .solid")
    assert set(requests[0]) == {"id", "action", "text"}
    assert requests[0]["text"] == "只读草稿"
    assert not errors, errors


def conversation_smoke(page, origin, tokens, http):
    def check_proof(job, action, running_id=""):
        payload = json.dumps(
            [
                "agentnote.inherit.v1",
                action,
                job["id"],
                start["id"],
                sid,
                running_id,
                job["text"],
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        assert job["proof"] == hmac.new(CODE.encode(), payload.encode(), "sha256").hexdigest()

    def send(**data):
        req = Request(
            origin + "/api/messages",
            data=json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + tokens["agent"],
            },
        )
        with http.open(req, timeout=5) as response:
            return json.load(response)

    def post(project, session, **kwargs):
        text = (
            "## 测试报告\n共通过 **10 项** 检查。\n"
            "| 项目 | 结果 |\n| --- | --- |\n| 页面 | 通过 |\n"
            "\x60\x60\x60text\n" + "unbroken" * 180 + "\n\x60\x60\x60\n"
            "<img src=x onerror=alert(1)>"
        )
        return send(
            id=str(uuid4()),
            kind="notify",
            source="Workstation",
            category="stop",
            title="Codex 已回复",
            body="测试完成。",
            project=project,
            session=session,
            full_text=text,
            can_reply=True,
            **kwargs,
        )

    def check_widths():
        for width in (320, 390, 760, 390):
            page.set_viewport_size(dict(width=width, height=844))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    sid = "a" * 24
    post("Project A", "b" * 24)
    start = post("Project B", sid, **INHERIT)
    errors = []
    requests = []
    page.on("request", lambda r: requests.append(r.post_data or ""))
    page.set_default_timeout(8000)
    page.on("pageerror", lambda err: errors.append(err))
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.check("#remember")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    assert page.inner_text(".permission-mode.readonly") == "只读"
    page.select_option("#project", "Project B")
    assert page.locator("article:visible").count() == 1
    assert page.inner_text("article:visible .permission-mode") == "继承电脑权限"
    page.click("article:visible .expand")
    page.wait_for_selector(".markdown code")
    assert page.locator(".markdown img").count() == 0
    assert page.locator(".markdown table tbody tr").count() == 1
    assert len(page.inner_text(".markdown code")) > 1000
    check_widths()
    page.click("article:visible .respond")
    text = '我的问题 "1"\n继续 👍'
    page.fill("article:visible textarea", text)
    assert "审批" in page.inner_text("article:visible .permission-note")
    assert page.inner_text("article:visible .continue .solid") == "按电脑权限发送"
    check_widths()
    with page.expect_response(lambda r: r.url == origin + "/api/inbox"):
        page.click("#refresh")
    assert page.input_value("article:visible textarea") == text
    code = page.locator("article:visible .project-verify input")
    code.wait_for()
    assert page.is_disabled("article:visible .continue .solid")
    code.fill("anp_" + "Z" * 24)
    page.click("article:visible .continue .solid")
    page.wait_for_selector('.project-verify input[aria-invalid="true"]')
    assert send(action="claim", sessions=[sid])["job"] is None
    code.fill(CODE)
    page.fill("article:visible textarea", "误粘贴 " + CODE)
    page.click("article:visible .continue .solid")
    page.wait_for_selector('#message:has-text("回复中包含项目验证码")')
    page.fill("article:visible textarea", text)
    page.click("article:visible .continue .solid")
    page.wait_for_selector(".receipt.queued")
    assert not any(CODE in body for body in requests)
    assert page.evaluate("""async () => {
        const keys = await keyTransaction(store => store.getAll());
        return keys.length === 1 && keys[0] instanceof CryptoKey && !keys[0].extractable;
    }""")
    assert CODE not in page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    assert send(action="claim", sessions=["b" * 24])["job"] is None
    job = send(action="claim", sessions=[sid])["job"]
    assert job["parent_id"] == start["id"] and job["text"] == text
    assert job["permission_mode"] == "inherit"
    check_proof(job, "continue")
    send(action="receipt", id=job["id"], status="running", steerable=True)
    page.reload()
    page.wait_for_selector(".receipt.running")
    page.select_option("#project", "Project B")
    page.click("article:visible .respond")
    page.fill("article:visible textarea", "补充要求")
    assert page.inner_text("article:visible .continue .solid") == "按电脑权限补充"
    page.wait_for_selector("article:visible .continue .solid:enabled")
    assert page.is_hidden("article:visible .project-verify")
    page.click("article:visible .continue .solid")
    page.wait_for_selector(".receipt.queued")
    steer = send(action="claim", sessions=[sid], running_id=job["id"])["job"]
    assert steer["text"] == "补充要求" and steer["permission_mode"] == "inherit"
    check_proof(steer, "steer", job["id"])
    send(action="receipt", id=steer["id"], status="completed")
    post("Project B", sid, job_id=job["id"], **INHERIT)
    page.click("#refresh")
    page.wait_for_selector(".next-turn")
    page.locator("article:visible .history").first.click()
    page.wait_for_selector("#exitThread")
    page.wait_for_selector("article .next-turn")
    assert page.locator("article:visible").count() == 2
    assert page.locator("article:visible .permission-mode.inherit").count() == 2
    assert page.locator("article:visible .respond").count() == 1
    page.click("#exitThread")
    page.wait_for_selector("article.focused")
    page.locator("article:visible .archive").first.click()
    page.wait_for_selector('#message:has-text("已移至归档")')
    page.click("#archived")
    page.wait_for_selector("article:visible .archive")
    assert page.locator("article:visible").count() == 1
    assert page.inner_text("article:visible .permission-mode") == "继承电脑权限"
    page.click("#settings")
    page.click("#mobile summary")
    page.wait_for_selector("#mobilePrefs")
    assert "默认只读" in page.inner_text("#permissionHelp")
    page.select_option("#preview", "summary")
    page.click("#addRule")
    page.fill(".rule input[type=text]", "Project B")
    page.locator(".rule select").first.select_option("push")
    page.click("#saveMobile")
    page.wait_for_selector('#message:has-text("已保存会话设置")')
    check_widths()
    page.click("#account summary")
    page.wait_for_selector("#accountData .account-name")
    page.fill('input[placeholder="新用户名称"]', "Guest")
    page.click('button:has-text("生成邀请码")')
    page.wait_for_selector("#codeResult")
    code = page.locator("#codeResult pre").text_content()
    assert code.startswith("an_invite_")
    check_widths()
    page.click("#logout")
    page.wait_for_selector("#intro")
    assert page.evaluate("keyTransaction(store => store.count())") == 0
    page.fill("#token", code)
    page.click("#loginSubmit")
    page.click("#continueLogin")
    page.wait_for_selector("#empty")
    assert not page.locator("article").count()
    page.click("#settings")
    page.click("#account summary")
    page.wait_for_selector("#accountData .account-name")
    assert not page.locator('input[placeholder="新用户名称"]').count()
    page.fill('input[placeholder="设备名称"]', "Demo")
    page.click('button:has-text("生成配对码")')
    page.wait_for_selector("#codeResult")
    assert page.locator("#codeResult pre").text_content().startswith("an_pair_")
    assert not errors, errors


def loopback(page):
    http = build_opener(ProxyHandler({}))
    with TemporaryDirectory() as tmp, socket.socket() as sock:
        env = dict(
            os.environ,
            AGENTNOTE_HOME=str(Path(tmp) / "data"),
            AGENTNOTE_PROXY="0",
            AGENTNOTE_SENDERS="127.0.0.1",
        )
        out = subprocess.check_output(
            [sys.executable, "-IB", "server/admin.py", "init"], text=True, cwd=ROOT, env=env
        )
        tokens = dict(re.findall(r"(agent|phone) = (\S+)", out))
        sock.bind(("127.0.0.1", 0))
        origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
        proc = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                "-m",
                "uvicorn",
                "app:app",
                "--app-dir",
                "server",
                "--fd",
                str(sock.fileno()),
                "--log-level",
                "warning",
                "--no-access-log",
                "--no-proxy-headers",
            ],
            pass_fds=(sock.fileno(),),
            cwd=ROOT,
            env=env,
        )
        try:
            for _ in range(120):
                if proc.poll() is not None:
                    raise RuntimeError("Loopback service exited")
                try:
                    with http.open(origin + "/healthz", timeout=0.5) as res:
                        if res.status == 200:
                            break
                except OSError:
                    pass
                time.sleep(0.1)
            else:
                raise RuntimeError("Loopback service unavailable")
            conversation_smoke(page, origin, tokens, http)
        finally:
            proc.terminate()
            proc.wait(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", action="store_true")
    parser.add_argument("--conversations", action="store_true")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        try:
            context = browser.new_context(
                viewport={"width": 390, "height": 962},
                device_scale_factor=2,
                is_mobile=True,
                timezone_id="Asia/Shanghai",
                locale="zh-CN",
                service_workers="block",
            )
            smoke(context.new_page(), args.screenshots)
            permission_smoke(context.new_page())
            if args.conversations or all(
                importlib.util.find_spec(name) for name in ("fastapi", "uvicorn", "pywebpush")
            ):
                loopback(context.new_page())
                print(
                    "PASS loopback full text, conversation, steering, archive, invites and pairing"
                )
        finally:
            browser.close()
    print("PASS mobile inbox, preferences, conflicts, reply, simulated push and logout")


if __name__ == "__main__":
    main()

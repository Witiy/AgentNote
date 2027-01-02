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
from urllib.parse import parse_qs, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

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
  toJSON:()=>({
    endpoint:sub.endpoint,
    expirationTime:null,
    keys:{auth:'mock-auth',p256dh:'mock-p256dh',extra:'unused'}
  })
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
        self.subscriptions = []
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
        url = urlsplit(req.url)
        path = url.path
        if path == "/api/version" and "web" in parse_qs(url.query):
            asset = parse_qs(url.query)["web"][0]
            if asset == "boot.js":
                return route.fulfill(content_type="text/javascript", body="")
            if asset == "core.js":
                asset = "app.js"  # fixture uses the standalone build with math included
            assert asset in ("app.js", "style.css")
            return route.fulfill(path=WEB / asset)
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
            if path == "/api/subscribe":
                self.subscriptions.append(req.post_data_json)
                if len(self.subscriptions) == 1:
                    return route.fulfill(
                        status=422, json={"detail": "订阅无效或推送服务不在允许列表内。"}
                    )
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
    # A rejected registration must cancel the local subscription and permit retry.
    page.click("#enable")
    page.wait_for_selector('#message:has-text("订阅无效")')
    page.wait_for_selector("#enable:enabled")
    assert not page.evaluate("window.mockSubscribed") and not page.is_visible("#testPush")
    page.click("#enable")
    page.wait_for_selector("#testPush")
    # Older servers reject expirationTime, even when WebKit reports null.
    expected = {
        "endpoint": "https://example.invalid/mock",
        "keys": {"auth": "mock-auth", "p256dh": "mock-p256dh"},
    }
    assert fixture.subscriptions == [expected, expected]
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


def post_api(http, origin, path, token, **data):
    req = Request(
        origin + "/api/" + path,
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    with http.open(req, timeout=5) as response:
        return json.load(response)


def choose_model(page, prefix, model, effort=""):
    page.click(f"#{prefix}ModelButton")
    menu = page.locator(".model-menu[open]")
    menu.locator(f'.model-option[data-value="{model}"]').click()
    if effort:
        menu.locator(f'.effort-option[data-value="{effort}"]').click()
    elif menu.locator(".effort-list").is_visible():
        menu.locator('.effort-option[data-value=""]').click()
    menu.locator(".model-apply").click()


def unlock_composer(page, scope="#composer"):
    page.locator(scope + " .verify-open").click()
    dialog = page.locator(".verify-sheet[open]")
    dialog.locator(".project-verify input").fill(CODE)
    dialog.locator(".verify-apply").click()
    dialog.wait_for(state="hidden")


def wait_until(page, expression, *, polling=50, timeout=7000):
    """Poll a fixed test expression directly, without page-side eval under strict CSP."""
    deadline = time.monotonic() + timeout / 1000
    while time.monotonic() < deadline:
        if page.evaluate(expression):
            return
        page.wait_for_timeout(polling)
    raise AssertionError(f"condition timed out: {expression}")


def check_widths(page):
    for width in (320, 390, 760, 390):
        page.set_viewport_size(dict(width=width, height=844))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def timing_smoke(page):
    """Run a local clock a day ahead of the server and count actual inbox requests."""
    fixture = Fixture()
    errors = []
    requests = []
    scope = dict(device="owner", project="资料整理", session="x" * 24, source="电脑")
    row = dict(
        **scope,
        id="turn",
        task="running",
        title="整理最新资料",
        started_at=SECONDS - 12,
        created_at=SECONDS,
        pinned=False,
        count=1,
        unread=42,
    )
    job = dict(id="next", status="running", text="继续", created_at=SECONDS, steerable=True)
    message = dict(
        **scope,
        id="turn",
        category="stop",
        body="本轮结果。\n\n" * 50,
        created_at=SECONDS - 60,
        duration_seconds=206,
        read=True,
        followup=job,
    )
    server_now = SECONDS
    online = True

    def serve(route):
        if urlsplit(route.request.url).path != "/api/inbox":
            return fixture.serve(route)
        requests.append(route.request.url)
        if not online:
            return route.abort()
        data = dict(server_now=server_now, items=[message], version="0.7.2")
        if "chat=1" in route.request.url:
            data.update(conversation=row)
        else:
            data.update(catalog=[row])
        return route.fulfill(json=data)

    page.set_default_timeout(6000)
    page.on("pageerror", lambda err: errors.append(err))
    page.route("**/*", serve)
    page.add_init_script(MOCK_BROWSER + "sessionStorage.setItem('agentnote.phone','example')")
    page.clock.install(time=NOW)
    page.clock.pause_at((SECONDS + 86400) * 1000)
    page.goto(ORIGIN)
    recent = page.locator("#runningRows .task-time")
    assert recent.inner_text() == "12 秒"
    page.clock.run_for(2000)
    assert recent.inner_text() == "14 秒" and len(requests) == 1
    page.click("#deviceRows .device-row")
    page.click("#projectRows .project-row")
    assert page.inner_text("#sessionRows .task-time") == "14 秒"
    check_widths(page)
    server_now += 2
    row["started_at"] = server_now - 4980
    page.click("#sessionRows .session-row")
    timer = page.locator("#threadTask .task-time")
    assert timer.inner_text() == "1 小时 23 分"
    assert page.inner_text(".author .task-time") == "用时 3 分 26 秒"
    page.clock.run_for(32)  # Allow the initial scroll into the chat to settle.
    check_widths(page)
    page.fill("#composer textarea", "补充草稿")
    page.evaluate("window.scrollTo(0, 120)")
    answer = page.locator(".agent-text").element_handle()
    server_now += 1
    row["last_heartbeat"] = job["last_heartbeat"] = server_now
    with page.expect_response(lambda r: "chat=1" in r.url):
        page.clock.run_for(1000)
    page.clock.run_for(1000)
    assert len(requests) == 3
    assert answer.evaluate("node => node.isConnected")
    assert page.evaluate("scrollY === 120 && document.activeElement.matches('#composer textarea')")
    assert page.input_value("#composer textarea") == "补充草稿"

    def refresh(task, **timing):
        row.update(task=task, **timing)
        job.update(task=task, steerable=False)
        page.click("#chatRefresh")
        page.wait_for_selector(f'#threadTask .task-status[data-state="{task}"]')

    refresh("approval", approval_at=server_now - 206)
    assert timer.inner_text() == "3 分 26 秒"
    online = False
    page.click("#chatRefresh")
    page.wait_for_selector("#offline")
    assert "状态未知" in page.inner_text("#threadTask")
    online = True
    refresh("disconnected", last_heartbeat=server_now - 208)
    assert timer.inner_text() == "3 分 28 秒前更新"
    assert "Codex 处理中" not in page.inner_text("#cards")
    check_widths(page)
    refresh("unknown")
    assert not timer.count()
    job.update(status="failed", duration_seconds=61)
    refresh("failed", duration_seconds=61)
    assert timer.inner_text() == "用时 1 分 1 秒"
    assert "用时 1 分 1 秒" in page.inner_text(".user-status")
    page.clock.run_for(1000)
    assert timer.inner_text() == "用时 1 分 1 秒"
    refresh("completed", duration_seconds=None)
    assert not timer.count()
    assert not errors, errors
    page.close()


def directory_smoke(page, origin, tokens, http):
    """Two senders can have both the same project label and the same session ID."""
    code = post_api(
        http, origin, "preferences", tokens["phone"], action="pair", role="agent", name="Laptop"
    )["code"]
    laptop = post_api(http, origin, "messages", code, action="exchange")["token"]
    session = "z" * 24

    def publish(sender, project, sid, title, body):
        return post_api(
            http,
            origin,
            "messages",
            sender,
            id=str(uuid4()),
            kind="notify",
            category="stop",
            source="Workstation",
            project=project,
            session=sid,
            title="Codex 已回复",
            body=title,
            full_text=body,
            can_reply=True,
        )["id"]

    # Stress the actual per-page text limit without exceeding the per-message wire limit.
    ids = [
        publish(laptop, "演示项目", session, f"记录 {i}", f"记录 {i}\n\n" + "work " * 5400)
        for i in range(6)
    ]
    publish(tokens["agent"], "演示项目", session, "工作站检查", "工作站检查正文")
    publish(tokens["agent"], "演示项目", "y" * 24, "另一会话", "另一会话正文")
    target = publish(tokens["agent"], "另一项目", "x" * 24, "最新结果", "最新结果正文")
    errors = []
    page.set_default_timeout(8000)
    page.on("pageerror", lambda err: errors.append(err))
    page.add_init_script(MOCK_BROWSER)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.wait_for_selector("#directory #deviceRows .device-row")
    assert page.locator("#deviceRows .device-row").count() == 2
    assert page.locator("#recentRows .session-row").count() > 0
    assert not page.locator("#cards article:visible").count()
    check_widths(page)
    page.click("#searchToggle")
    page.fill("#search", "另一会话")
    page.wait_for_selector('#sessionRows .session-row:has-text("另一会话")')
    assert page.locator("#sessionRows .session-row").count() == 1
    page.fill("#search", "not-a-matching-conversation")
    page.wait_for_selector("#dirEmpty")
    assert not page.locator("#directory .session-row:visible").count()
    page.click("#searchClose")
    page.locator("#deviceRows .device-row", has_text="Laptop").click()
    page.wait_for_selector("#projectRows .project-row")
    assert page.locator("#projectRows .project-row").count() == 1
    page.click("#projectRows .project-row")
    page.wait_for_selector("#sessionRows .session-row")
    assert page.locator("#sessionRows .session-row").count() == 1
    page.click("#sessionRows .session-row")
    page.wait_for_selector("#older")
    assert 0 < page.locator("article.turn").count() < len(ids)
    assert "工作站检查" not in page.inner_text("#cards")
    page.click("#threadPath")
    assert page.is_visible("#threadNumber")
    assert session[-6:] in page.inner_text("#threadNumber")
    check_widths(page)
    page.click("#threadPath")
    assert page.is_hidden("#threadNumber")
    page.fill("#composer textarea", "笔记本的草稿")
    page.click("#older")
    page.wait_for_selector(f'article.turn[data-id="{ids[0]}"]')
    assert page.locator("article.turn").evaluate_all("xs=>xs.map(x=>x.dataset.id)") == ids
    assert page.is_hidden("#older")
    with page.expect_response(lambda r: "chat=1" in r.url):
        page.click("#chatRefresh")
    assert page.locator("article.turn").evaluate_all("xs=>xs.map(x=>x.dataset.id)") == ids
    assert page.input_value("#composer textarea") == "笔记本的草稿"
    assert page.locator("#composer form.continue").count() == 1
    page.click("#exitThread")
    page.wait_for_selector("#sessionRows .session-row")
    page.click("#dirBack")
    page.wait_for_selector("#projectRows .project-row")
    page.click("#dirBack")
    page.locator("#deviceRows .device-row", has_text="Workstation").click()
    page.wait_for_selector("#projectRows .project-row")
    assert page.locator("#projectRows .project-row").count() == 2
    page.locator("#projectRows .project-row", has_text="演示项目").click()
    page.wait_for_selector("#sessionRows .session-row")
    assert page.locator("#sessionRows .session-row").count() == 2
    page.locator("#sessionRows .session-row", has_text="工作站检查").click()
    page.wait_for_selector("#composer textarea")
    assert "工作站检查正文" in page.inner_text("#cards")
    assert page.locator("article.turn").count() == 1
    assert page.input_value("#composer textarea") == ""
    # A fresh desktop answer must not silently move a half-written reply to a new turn.
    page.fill("#composer textarea", "只适用于旧回复")
    newer = publish(tokens["agent"], "演示项目", session, "结果更新", "更新后的正文")
    page.click("#chatRefresh")
    page.wait_for_selector(f'article.turn[data-id="{newer}"]')
    assert page.input_value("#composer textarea") == ""
    assert "只适用于旧回复" in page.inner_text("#cards")
    assert page.locator("#composer form.continue:visible").count() == 1
    page.click("#exitThread")
    page.wait_for_selector("#sessionRows .session-row")
    page.click("#dirBack")
    page.wait_for_selector("#projectRows .project-row")
    page.click("#dirBack")
    page.locator("#recentRows .session-row", has_text="最新结果").click()
    page.wait_for_selector(f'article.turn[data-id="{target}"]')
    page.fill("#composer textarea", "继续处理")
    with page.expect_response("**/api/questions/" + target + "/reply") as response:
        page.click("#composer .solid")
    assert response.value.ok
    page.wait_for_selector('#cards .user-message:has-text("继续处理")')
    page.wait_for_selector('#threadBar .task-status[data-state="queued"]')
    assert not page.locator("#composer form.continue:visible").count()
    job = post_api(http, origin, "messages", tokens["agent"], action="claim", sessions=["x" * 24])[
        "job"
    ]
    assert job["parent_id"] == target and job["text"] == "继续处理"
    assert job["permission_mode"] == "readonly"
    page.click("#chatRefresh")
    page.wait_for_selector('#threadBar .task-status[data-state="received"]')
    post_api(
        http,
        origin,
        "messages",
        tokens["agent"],
        action="receipt",
        id=job["id"],
        status="failed",
        error="任务已取消",
    )
    page.click("#chatRefresh")
    page.wait_for_selector('#threadBar .task-status[data-state="failed"]')
    assert "任务已取消" in page.inner_text("#cards")
    page.click("#exitThread")
    page.wait_for_selector("#deviceRows .device-row")
    page.click("#openInbox")
    page.wait_for_selector("#tabs")
    page.click("#openDirectory")
    page.wait_for_selector("#deviceRows .device-row")
    # A push for a standalone notice must leave the directory and load its fresh card.
    notice = post_api(
        http,
        origin,
        "messages",
        tokens["agent"],
        id=str(uuid4()),
        kind="notify",
        source="Workstation",
        title="独立提醒",
        body="无需进入对话。",
    )
    page.evaluate("id => window.openNotice({data:{reload:true,id}})", notice["id"])
    page.wait_for_selector(f'article.focused[data-id="{notice["id"]}"]')
    assert page.is_hidden("#directory")
    assert not errors, errors


def organization_smoke(page, origin, tokens, http):
    """Exercise the phone controls and desktop events against the real API."""

    def send(**data):
        return post_api(http, origin, "messages", tokens["agent"], **data)

    def manage(group, name):
        page.locator(f"#{group} .dir-item", has_text=name).locator(".more").click()
        page.wait_for_selector("#manageDialog")

    def apply(selector, **change):
        # The sheet closes before the refreshed directory or conversation arrives.
        with (
            page.expect_response(
                lambda r: (
                    urlsplit(r.url).path == "/api/preferences"
                    and r.request.method == "POST"
                    and r.request.post_data_json.get("action") == "organize"
                )
            ) as result,
            page.expect_response(
                # Wait for the explicit post-save snapshot, not a background
                # change event or an overlapping conditional validation.
                lambda r: (
                    urlsplit(r.url).path == "/api/inbox"
                    and "watch=" not in r.url
                    and r.request.headers.get("x-agentnote-view", "").startswith("v1;;")
                )
            ) as refreshed,
        ):
            page.click(selector)
        assert result.value.ok and refreshed.value.ok
        assert "items" in refreshed.value.json()
        payload = result.value.request.post_data_json
        assert payload == dict(action="organize", id=payload["id"], **change)
        page.wait_for_selector("#manageDialog", state="hidden")

    def refresh(state):
        page.click("#chatRefresh")
        page.wait_for_selector(f'#threadBar .task-status[data-state="{state}"]')

    project = "资料整理"
    scope = dict(project=project, source="Workstation", session="z" * 24)
    answer = dict(kind="notify", category="stop", title="回合结束", can_reply=True)
    prompt = "桌面输入 <img src=x onerror=alert(1)>\n**保留原文** $x_i$"
    send(
        **scope,
        **answer,
        id=str(uuid4()),
        body="第一轮",
        full_text="**已整理**",
        prompt_allowed=True,
        desktop_prompt=prompt,
        prompt_truncated=False,
    )
    send(
        **answer,
        source=scope["source"],
        project="未授权",
        session="y" * 24,
        id=str(uuid4()),
        body="普通会话",
        full_text="没有电脑输入。",
    )

    errors = []
    page.on("pageerror", lambda err: errors.append(err))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(8000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.check("#remember")
    page.click("#loginSubmit")
    page.wait_for_selector('#recentRows .session-row .task-status[data-state="completed"]')
    assert "桌面输入" not in page.inner_text("#directory")
    page.click("#deviceRows .device-row")
    manage("projectRows", "未授权")
    page.wait_for_selector("#promptSetup")
    assert page.is_hidden("#promptToggle") or page.is_disabled("#promptToggle")
    page.click("#closeManage")
    manage("projectRows", project)
    check_widths(page)
    apply("#pinToggle", project_pinned=True)
    page.wait_for_selector("#projectRows .dir-item.pinned")
    assert project in page.locator("#projectRows .project-row").first.inner_text()
    for value in (False, True):
        manage("projectRows", project)
        assert page.get_attribute("#promptToggle", "aria-checked") == str(not value).lower()
        apply("#promptToggle", prompt_sync=value)
        policy = send(action="policy", project=project, source=scope["source"])
        assert policy["prompt_sync"] is value

    page.locator("#projectRows .project-row", has_text=project).click()
    manage("sessionRows", "第一轮")
    page.fill("#renameTitle", "   ")
    page.click("#saveTitle")
    page.wait_for_selector("#organizeError")
    title = "项目周报 · 初稿"
    page.fill("#renameTitle", title)
    apply("#saveTitle", title=title)
    manage("sessionRows", title)
    apply("#pinToggle", pinned=True)
    page.wait_for_selector("#sessionRows .dir-item.pinned")
    page.reload()
    page.wait_for_selector("#pinnedRows .project-row")
    page.wait_for_selector("#pinnedRows .session-row")
    assert title in page.inner_text("#pinnedRows")
    assert title not in page.inner_text("#recentRows")
    page.click("#pinnedRows .session-row")
    page.wait_for_selector("#cards .desktop-prompt")
    assert title == page.inner_text("#threadName")
    timeline = page.locator("#cards .desktop-prompt, #cards .agent-text").all_text_contents()
    assert len(timeline) == 2 and prompt in timeline[0] and "已整理" in timeline[1]
    assert not page.locator(".desktop-prompt :is(img, strong, math)").count()
    check_widths(page)

    turn = str(uuid4())
    send(**scope, action="activity", id=turn, state="running", prompt_allowed=True)
    refresh("running")
    assert page.is_hidden("#composer textarea") or page.is_disabled("#composer textarea")
    send(
        **scope,
        id=str(uuid4()),
        kind="notify",
        category="permission",
        title="需要权限",
        body="请在设备上确认。",
    )
    refresh("approval")
    assert "秒" in page.inner_text("#threadTask .task-time")
    send(**scope, **answer, id=turn, body="完成", full_text="第二轮结果", prompt_allowed=True)
    refresh("completed")
    assert "用时" in page.inner_text("#threadTask .task-time")
    assert title == page.inner_text("#threadName")
    assert page.locator("#cards .desktop-prompt").count() == 1
    assert page.locator("#composer form.continue").count() == 1
    page.click("#threadMore")
    apply("#resetTitle", title="")
    page.wait_for_selector('#threadName:has-text("第一轮")')
    page.click("#threadMore")
    apply("#pinToggle", pinned=False)
    page.click("#exitThread")
    page.wait_for_selector('#recentRows .session-row:has-text("第一轮")')
    manage("pinnedRows", project)
    apply("#pinToggle", project_pinned=False)
    page.wait_for_selector("#pinnedRows .dir-item", state="hidden")
    assert not errors, errors


def live_prompt_smoke(page, origin, tokens, http):
    """View a desktop turn before Stop, then reconcile it with the saved answer."""

    def send(turn, **data):
        return post_api(http, origin, "messages", tokens["agent"], **turn, **data)

    errors = []
    page.on("pageerror", lambda err: errors.append(err))
    page.set_default_timeout(8000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    prompts = page.locator("#cards .desktop-prompt")
    live = page.locator("#cards .desktop-prompt.live-prompt")
    previous = None
    for index in (1, 2, 3):
        paused = index == 3
        if paused:
            # Simulate a sender with an out-of-date policy. The server must drop the text.
            post_api(
                http,
                origin,
                "preferences",
                tokens["phone"],
                action="organize",
                id=previous,
                prompt_sync=False,
            )
        marker = f"AN-{index:03}"
        mid = str(uuid4())
        turn = dict(
            id=mid,
            session="z" * 24,
            source="Workstation",
            project="演示项目",
            prompt_allowed=True,
            desktop_prompt=f"{marker} 请检查 **进度**。",
            prompt_truncated=False,
        )

        started = int(time.time()) - (206 if index == 1 else 0)
        send(turn, action="activity", state="running", started_at=started)
        if previous is None:
            with page.expect_response(lambda r: "catalog=1" in r.url) as response:
                page.click("#loginSubmit")
            listing = response.value.json()
            assert not listing["items"] and marker not in str(listing)
            assert listing["catalog"][0]["temporary"] is True
            page.wait_for_selector('#runningRows .task-status[data-state="running"]')
            assert "3 分" in page.inner_text("#runningRows .task-time")
            with page.expect_response(lambda r: "chat=1" in r.url) as response:
                page.click("#runningRows .session-row")
            detail = response.value.json()
            assert not detail["items"] and detail["pending_input"]["text"] == turn["desktop_prompt"]
        # Leave the idle chat open. A new desktop input must appear without a manual refresh.
        page.wait_for_selector('#threadBar .task-status[data-state="running"]')
        assert "秒" in page.inner_text("#threadTask .task-time")
        if paused:
            assert marker not in page.inner_text("#cards") and not live.count()
        else:
            live.wait_for()
            assert turn["desktop_prompt"] in live.text_content()
            assert not live.locator("strong").count()
        assert prompts.filter(has_text=marker).count() == (0 if paused else 1)
        assert page.is_hidden("#composer textarea") or page.is_disabled("#composer textarea")

        send(
            turn,
            kind="notify",
            category="stop",
            title="回合结束",
            body="处理完成",
            full_text=f"已完成第 {index} 轮",
            can_reply=True,
        )
        if index != 2:
            page.click("#chatRefresh")
        page.wait_for_selector(f'article.turn[data-id="{mid}"] .agent-text')
        page.wait_for_selector('#threadBar .task-status[data-state="completed"]')
        elapsed = page.inner_text("#threadTask .task-time")
        assert elapsed.startswith("用时 ") and elapsed == page.inner_text(
            f'article.turn[data-id="{mid}"] .author .task-time'
        )
        assert not live.count()
        assert prompts.filter(has_text=marker).count() == (0 if paused else 1)
        assert prompts.count() == min(index, 2)
        page.wait_for_selector("#composer textarea:enabled")
        previous = mid
    assert not errors, errors


MATH_REPLY = r"""
行内 \(x_i\) 和 $y^2$。价格 $5 和 $12。

\[
\frac{\partial v_{\mathrm{KLF1}}}
{\partial x_{\mathrm{GATA1}}}
=f(x_{\mathrm{KLF1}})
\]

保留原文 `\(x_i\)`，无效公式 \(\frac{a}{\)。
不允许 \(\href{https://example.invalid}{外部链接}\)。
"""
# Force a formula wider than any phone. check_widths verifies both inbox and chat.
MATH_REPLY += "\n$$\n" + "+".join(f"x_{{{i}}}" for i in range(60)) + "\n$$\n"


def check_math(reply):
    """Check native layout, not just the presence of the TeX in an annotation."""
    blocks = reply.locator('math[display="block"]')
    # The initial markdown can be visible before the local KaTeX script loads.
    expect(blocks).to_have_count(2)
    fraction = blocks.first.locator("mfrac")
    assert fraction.evaluate("""f => {
        const [top, bottom] = f.children;
        return f.namespaceURI === 'http://www.w3.org/1998/Math/MathML'
            && top.textContent.includes('KLF1') && bottom.textContent.includes('GATA1')
            && top.getBoundingClientRect().bottom <= bottom.getBoundingClientRect().top;
    }""")
    assert blocks.first.locator("msub").count() >= 3
    assert reply.locator("p math msub").count() == 1
    assert reply.locator("p math msup").count() == 1
    assert reply.locator("td math").count() == 1
    assert not reply.locator("code math, [href], [src]").count()
    assert r"\(x_i\)" in reply.locator("p code").all_text_contents()
    assert "$$x^2$$" in reply.locator("pre code").text_content()
    assert "价格 $5 和 $12。" in reply.inner_text()
    assert r"\frac{a}{" in reply.inner_text()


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
        return post_api(http, origin, "messages", tokens["agent"], **data)

    def post(project, session, **kwargs):
        text = (
            "## 测试报告\n共通过 **10 项** 检查。\n"
            "| 项目 | 结果 |\n| --- | --- |\n| 页面 | 通过 |\n"
            "\x60\x60\x60text\n$$x^2$$\n" + "unbroken" * 180 + "\n\x60\x60\x60\n"
            "<img src=x onerror=alert(1)>\n"
            "### 后续\n1. **第一项**\n2. 第二项\n   - 子项\n\n---\n\n> 提醒\n> 第二行\n\n"
            "| 项目 | 结果 |\n| :--- | ---: |\n| A\\|B | $P(A|B)$ |\n" + MATH_REPLY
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
    page.wait_for_selector("#directory")
    page.click("#openInbox")
    page.wait_for_selector("#tabs")
    assert page.locator("article:visible .turn-title").count() == 2
    page.click("#notices")
    assert not page.locator("article:visible").count()
    page.click("#all")
    assert page.inner_text(".permission-mode.readonly") == "只读"
    page.select_option("#project", "Project B")
    assert page.locator("article:visible").count() == 1
    assert page.inner_text("article:visible .permission-mode") == "继承电脑权限"
    page.click("article:visible .expand")
    page.wait_for_selector(".markdown code")
    assert page.locator(".markdown img").count() == 0
    assert page.locator(".markdown table tbody tr").count() == 2
    assert len(page.inner_text(".markdown code")) > 1000
    check_math(page.locator("article:visible .markdown"))
    check_widths(page)
    page.click("article:visible .respond")
    text = '我的问题 "1"\n继续 👍'
    page.fill("article:visible textarea", text)
    assert "审批" in page.inner_text("article:visible .permission-note")
    assert page.inner_text("article:visible .continue .solid") == "按电脑权限发送"
    check_widths(page)
    with page.expect_response(lambda r: urlsplit(r.url).path == "/api/inbox"):
        page.click("#refresh")
    assert page.input_value("article:visible textarea") == text
    page.click("article:visible .verify-open")
    code = page.locator("article:visible .project-verify input")
    code.wait_for()
    assert page.is_disabled("article:visible .continue .solid")
    code.fill("anp_" + "Z" * 24)
    page.click("article:visible .verify-apply")
    page.wait_for_selector('.project-verify input[aria-invalid="true"]')
    assert send(action="claim", sessions=[sid])["job"] is None
    code.fill(CODE)
    page.click("article:visible .verify-apply")
    page.wait_for_selector(".verify-sheet", state="hidden")
    assert send(action="claim", sessions=[sid])["job"] is None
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
    page.wait_for_selector("#openInbox")
    if page.is_visible("#directory"):
        page.click("#openInbox")
        page.click("#all")
    page.wait_for_selector(".receipt.running")
    page.select_option("#project", "Project B")
    page.click("article:visible .history")
    page.wait_for_selector("#composer .continue textarea")
    page.wait_for_selector('#threadBar .task-status[data-state="running"]')
    assert "秒" in page.inner_text("#threadTask .task-time")
    page.fill("#composer textarea", "补充要求")
    assert page.inner_text("#composer .continue .solid") == "按电脑权限补充"
    page.wait_for_selector("#composer .continue .solid:enabled")
    assert page.is_hidden("#composer .project-verify")
    # Leave and reopen the same conversation while the first send is still in flight.
    pending = []
    pattern = "**/api/questions/*/reply"
    page.route(pattern, lambda route: pending.append(route))
    with page.expect_request(pattern):
        page.click("#composer .continue .solid")
    page.click("#exitThread")
    page.wait_for_selector("article.focused")
    page.click("article.focused .history")
    page.wait_for_selector("#composer textarea:disabled")
    original = pending[0].request.post_data_json
    pending[0].abort()
    page.unroute(pattern)
    page.wait_for_selector("#composer .continue .solid:enabled")
    assert page.input_value("#composer textarea") == "补充要求"

    def lose_ack(route):
        assert route.request.post_data_json == original
        assert route.fetch().ok
        route.abort()

    # The second send is accepted, but its response is lost. Polling must clear
    # the mounted form as well as the in-memory retry ID and draft.
    page.route(pattern, lose_ack, times=1)
    page.click("#composer .continue .solid")
    page.wait_for_selector('#cards .user-message:has-text("补充要求")')
    assert not page.input_value("#composer textarea") and page.is_disabled("#composer .solid")
    assert "未确认" not in page.inner_text("#composer")
    steer = send(action="claim", sessions=[sid], running_id=job["id"])["job"]
    assert steer["id"] == original["id"]
    assert steer["text"] == "补充要求" and steer["permission_mode"] == "inherit"
    check_proof(steer, "steer", job["id"])
    send(action="receipt", id=steer["id"], status="completed")
    result = post("Project B", sid, job_id=job["id"], **INHERIT)
    page.click("#chatRefresh")
    page.wait_for_selector(f'article.turn[data-id="{result["id"]}"]')
    assert "用时" in page.inner_text("#threadTask .task-time")
    assert page.locator("article.turn").evaluate_all("xs=>xs.map(x=>x.dataset.id)") == [
        start["id"],
        result["id"],
    ]
    timeline = page.locator("#cards .agent-text, #cards .user-message").all_text_contents()
    assert len(timeline) == 4
    assert "测试报告" in timeline[0] and text in timeline[1]
    assert "补充要求" in timeline[2] and "测试报告" in timeline[3]
    assert page.locator("#threadBar .permission-mode.inherit").count() == 1
    assert page.locator("#composer .continue:visible").count() == 1
    assert page.is_hidden("#composer .project-verify")
    latest = page.locator("article.turn .agent-text .markdown").last
    assert latest.locator("ol > li").count() == 2
    assert latest.locator("ol ul li").count() == 1
    assert latest.locator("hr").count() == 1
    assert latest.locator("table").last.locator("tbody td").first.inner_text() == "A|B"
    assert latest.locator(".code-block .copy").count() == 1
    assert not latest.locator("img").count()
    check_math(latest)
    check_widths(page)
    page.click("#exitThread")
    page.wait_for_selector("article.focused")
    page.wait_for_selector("article .next-turn")
    page.locator("article:visible .notice-more").first.click()
    page.locator("article:visible .archive").first.click()
    page.wait_for_selector('#message:has-text("已移至归档")')
    page.click("#archived")
    page.wait_for_selector("article:visible .archive", state="attached")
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
    check_widths(page)
    page.click("#account summary")
    page.wait_for_selector("#accountData .account-name")
    page.fill('input[placeholder="新用户名称"]', "Guest")
    page.click('button:has-text("生成邀请码")')
    page.wait_for_selector("#codeResult")
    code = page.locator("#codeResult pre").text_content()
    assert code.startswith("an_invite_")
    check_widths(page)
    page.click("#logout")
    page.wait_for_selector("#intro")
    assert page.evaluate("keyTransaction(store => store.count())") == 0
    page.fill("#token", code)
    page.click("#loginSubmit")
    page.click("#continueLogin")
    page.wait_for_selector("#openInbox")
    if page.is_visible("#directory"):
        assert not page.locator("#directory .session-row").count()
        page.click("#openInbox")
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


def history_smoke(page, origin, tokens, http):
    """Real service and phone UI. A synthetic bridge serves only explicit requests."""

    def send(**data):
        return post_api(http, origin, "messages", tokens["agent"], **data)

    def claim():
        return send(
            action="history_claim",
            source="School",
            projects=[dict(project="EvoCell", prompts=True)],
        )["job"]

    def click(label):
        page.locator("#historyDialog[open], #manageDialog[open]").get_by_role(
            "button", name=label
        ).first.click()

    def check_sheet():
        page.wait_for_selector("#historyDialog[open]")
        assert page.evaluate(
            "document.getElementById('historyDialog').scrollWidth <= document.getElementById('historyDialog').clientWidth + 1"
        )

    def request(label, kind):
        with page.expect_response(
            lambda r: (
                r.url.endswith("preferences")
                and r.request.method == "POST"
                and r.request.post_data_json.get("action") == "history_request"
            )
        ) as result:
            click(label)
        assert result.value.ok
        job = claim()
        assert job["kind"] == kind
        return job

    def complete(job, **batch):
        send(action="history_batch", id=job["id"], **batch)
        send(action="history_finish", id=job["id"], status="completed")

    def manage():
        page.click("#threadMore")
        click("管理云端记录")
        page.wait_for_selector(".record-details")

    assert claim() is None
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(8000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#deviceRows .device-row")
    page.click("#projectRows .project-row")
    assert claim() is None
    page.click("#findLocal")
    assert not page.is_checked(".include-input input")
    job = request("查找对话", "discover")
    assert job["titles"] and not job["prompts"]
    t = int(time.time()) - 40 * 86400
    session = "a" * 32
    name = "Atlas61 长对话 <b>第二阶段</b>"
    entries = [dict(id=str(uuid4()), session=session, updated=t, title=name)]
    entries.extend(
        dict(id=str(uuid4()), session=uuid4().hex, updated=t - i, title=f"测试项目 {i}")
        for i in range(1, 130)
    )
    complete(job, entries=entries)
    page.wait_for_selector(".discovery-search input")
    assert page.locator(".discovery-choices button").count() == 130
    assert not page.locator(".discovery-choices b b").count()
    page.fill(".discovery-search input", "atlas61")
    assert page.locator(".discovery-choices button:visible").count() == 1
    assert claim() is None
    page.click(".device-choices button:visible")
    assert page.inner_text(".source-label b") == name
    job = request("开始同步", "sync")
    send(action="history_finish", id=job["id"], status="failed", error="not_found")
    page.wait_for_selector("#historyError:visible")
    check_sheet()
    assert "找不到原对话" in page.inner_text("#historyError")
    assert "请检查电脑端项目授权" not in page.inner_text("#historyDialog")
    click("查找电脑端对话")
    assert claim() is None
    page.check(".include-input input")
    job = request("查找对话", "discover")
    assert job["titles"] and job["prompts"]
    complete(job, entries=[dict(id=str(uuid4()), session=session, updated=t, preview="最早的问题")])
    page.wait_for_selector(".discovery-choices button")
    assert "最早的问题" in page.inner_text(".discovery-choices button")
    page.click(".device-choices button")
    check_sheet()
    assert not page.is_checked(".include-input input")
    page.click(".range-choice[value='-1']")
    check_sheet()
    assert page.locator(".history-dates input").count() == 2
    page.click(".range-choice[value='30']")
    page.check(".include-input input")
    job = request("开始同步", "sync")
    assert job["prompts"] and job["limit"] == 30 and job["session"] == session
    turns = [
        dict(
            id=str(uuid4()),
            created_at=t - i * 60,
            desktop_prompt=f"第{23 - i}轮提问",
            full_text=rf"回答 {23 - i}。 \(\frac{{a}}{{b}}\)",
        )
        for i in range(23)
    ]
    complete(job, turns=turns)
    click("查看对话")
    page.wait_for_selector("#cards .source-history")
    expect(page.locator("mfrac")).to_have_count(20, timeout=30000)
    assert page.locator("mfrac").count() == 20
    assert not page.locator("#composer textarea").count()
    page.click("#older")
    page.wait_for_selector("#importOlder")
    assert page.locator("#cards .turn").count() == 23
    page.click("#chatRefresh")
    page.wait_for_timeout(350)
    assert page.locator("#cards .turn").count() == 23
    check_widths(page)
    manage()
    click("选择消息")
    page.locator(".select-line").nth(0).click()
    page.locator(".select-line").nth(1).click()
    click("删除所选 2 条")
    check_sheet()
    click("确认删除")
    page.wait_for_selector("#historyDialog", state="hidden")
    page.wait_for_selector("#cards .source-history")
    assert "第23轮提问" not in page.inner_text("#cards")
    manage()
    click("清空云端记录")
    click("确认清空")
    page.wait_for_selector("#empty:not([hidden])")
    assert page.locator("#cards .turn").count() == 0
    assert claim() is None
    page.click("#importOlder")
    job = request("开始同步", "sync")
    assert job["limit"] == 10 and not job["prompts"]
    complete(
        job,
        turns=[
            dict(id=r["id"], created_at=r["created_at"], full_text=r["full_text"])
            for r in turns[:10]
        ],
    )
    click("查看对话")
    page.wait_for_selector("#cards .source-history")
    assert page.locator("#cards .desktop-prompt").count() == 0
    assert page.locator("#cards mfrac").count() == 10
    page.click("#exitThread")
    page.wait_for_selector("#sessionRows .session-row")
    page.click("#settings")
    page.click("#storageSettings")
    page.wait_for_selector(".storage-summary")
    check_sheet()
    for text in ("School", "EvoCell", "10 轮"):
        click(text)
    page.wait_for_selector(".record-details")
    click("清理历史缓存")
    click("确认删除")
    page.wait_for_selector(".storage-summary")
    assert page.locator(".storage-summary strong").inner_text() == "0 B"
    assert not errors, errors
    print(
        "PASS project discovery, opt-in prompts, paging, mobile selection, clear, restore and storage"
    )


def recovery_smoke(page, origin, tokens, http):
    """Recover a timed-out phone turn without replaying its original prompt."""
    source, project, session = "School", "Project C", uuid4().hex

    def send(**data):
        return post_api(http, origin, "messages", tokens["agent"], **data)

    def claim():
        return send(
            action="history_claim", source=source, projects=[dict(project=project, prompts=False)]
        )["job"]

    def request(label, kind):
        with page.expect_response(
            lambda r: (
                r.url.endswith("/preferences")
                and r.request.method == "POST"
                and r.request.post_data_json.get("action") == "history_request"
            )
        ) as result:
            sheet.get_by_role("button", name=label, exact=True).click()
        response = result.value
        assert response.ok, response.text()
        job = claim()
        assert job["kind"] == kind and job["session"] == session
        if kind == "recover":
            assert job["recover_id"] == phone["id"]
            assert response.request.post_data_json == dict(
                action="history_request",
                kind="recover",
                source=source,
                project=project,
                device="owner",
                session=session,
                recover_id=phone["id"],
            )
        return job["id"]

    assert claim() is None
    send(
        id=str(uuid4()),
        source=source,
        project=project,
        session=session,
        kind="notify",
        category="stop",
        title="Codex 已回复",
        body="第一轮",
        full_text="第一轮回答",
        can_reply=True,
        **INHERIT,
    )
    errors, requests = [], []
    page.on("pageerror", lambda err: errors.append(err))
    page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/reply") else None)
    page.set_default_timeout(10000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#recentRows .session-row")
    prompt = "请整理本次测试结果"
    page.fill("#composer textarea", prompt)
    page.set_viewport_size(dict(width=390, height=488))
    page.click("#composer .verify-open")
    page.fill("#composer .project-verify input", CODE)
    page.keyboard.press("Escape")
    assert page.input_value("#composer textarea") == prompt
    assert not requests and page.is_disabled("#composer .solid")
    unlock_composer(page)
    assert not requests and page.input_value("#composer textarea") == prompt
    page.click("#composer .continue .solid")
    page.wait_for_selector(".user-status.queued")
    phone = send(action="claim", sessions=[session])["job"]
    assert phone["text"] == prompt
    send(action="receipt", id=phone["id"], status="running")
    send(
        action="receipt",
        id=phone["id"],
        status="failed",
        error="等待超过 10 分钟，请在原终端查看，任务可能仍在执行。",
    )
    page.click("#chatRefresh")
    page.wait_for_selector("#composer .recover-turn")
    assert page.is_visible(".user-status.failed") and not page.locator("#composer textarea").count()
    page.click("#chatRefresh")
    page.wait_for_selector('#message:has-text("刷新云端")')
    toast = page.locator("#message").bounding_box()
    assert (
        toast["y"] + toast["height"] <= page.locator("#composer .recover-turn").bounding_box()["y"]
    )
    assert claim() is None
    check_widths(page)
    sheet = page.locator("#historyDialog[open]")
    page.click("#composer .recover-turn")
    assert prompt in sheet.inner_text() and "不会重发" in sheet.inner_text()
    check_widths(page)
    page.click("#historyClose")
    assert claim() is None

    # An empty read-only import cannot be mistaken for a recovered reply.
    page.click("#importOlder")
    jid = request("开始同步", "sync")
    send(action="history_finish", id=jid, status="completed")
    sheet.get_by_text("没有可同步", exact=False).wait_for()
    sheet.get_by_role("button", name="从电脑找回回答").click()
    assert claim() is None
    jid = request("确认找回", "recover")
    send(action="history_finish", id=jid, status="failed", error="not_ready")
    page.wait_for_selector("#historyError:visible")
    assert "已找回" not in sheet.inner_text() and page.is_visible(".user-status.failed")
    sheet.get_by_role("button", name="同步历史记录").click()

    # A verified historical link replaces the old red failure without
    # treating a read-only cache as an active phone reply.
    recovered = str(uuid4())
    jid = request("开始同步", "sync")
    send(
        action="history_batch",
        id=jid,
        turns=[
            dict(
                id=recovered,
                created_at=int(time.time()),
                past_reply_id=phone["id"],
                full_text=r"已找回公式 $\frac{1}{2}$",
            )
        ],
    )
    send(action="history_finish", id=jid, status="completed")
    sheet.get_by_role("button", name="查看对话", exact=True).click()
    page.wait_for_selector('#threadTask [data-state="stored"]')
    page.wait_for_selector('#composer .recover-turn:has-text("恢复本轮续聊")')
    assert "已从历史找回回答" in page.inner_text(".user-status.stored")
    assert "等待超过" not in page.inner_text("#cards")
    assert not page.locator("#composer textarea, .user-status.failed").count()
    assert page.locator("#cards .source-history").count() == 1
    page.click("#composer .recover-turn")
    jid = request("确认恢复", "recover")
    page.click("#historyClose")
    page.click("#composer .recover-turn")
    page.wait_for_selector("#historyDialog .history-progress")
    assert claim() is None
    send(
        action="history_batch",
        id=jid,
        turns=[
            dict(
                id=recovered,
                created_at=int(time.time()),
                recover_id=phone["id"],
                full_text=r"已找回公式 $\frac{1}{2}$",
            )
        ],
    )
    sheet.get_by_role("button", name="查看回答", exact=True).click()
    page.wait_for_selector(f'.turn[data-id="{recovered}"] mfrac')
    page.wait_for_selector('#threadTask [data-state="completed"]')
    page.wait_for_selector("#composer textarea")
    assert not page.locator(".recover-turn,.user-status.failed").count()
    assert page.locator("#cards .user-message").all_text_contents() == [prompt]
    assert page.locator("#cards .agent-text").count() == 2
    assert page.is_visible("#threadPermission .inherit")
    assert len(requests) == 1 and send(action="claim", sessions=[session])["job"] is None

    # A later desktop reply stays the live target. The missing answer is read-only.
    page.fill("#composer textarea", "核对上一次结果")
    page.click("#composer .continue .solid")
    page.wait_for_selector(".user-status.queued")
    older = send(action="claim", sessions=[session])["job"]
    send(action="receipt", id=older["id"], status="running")
    send(action="receipt", id=older["id"], status="failed", error="回执超时")
    latest = str(uuid4())
    send(
        id=latest,
        source=source,
        project=project,
        session=session,
        kind="notify",
        category="stop",
        title="Codex 已回复",
        body="后续回答",
        full_text="电脑上更新的一轮",
        can_reply=True,
        **INHERIT,
    )
    page.click("#chatRefresh")
    page.wait_for_selector(f'.turn[data-id="{latest}"]')
    page.click("#importOlder")
    jid = request("开始同步", "sync")
    linked = str(uuid4())
    send(
        action="history_batch",
        id=jid,
        turns=[
            dict(
                id=linked,
                created_at=int(time.time()),
                past_reply_id=older["id"],
                full_text="补回旧回答",
            )
        ],
    )
    send(action="history_finish", id=jid, status="completed")
    sheet.get_by_text("已从历史找回回答", exact=False).wait_for()
    assert not sheet.get_by_text("恢复本轮续聊", exact=True).count()
    sheet.get_by_role("button", name="查看对话", exact=True).click()
    page.wait_for_selector(".user-status.stored")
    assert page.locator(".turn").evaluate_all("els=>els.slice(-3).map(e=>e.dataset.id)") == [
        recovered,
        linked,
        latest,
    ]
    assert (
        page.is_visible("#composer textarea")
        and not page.locator(".recover-turn,.user-status.failed").count()
    )
    assert len(requests) == 2
    assert claim() is None and not errors, errors
    page.close()


def loopback(page, check=None, *, web_push=False):
    http = build_opener(ProxyHandler({}))
    with TemporaryDirectory() as tmp, socket.socket() as sock:
        env = dict(
            os.environ,
            AGENTNOTE_HOME=str(Path(tmp) / "data"),
            AGENTNOTE_PROXY="0",
            AGENTNOTE_SENDERS="127.0.0.1",
        )
        out = subprocess.check_output(
            [sys.executable, "-IB", "server/admin.py", "init"]
            + (["--email", "demo@example.org"] if web_push else []),
            text=True,
            cwd=ROOT,
            env=env,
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
            (check or conversation_smoke)(page, origin, tokens, http)
        finally:
            # Close this fixture's live reads before waiting for graceful
            # shutdown. Other loopback servers can share a browser context.
            for tab in page.context.pages:
                if tab.url.startswith(origin + "/") and not tab.is_closed():
                    tab.close()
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
            timing_smoke(browser.new_page(is_mobile=True, service_workers="block"))
            if args.conversations or all(
                importlib.util.find_spec(name) for name in ("fastapi", "uvicorn", "pywebpush")
            ):
                loopback(context.new_page(), directory_smoke)
                loopback(context.new_page(), organization_smoke)
                loopback(context.new_page(), live_prompt_smoke)
                loopback(context.new_page(), history_smoke)
                loopback(context.new_page(), recovery_smoke)
                loopback(context.new_page())
                print(
                    "PASS loopback directory, pins, rename, live prompts, timing, recovery, chat, pagination, "
                    "full text, steering, archive, invites and pairing"
                )
        finally:
            browser.close()
    print("PASS mobile inbox, preferences, conflicts, reply, simulated push and logout")


if __name__ == "__main__":
    main()

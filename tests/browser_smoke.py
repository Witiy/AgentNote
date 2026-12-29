"""Offline browser checks for AgentNote. Run from the repository root.

    python -m pip install playwright
    python -m playwright install chromium
    python tests/browser_smoke.py

To use an existing browser, set CHROMIUM_PATH to its executable. Add --screenshots
to refresh the two example screenshots in docs/images. All API calls, notification
permissions, push subscriptions and displayed data are simulated locally.
"""

import argparse
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
ORIGIN = "https://agentnote.example.invalid"
NOW = datetime.fromisoformat("2026-05-20T16:32:00+08:00")
SECONDS = int(NOW.timestamp())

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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", action="store_true")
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
        finally:
            browser.close()
    print("PASS mobile inbox, preferences, conflicts, reply, simulated push and logout")


if __name__ == "__main__":
    main()

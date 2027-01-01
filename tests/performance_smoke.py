"""Check opt-in incremental sync, recovery and per-phone local state on a loopback app."""

import os
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import CODE, NOW, SECONDS, loopback, post_api, wait_until  # noqa: E402


def performance(page, origin, tokens, http):
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(7000)
    mid = str(uuid4())
    answer = "保留原文，仅在当前页复用。\n\n" * 100 + "结尾标记"
    post_api(
        http,
        origin,
        "messages",
        tokens["agent"],
        id=mid,
        kind="notify",
        category="stop",
        source="学习电脑",
        project="图表整理",
        session="p" * 24,
        title="回合结束",
        body="已完成。",
        full_text=answer,
        can_reply=True,
    )
    post_api(http, origin, "preferences", tokens["phone"], action="mark", id=mid, read=True)
    page.clock.install(time=NOW)
    page.clock.pause_at((SECONDS + 86400) * 1000)
    # This portion exercises the original polling schedule behind a proxy
    # without long-poll support. The real live channel has a separate smoke.
    page.route("**/api/inbox?watch=*", lambda route: route.abort())
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.check("#remember")
    page.click("#loginSubmit")
    page.wait_for_selector("#recentRows .session-row")
    wait_until(page, "liveWatch?.fallback", polling=20)
    inbox = []
    page.on(
        "request", lambda req: inbox.append(req.url) if "/api/inbox?catalog" in req.url else None
    )
    for delay in (15000, 30000, 60000):
        count = len(inbox)
        page.clock.run_for(delay - 1000)
        assert len(inbox) == count
        with page.expect_response(lambda r: "catalog=1" in r.url) as response:
            page.clock.run_for(1000)
        data = response.value.json()
        assert data.get("unchanged") and "items" not in data and "catalog" not in data
        assert len(inbox) == count + 1

    def enter_chat():
        with page.expect_response(lambda r: "chat=1" in r.url) as response:
            page.click("#recentRows .session-row")
        page.wait_for_selector("#composer textarea")
        page.clock.run_for(40)
        row = response.value.json()["items"][0]
        assert row["full_text"] == answer and row["text_tag"]
        return response.value.url

    url = enter_chat()
    editor = page.locator("#composer textarea")
    plain = page.request.get(url, headers={"Authorization": "Bearer " + tokens["phone"]}).json()
    assert plain["items"][0]["full_text"] == answer and "view_tag" not in plain
    tag = page.evaluate("viewTag")
    assert page.request.get(url, headers={"X-AgentNote-View": f"v1;{tag};"}).status == 401
    rendered = page.locator(".agent-text").element_handle()
    post_api(
        http, origin, "preferences", tokens["phone"], action="organize", id=mid, title="新标题"
    )
    with page.expect_response(lambda r: "chat=1" in r.url) as changed:
        page.click("#chatRefresh")
    row = changed.value.json()["items"][0]
    assert row["text_tag"] and "full_text" not in row
    page.locator("#threadName", has_text="新标题").wait_for()
    assert rendered.evaluate("node => node.isConnected && node.textContent.includes('结尾标记')")
    editor.fill(CODE)
    assert CODE not in page.evaluate("JSON.stringify([sessionStorage, localStorage])")
    editor.fill("未发送的追问")
    page.evaluate("window.scrollTo(0, 450)")
    page.clock.run_for(500)
    stored = page.evaluate("JSON.stringify(localStorage)")
    assert "未发送的追问" in stored and "结尾标记" not in stored
    page.reload()
    editor.wait_for()
    page.clock.run_for(60)
    assert editor.input_value() == "未发送的追问" and abs(page.evaluate("window.scrollY") - 450) < 5

    page.route("**/api/inbox?chat=*", lambda route: route.abort(), times=1)
    page.click("#chatRefresh")
    page.wait_for_selector("#offline")
    with page.expect_response(lambda r: "chat=1" in r.url):
        page.evaluate("window.dispatchEvent(new Event('online'))")
    page.wait_for_selector("#offline", state="hidden")
    assert editor.input_value() == "未发送的追问"
    # The same account paired with a second credential sees identical turns.
    # Its composer must never inherit the first phone's text.
    code = post_api(
        http, origin, "preferences", tokens["phone"], action="pair", role="phone", name="平板"
    )["code"]
    other = post_api(http, origin, "preferences", code, action="exchange")["token"]
    page.evaluate("value => sessionStorage.setItem('agentnote.phone', value)", other)
    page.reload()
    editor.wait_for()
    page.clock.run_for(60)
    assert editor.input_value() == ""
    page.evaluate("sessionStorage.removeItem('agentnote.phone')")
    page.reload()
    editor.wait_for()
    page.clock.run_for(60)
    assert editor.input_value() == "未发送的追问"
    page.click("#exitThread")
    page.click("#settings")
    page.click("#logout")
    page.wait_for_selector("#token")
    assert "未发送的追问" not in page.evaluate("JSON.stringify(localStorage)")
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(
            viewport=dict(width=390, height=844),
            is_mobile=True,
            has_touch=True,
            service_workers="block",
        )
        loopback(page, performance)
        browser.close()
    print("PASS incremental polling, idle backoff, reconnect, draft and reading recovery, logout")

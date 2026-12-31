"""Loopback exercise of foreground event sharing, offline shell and explicit copies."""

import os
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import loopback, post_api  # noqa:E402


def check(page, origin, tokens, http):
    context = page.context
    errors = []
    requests = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    context.on("request", lambda req: requests.append(req.url))
    page.set_default_timeout(7000)

    def message(text, session="a"):
        mid = str(uuid4())
        post_api(
            http,
            origin,
            "messages",
            tokens["agent"],
            id=mid,
            kind="notify",
            category="stop",
            source="演示",
            title="测试",
            project="本机",
            body=text,
            full_text=text + "。这是离线阅读内容。",
            session=session * 24,
            can_reply=True,
        )
        return mid

    message("第一份报告")
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.check("#remember")
    page.click("#loginSubmit")
    page.wait_for_selector("#recentRows .session-row")
    page.evaluate("async () => {await navigator.serviceWorker.ready;}")
    assert page.evaluate("!!navigator.serviceWorker.controller")
    other = context.new_page()
    other.set_default_timeout(7000)
    other.goto(origin)
    other.wait_for_selector("#recentRows .session-row")
    other.wait_for_function("!!liveWatch")
    assert len([u for u in requests if "?watch=" in u]) == 1, requests
    message("另一份报告", "b")
    for tab in (page, other):
        tab.locator("#recentRows .session-row", has_text="另一份报告").wait_for(timeout=3200)
    other.close()
    page.locator("#recentRows .session-row", has_text="第一份报告").first.click()
    page.wait_for_selector("#composer textarea")
    page.click("#threadMore")
    page.locator("#historyActions").get_by_text("离线保存", exact=True).click()
    page.locator("#message", has_text="已保存到").wait_for()
    page.click("#exitThread")
    page.click("#settings")
    page.click("#offlineShelf")
    page.locator("#historyContent .tool-row", has_text="第一份报告").wait_for()
    urls = page.evaluate(
        "async()=> (await Promise.all((await caches.keys()).map(async n=>(await(await caches.open(n)).keys()).map(r=>r.url)))).flat()"
    )
    assert urls and all("/api/inbox" not in u and "/api/preferences" not in u for u in urls), urls
    context.set_offline(True)
    try:
        page.reload()
        page.click("#offlineStartup")
        page.locator("#historyContent .tool-row", has_text="第一份报告").click()
        page.locator("#historyContent .agent-text").wait_for()
        assert "这是离线阅读内容" in page.inner_text("#historyContent")
        assert page.locator("#historyDialog textarea").count() == 0
        page.click("#historyClose")
    finally:
        context.set_offline(False)
    page.click("#retrySaved")
    page.wait_for_selector("#recentRows .session-row")
    page.click("#settings")
    page.click("#logout")
    page.wait_for_selector("#token")
    page.wait_for_function(
        "async () => (await shelfTransaction('readonly',store=>store.count()))===0"
    )
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        loopback(
            b.new_context(
                viewport=dict(width=390, height=844), is_mobile=True, has_touch=True
            ).new_page(),
            check,
        )
        b.close()
    print("PASS shared foreground events, private offline snapshot, cold cache and logout")

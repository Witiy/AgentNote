"""Verify scoped settings, draft preservation and quota on synthetic phone and desktop views."""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import INHERIT, MOCK_BROWSER, NOW, ORIGIN, SECONDS, Fixture  # noqa: E402


def check(page):
    fixture = Fixture()
    current = dict(device="owner", source="实验室", project="图表分析")
    other = dict(current, source="工作站")
    node = dict(
        source="实验室",
        stamp=SECONDS,
        device="owner",
        node="abcdef012345",
        online=True,
        daemon=True,
        quota=dict(
            kind="chatgpt",
            initial="a",
            plan="pro",
            sampled=SECONDS,
            primary=dict(minutes=180, remaining=60),
            secondary=dict(minutes=10080, remaining=8, reset=SECONDS + 86400),
        ),
    )
    mobile = dict(sync=True, reply=True, expanded=False, retention=7, preview="generic", rules=[])
    mobile_writes = []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.path == "/api/inbox":
            return route.fulfill(
                json=dict(
                    server_now=SECONDS,
                    version="0.15.0",
                    items=[],
                    catalog=[],
                    bridges=[node],
                    create_projects=[
                        dict(
                            **current, access="readonly", permission_mode="readonly", epoch="1" * 32
                        ),
                        dict(**other, access="workspace", epoch="2" * 32, **INHERIT),
                    ],
                    history_projects=[dict(**other, prompts=True)],
                )
            )
        if url.path == "/api/preferences":
            if url.query == "mobile=1":
                return route.fulfill(json=mobile)
            if req.method == "POST" and req.post_data_json.get("action") == "mobile":
                mobile_writes.append(req.post_data_json)
                mobile.update({k: req.post_data_json[k] for k in mobile})
                return route.fulfill(json=mobile)
        return fixture.serve(route)

    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(6000)
    page.add_init_script(MOCK_BROWSER)
    page.clock.set_fixed_time(NOW)
    page.route("**/*", serve)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.click("#quotaRing")
    text = page.inner_text("#ringDetails")
    assert all(s in text for s in ("ChatGPT Pro", node["node"], "3 小时限额", "每周限额", "采集于"))
    assert "5 小时" not in text
    page.keyboard.press("Escape")
    page.wait_for_selector("#ringDetails", state="detached")

    page.locator("#deviceRows .device-row", has_text=current["source"]).click()
    page.click("#projectRows .project-row")
    page.click("#settings")
    page.wait_for_selector("#prefs")
    page.click("#master")
    page.click("#mobile summary")
    page.wait_for_selector("#mobilePrefs")
    scope = page.inner_text("#projectScope")
    assert "实验室 / 图表分析" in scope and "只读" in scope
    assert "可写入工作区" not in scope and "历史" not in scope
    page.click("#expandDefault")
    page.click("#displayPrefs summary")
    page.wait_for_selector("#displayTheme")
    assert page.is_visible("#mobileChanged") and page.is_visible("#notificationsChanged")
    assert not mobile_writes and not fixture.prefs["revision"]
    assert "当前浏览器" in page.inner_text("#displayPrefs")
    assert page.locator("#settingsIndex > details[open]").count() == 1
    for w in (320, 390, 800, 1280):
        page.set_viewport_size(dict(width=w, height=760))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        link = page.locator("#displayPrefs summary").bounding_box()
        content = page.locator("#displayPrefs .settings-page").bounding_box()
        if w >= 800:
            assert content["x"] >= link["x"] + link["width"]
        else:
            assert content["y"] >= link["y"] + link["height"]
    page.click("#save")
    page.wait_for_selector("#save:disabled:has-text('已保存')")
    assert page.is_hidden("#mobileChanged") and page.is_hidden("#notificationsChanged")
    assert len(mobile_writes) == 1 and mobile["expanded"]
    assert not fixture.prefs["enabled"] and fixture.prefs["revision"] == 1
    page.click("#codexQuota summary")
    page.wait_for_selector("#quotaRows progress.low")
    page.click("#back")
    assert not page.text_content("#quotaRows") and not page.text_content("#projectScope")
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        check(
            browser.new_page(
                viewport=dict(width=390, height=844),
                locale="zh-CN",
                timezone_id="Asia/Shanghai",
                service_workers="block",
            )
        )
        browser.close()
    print("PASS settings scope, quota periods, draft preservation, layout and cleanup")

"""Mobile account display using fictional data only."""

import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import MOCK_BROWSER, ORIGIN, SECONDS, Fixture, check_widths

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
    width = int(os.getenv("QUOTA_WIDTH", "390"))
    page = browser.new_page(
        viewport=dict(width=width, height=844),
        locale="zh-CN",
        is_mobile=True,
        has_touch=True,
        timezone_id="Asia/Shanghai",
        service_workers="block",
    )
    page.set_default_timeout(5500)
    fixture = Fixture()
    quota = dict(
        kind="chatgpt",
        initial="a",
        plan="pro",
        sampled=SECONDS,
        primary=dict(minutes=300, remaining=76, reset=SECONDS + 6500),
        secondary=dict(minutes=10080, remaining=9, reset=SECONDS + 220000),
    )
    node = dict(
        source="科研服务器",
        stamp=SECONDS,
        device="owner",
        node="0123456789ab",
        online=True,
        daemon=True,
        quota=quota,
    )
    nodes = [node]
    failed = False

    def serve(route):
        if "/api/inbox?catalog=1" in route.request.url:
            if failed:
                return route.fulfill(status=503, json={})
            return route.fulfill(
                json=dict(
                    bridges=nodes,
                    server_now=SECONDS,
                    items=fixture.items,
                    version="0.12.0",
                    catalog=[
                        dict(
                            device="owner",
                            source="科研服务器",
                            project="RNA-seq",
                            session="a" * 24,
                            title="检查差异表达分析结果",
                            updated=SECONDS - 120,
                            created_at=SECONDS - 120,
                            count=2,
                            category="stop",
                            task="completed",
                            status="notice",
                        )
                    ],
                )
            )
        return fixture.serve(route)

    page.add_init_script(MOCK_BROWSER)
    page.route("**/*", serve)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#quotaRing")
    assert page.inner_text("#quotaRing").strip() == "A"
    assert page.locator("#quotaArc").get_attribute("stroke-dasharray") == "76 100"
    assert not page.locator("#ringDetails").count()
    assert not page.locator("#quotaRing").get_attribute("title")
    if os.getenv("RING_PREVIEW"):
        page.screenshot(path="/mnt/data/AgentNote-Circle.png")
    page.click("#quotaRing")
    page.wait_for_selector("#ringDetails progress.low")
    assert all(t in page.inner_text("#ringDetails") for t in ("ChatGPT Pro", "76%", "9%", "重置"))
    if os.getenv("RING_PREVIEW"):
        page.screenshot(path="/mnt/data/AgentNote-Circle-Open.png")
    page.click(".ring-sheet button")
    page.wait_for_selector("#ringDetails", state="detached")
    page.set_viewport_size(dict(width=width, height=720))
    box = page.locator("#quotaRing").bounding_box()
    assert box["x"] < 30 and box["y"] > 620
    page.emulate_media(color_scheme="dark")
    page.click("#quotaRing")
    page.wait_for_selector("#ringDetails progress.low")
    assert page.evaluate("innerWidth") <= width
    assert page.locator(".ring-sheet").bounding_box()["width"] <= width
    assert page.locator("#quotaRing").get_attribute("aria-expanded") == "true"
    if os.getenv("RING_PREVIEW"):
        page.screenshot(path="/tmp/darkusage.png")
    check_widths(page)
    page.emulate_media(color_scheme="light")
    page.click(".ring-sheet button")
    page.set_viewport_size(dict(width=width, height=844))
    # The newest node may have crossed its reset while another is still valid.
    other = dict(
        node,
        node="bbbbbbbbbbbb",
        quota=dict(quota, sampled=SECONDS + 1, primary=dict(remaining=2, reset=SECONDS - 1)),
    )
    nodes.append(other)
    page.click("#dirRefresh")
    page.click("#quotaRing")
    page.wait_for_selector("#ringDetails:has-text('bbbbbbbbbbbb')")
    assert page.locator("#quotaArc").get_attribute("stroke-dasharray") == "76 100"
    page.click(".ring-sheet button")
    nodes.pop()
    page.click("#settings")
    page.click("#codexQuota summary")
    page.wait_for_selector("#quotaRows progress.low")
    assert "剩余 76%" in page.inner_text("#quotaRows")
    if os.getenv("QUOTA_PREVIEW"):
        page.screenshot(path=os.environ["QUOTA_PREVIEW"])
    page.set_viewport_size(dict(width=width, height=720))
    node["source"] = "Long" * 10
    nodes.append(dict(node, online=False))
    quota["primary"]["reset"] = SECONDS - 1
    page.click("#refreshQuota")
    page.wait_for_selector("text=等待更新")
    assert page.locator("#quotaRows progress").count() == 1
    check_widths(page)
    failed = True
    page.click("#refreshQuota")
    page.wait_for_selector("#quotaRows:has-text('读取失败')")
    failed = False
    node["quota"] = dict(kind="apiKey", sampled=SECONDS)
    page.click("#refreshQuota")
    page.wait_for_selector("#quotaRows:has-text('API Key')")
    assert page.locator("#quotaRows progress").count() == 0
    page.click("#codexQuota summary")
    page.wait_for_selector("#quotaRows:empty", state="attached")
    browser.close()

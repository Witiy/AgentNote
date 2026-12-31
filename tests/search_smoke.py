"""Find an older turn and save, edit, revisit, and clear its independent snapshot."""

import os
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import check_widths, loopback, post_api  # noqa: E402


def search_favorites(page, origin, tokens, http):
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("dialog", lambda dialog: dialog.accept())
    page.set_default_timeout(7000)
    session = "x" * 24
    mid = str(uuid4())

    def send(message_id, text):
        post_api(
            http,
            origin,
            "messages",
            tokens["agent"],
            id=message_id,
            kind="notify",
            category="stop",
            source="实验室电脑",
            project="图表整理",
            session=session,
            title="回合结束",
            body="已完成",
            full_text=text,
            can_reply=True,
        )

    # More than the per-page character budget, but fewer than the per-minute
    # message limit. The answer and search term must not enter browser storage.
    answer = "第一行\n\n" * 80 + "**关键结果** <img src=bad> [图表](plot.png)"
    send(mid, answer)
    for i in range(5):
        send(str(uuid4()), f"#{i}: " + "x " * 12000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#searchToggle")
    page.fill("#search", "关键结果")
    page.click("#searchText")
    page.wait_for_selector(".text-hit mark")
    assert page.locator(".text-hit mark").inner_text() == "关键结果"
    assert not page.locator(".text-hit img").count()
    check_widths(page)
    page.select_option(".text-filters select[aria-label='全部项目']", label="图表整理")
    page.select_option(".text-filters select[aria-label='全部时间']", value="7")
    with page.expect_response(lambda r: "before=" in r.url):
        page.click(".text-hit")
    row = page.locator(f'.turn[data-id="{mid}"]')
    row.locator(".located-text").wait_for()
    row.locator(".answer-save").click()
    page.get_by_label("标题", exact=True).fill("图表备忘")
    page.get_by_label("备注（选填）").fill("稍后核对")
    page.click("#historyBottom button")
    row.locator('.answer-save[aria-pressed="true"]').wait_for()
    page.click("#threadMore")
    page.get_by_text("搜索本对话", exact=True).click()
    page.fill(".text-search input", "关键结果")
    page.press(".text-search input", "Enter")
    page.wait_for_selector(".text-hit")
    assert page.locator(".text-filters select").count() == 1
    page.click("#historyClose")
    page.click("#exitThread")
    page.click("#openFavorites")
    page.fill(".text-search input", "稍后核对")
    page.click(".text-search button")
    page.locator(".text-hit", has_text="图表备忘").click()
    page.wait_for_selector("#historyContent .markdown strong")
    assert "关键结果" in page.inner_text("#historyContent .markdown")
    check_widths(page)
    page.get_by_role("button", name="编辑", exact=True).click()
    page.get_by_label("标题", exact=True).fill("更新后的标题")
    page.click("#historyBottom button")
    page.locator("#historyContent h3", has_text="更新后的标题").wait_for()
    page.get_by_role("button", name="回到原文").click()
    row.locator('.answer-save[aria-pressed="true"]').wait_for()
    page.click("#threadMore")
    page.get_by_text("删除对话", exact=True).click()
    page.wait_for_selector(".favorite-choice input")
    assert not page.is_checked(".favorite-choice input")
    page.click("#historyBottom .erase-confirm")
    page.click("#openFavorites")
    page.locator(".text-hit", has_text="更新后的标题").click()
    page.get_by_text("原文已清理", exact=False).wait_for()
    assert not page.locator("#historyBottom button").count()
    assert "关键结果" in page.inner_text("#historyContent .markdown")
    page.get_by_role("button", name="取消收藏", exact=True).click()
    page.get_by_text("暂无收藏", exact=False).wait_for()
    stored = page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    assert all(value not in stored for value in ("关键结果", "稍后核对", "更新后的标题"))
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        try:
            loopback(
                browser.new_page(
                    viewport=dict(width=390, height=844),
                    is_mobile=True,
                    locale="zh-CN",
                    service_workers="block",
                ),
                search_favorites,
            )
        finally:
            browser.close()

"""Exercise route, draft and focus ownership in two real, same-profile Chromium pages."""

import os
import re
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import loopback, post_api  # noqa: E402


def workspace(page, origin, tokens, http):
    errors = []
    page.context.on("weberror", lambda e: errors.append(str(e.error)))
    page.context.on("dialog", lambda dialog: dialog.accept())
    page.context.set_default_timeout(6500)
    a, b, c = titles = ["报告校对", "导出排查", "本周进展"]
    message_ids = []
    for index, title in enumerate(titles):
        mid = str(uuid4())
        message_ids.append(mid)
        post_api(
            http,
            origin,
            "messages",
            tokens["agent"],
            id=mid,
            kind="notify",
            category="stop",
            source="演示电脑",
            project="文档",
            session=chr(97 + index) * 24,
            title="回合结束",
            body=title,
            full_text=(title + "已完成。\n\n") * 80,
            can_reply=True,
        )
        post_api(
            http, origin, "preferences", tokens["phone"], action="organize", id=mid, title=title
        )

    def row(title):
        return page.locator("#directory a.session-row", has_text=title)

    def editor(target, title):
        target.locator("#threadName", has_text=title).wait_for()
        field = target.locator("#composer textarea")
        field.wait_for()
        return field

    def check_tabs():
        page.wait_for_selector(".work-tab")
        assert page.locator(".work-tab").count() == 3
        assert page.locator(".work-tab [aria-current]").count() == 1

    def option(title, label):
        page.locator(".work-tab", has_text=title).locator(".tab-action").click()
        page.get_by_text(label, exact=True).click()

    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.check("#remember")
    page.click("#loginSubmit")
    first = row(a).get_attribute("href")
    assert re.fullmatch("/#chat/[0-9a-f]{32}", first)
    row(a).click()
    field = editor(page, a)
    field.fill("第一页草稿")
    page.evaluate("scrollTo(0, 360)")
    page.click("#settings")
    page.click("#back")
    assert field.input_value() == "第一页草稿"
    assert abs(page.evaluate("scrollY") - 360) <= 3
    field.evaluate("(field) => field.setSelectionRange(1, 3)")
    assert page.url == origin.rstrip("/") + first

    row(b).click()
    editor(page, b).fill("第二份草稿")
    assert page.url != origin.rstrip("/") + first
    page.go_back()
    assert editor(page, a).input_value() == "第一页草稿"
    # Also verify the restored selection after the cached page is revalidated.
    for _ in range(100):
        if page.evaluate("thread?.fromCache === false"):
            break
        page.wait_for_timeout(50)
    else:
        raise AssertionError("Conversation did not refresh")
    assert field.evaluate("a => [a.selectionStart,a.selectionEnd]") == [1, 3]
    page.go_forward()
    assert editor(page, b).input_value() == "第二份草稿"
    page.click("#switchBack")
    assert editor(page, a).input_value() == "第一页草稿"
    page.keyboard.press("Control+k")
    page.select_option(".switch-keys select", "shift-k")
    page.keyboard.press("Escape")
    page.keyboard.press("Control+Shift+k")
    page.select_option(".switch-keys select", "k")
    page.fill(".switch-search", c)
    page.press(".switch-search", "Enter")
    editor(page, c)
    check_tabs()
    option(a, "固定标签")
    assert page.locator(".work-tab").first.locator(".tab-choose svg").count()
    option(b, "标签右移")
    assert b in page.locator(".work-tab").last.inner_text()
    option(c, "关闭标签")
    page.click("#threadName")
    page.get_by_text("重新打开上个关闭的对话").click()
    editor(page, c)
    check_tabs()

    option(b, "在旁边打开")
    page.locator("#sideChat .side-turn", has_text=b).wait_for()
    assert page.locator("#composer textarea").count() == 1
    assert page.is_visible("#directory")
    assert page.locator(".tab-split").get_attribute("aria-pressed") == "true"
    side = page.locator("#sideChat textarea")
    assert side.input_value() == "第二份草稿"
    side.fill("并排修改的草稿")
    assert editor(page, c).input_value() == ""
    assert not page.locator("#sideChat :is(.compose-send,.compose-stop,.approval-open)").count()
    page.evaluate("refreshOtherPane()")
    assert side.input_value() == "并排修改的草稿"
    assert side.evaluate("field => document.activeElement === field")
    assert page.evaluate("""() => {
      const box=id=>document.getElementById(id).getBoundingClientRect();
      return box('cards').right < box('sideChat').left && box('cards').width >= 440;
    }""")
    page.set_viewport_size(dict(width=507, height=834))
    page.wait_for_selector("#sideChat", state="hidden")
    assert page.is_hidden("#workTabs")
    page.set_viewport_size(dict(width=1194, height=834))
    page.click(".side-swap")
    assert editor(page, b).input_value() == "并排修改的草稿"
    page.locator("#sideChat .side-turn", has_text=c).wait_for()
    page.get_by_text("关闭并排", exact=True).click()
    assert page.locator(".tab-split").get_attribute("aria-pressed") == "false"
    page.click(".tab-split")
    page.locator("#sideChat .side-turn", has_text=c).wait_for()
    page.click(".tab-split")
    assert page.is_hidden("#sideChat")
    page.click("#toggleDirectory")
    assert page.is_hidden("#directory")
    page.click("#toggleDirectory")
    assert page.is_visible("#directory")
    for width in (320, 390, 760, 390):
        page.set_viewport_size(dict(width=width, height=844))
        page.wait_for_selector("#inbox.split" if width >= 740 else "#inbox:not(.split)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.click("#threadName")
    page.locator(".switch-choice", has_text=a).click()
    assert editor(page, a).input_value() == "第一页草稿"

    page.set_viewport_size(dict(width=1440, height=900))
    with page.context.expect_page() as opened:
        row(a).click(modifiers=["Control"])
    second = opened.value
    other = editor(second, a)
    assert not other.input_value()
    other.fill("其他窗口正在编辑")
    page.reload()
    assert editor(page, a).input_value() == "第一页草稿"
    second.reload()
    assert editor(second, a).input_value() == "其他窗口正在编辑"
    assert page.evaluate("workTab") != second.evaluate("workTab")
    option(a, "其他窗口草稿")
    assert "其他窗口正在编辑" in page.inner_text("#historyContent")
    page.click("#historyClose")
    linked = first + "/" + message_ids[0]
    page.goto(origin.rstrip("/") + linked)
    page.locator(".turn.located-text").wait_for()
    assert editor(page, a).input_value() == "第一页草稿"
    row(b).click()
    editor(page, b)
    renamed = "导出排查已更名"
    post_api(
        http,
        origin,
        "preferences",
        tokens["phone"],
        action="organize",
        id=message_ids[1],
        title=renamed,
    )
    page.click("#chatRefresh")
    page.locator(".work-tab [aria-current]", has_text=renamed).wait_for()
    assert editor(page, renamed).input_value() == "并排修改的草稿"
    assert page.evaluate("notificationRank", message_ids[0]) == 1
    assert second.evaluate("notificationRank", message_ids[0]) == 3
    page.click("#settings")
    assert page.evaluate("notificationRank", message_ids[0]) == 0
    page.click("#logout")
    second.wait_for_selector("#token")
    assert second.is_hidden("#inbox")
    assert "其他窗口正在编辑" not in second.evaluate("JSON.stringify(localStorage)")
    assert not errors, errors
    print(
        "PASS native links, history, scoped drafts, tabs, switching, split view, routing and logout"
    )


if __name__ == "__main__":
    with sync_playwright() as runner:
        browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        try:
            loopback(
                browser.new_page(viewport=dict(width=1440, height=900), service_workers="block"),
                workspace,
            )
        finally:
            browser.close()

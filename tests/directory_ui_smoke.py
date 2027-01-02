"""Check the compact project directory using only fictional records."""

import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import MOCK_BROWSER, NOW, ORIGIN, SECONDS, check_widths  # noqa: E402
from workspace_smoke import Workspace  # noqa: E402


def directory(page):
    fixture = Workspace()
    # A day earlier at 23:32 local time falls within the past 24 hours.
    for index, hours in enumerate([17, 48, 168, 192]):
        fixture.catalog.append(
            dict(
                fixture.catalog[2],
                id=f"past-{index}",
                title=f"记录 {index}",
                session=f"{index:024}",
                created_at=SECONDS - hours * 3600,
            )
        )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script(MOCK_BROWSER)
    page.route("**/*", fixture.serve)
    page.clock.set_fixed_time(NOW)
    page.set_default_timeout(6000)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#recentRows .session-row")
    assert page.locator("#recentRows summary").all_text_contents() == [
        "今天",
        "昨天",
        "过去 7 天",
        "更早",
    ]
    assert page.locator('#recentRows [data-period="昨天"] .session-row').count() == 1
    assert page.locator('#recentRows [data-period="过去 7 天"] .session-row').count() == 2
    assert page.locator("#runningRows .session-row").count() == 1
    assert page.locator("#recentRows .session-row").count() == 6
    assert page.locator("#shortcutRows .project-row").count() == 2
    assert page.locator("#pinnedRows .project-row").count() == 1
    # Loading another page and refreshing must preserve both expanded rows
    # and the collapsed state of other time periods.
    page.click('#recentRows [data-period="昨天"] summary')
    for index in range(12):
        fixture.catalog.append(
            dict(
                fixture.catalog[-1],
                id=f"old-{index}",
                title=f"早期记录 {index}",
                session=f"old{index:021}",
            )
        )
    page.click("#dirRefresh")
    more = page.locator('#recentRows [data-period="更早"] .dir-more')
    more.click()
    assert page.locator("#recentRows .session-row").count() == 18
    fixture.catalog[-1]["title"] = "刷新后的最后一条"
    page.click("#dirRefresh")
    page.locator("#recentRows .session-row", has_text="刷新后的最后一条").wait_for()
    assert page.locator('#recentRows [data-period="昨天"] .session-row').is_hidden()
    check_widths(page)
    page.click("#homeProjects summary")
    assert not page.is_visible("#shortcutRows")
    page.click("#homeProjects summary")
    page.click("#quickCreate")
    # Exactly one row per device/project even with grants and multiple sessions.
    assert page.locator("#historyContent .tool-row").count() == 3
    page.locator("#historyContent .tool-row", has_text="图表分析").filter(has_text="工作站").click()
    page.fill("#startText", "工作站草稿")
    page.click("#historyClose")
    page.click("#quickCreate")
    page.locator("#historyContent .tool-row", has_text="实验室服务器").click()
    assert page.input_value("#startText") == ""
    page.click("#historyClose")
    page.click("#quickFiles")
    assert page.locator("#historyContent .tool-row").count() == 3
    page.locator("#historyContent .tool-row", has_text="实验室服务器").click()
    page.locator("#appFiles .fd-head", has_text="实验室服务器").wait_for()
    page.get_by_role("button", name="关闭文件", exact=True).first.click()
    page.locator("#shortcutRows .project-row", has_text="图表分析").click()
    assert "工作站" in page.inner_text("#dirParent")
    assert not page.is_visible("#quickCreate")
    page.click("#newChat")
    assert page.input_value("#startText") == "工作站草稿"
    page.click("#historyClose")
    page.set_viewport_size(dict(width=1194, height=834))
    page.click("#toggleDirectory")
    assert page.is_visible("#settings svg")
    assert page.is_hidden("#directory")
    assert not errors, errors


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        directory(
            browser.new_page(
                viewport=dict(width=390, height=844),
                timezone_id="Asia/Shanghai",
                locale="zh-CN",
                service_workers="block",
                has_touch=True,
                is_mobile=True,
            )
        )
        browser.close()
    print("Directory groups, shortcuts and scoped drafts passed.")

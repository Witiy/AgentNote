"""Exercise the task list, pending queue and connection checks using fictional records."""

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import (  # noqa: E402
    MOCK_BROWSER,
    NOW,
    ORIGIN,
    SECONDS,
    Fixture,
    check_widths,
)


class Tasks(Fixture):
    def __init__(self):
        super().__init__()
        self.items = self.items[:1]
        self.catalog = []
        for index, (name, state, approval) in enumerate(
            [
                ("训练申请", "approval", "waiting"),
                ("归档变更", "approval", "desktop"),
                ("试验报告", "approval", "waiting"),
                ("已处理", "approval", "handled"),
                ("已提交", "approval", "decided"),
                ("生成图表", "running", None),
                ("核对空文件", "failed", None),
                ("下载校验", "disconnected", None),
                ("每周汇总", "completed", None),
            ]
        ):
            row = dict(
                device="owner",
                source="工作站" if index % 2 else "实验室电脑",
                project="文档" if index in (1, 4, 5, 8) else "报告",
                id=f"turn-{index}",
                session=f"{index:024}",
                title=name,
                task=state,
                approval_status=approval,
                approval_hidden=index == 2,
                created_at=SECONDS - 1200,
                last_heartbeat=SECONDS - 210 if state == "disconnected" else SECONDS - 5,
                started_at=SECONDS - 980,
                approval_at=SECONDS - 889 if approval else None,
                count=1,
            )
            self.catalog.append(row)
            if not row["approval_hidden"]:
                self.items.append(
                    dict(
                        row,
                        category="permission" if approval else "stop",
                        status="notice",
                        body="已提交。" if approval else "请查看报告。",
                        read=True,
                    )
                )
        failed = next(i for i in self.items if i.get("task") == "failed")
        failed["followup"] = dict(
            id="failed-id",
            text="请帮我重新检查报告目录。",
            status="failed",
            created_at=SECONDS - 900,
            error="未确认最后一轮结果。",
            recoverable=True,
        )
        self.online = True
        self.focus = False
        self.focus_writes = []
        self.focus_error = None

    def serve(self, route):
        url = urlsplit(route.request.url)
        if url.path == "/api/preferences" and route.request.method == "POST":
            data = route.request.post_data_json
            if data.get("action") == "check_version":
                assert list(data) == ["action"]
                return route.fulfill(json=dict(stable="0.10.0"))
            if data.get("action") == "device_push":
                assert data["endpoint"] == "https://example.invalid/mock"
                assert set(data) <= {"action", "endpoint", "focus"}
                writing = "focus" in data
                if self.focus_error == ("write" if writing else "read"):
                    return route.fulfill(status=422, json=dict(detail="本机推送偏好不可用"))
                if writing:
                    assert isinstance(data["focus"], bool)
                    self.focus_writes.append(data["focus"])
                    self.focus = data["focus"]
                return route.fulfill(json=dict(focus=self.focus))
        if url.path != "/api/inbox":
            return super().serve(route)
        if not self.online:
            return route.abort()
        query = parse_qs(url.query)
        data = dict(
            server_now=SECONDS,
            version="0.9.9",
            supports_versions=True,
            items=self.items,
            vapid_key="ZmFrZQ",
            supports_device_push=True,
            approval_delivery=dict(status="accepted", at=SECONDS - 17),
            inbox_actions=True,
            history_projects=[self.catalog[6]],
            bridges=[
                dict(
                    device="owner",
                    node="A",
                    version="0.9.9",
                    source="实验室电脑",
                    stamp=SECONDS - 8,
                    online=True,
                    daemon=True,
                    sessions={},
                ),
                dict(
                    device="owner",
                    node="B",
                    source="工作站",
                    stamp=SECONDS - 150,
                    online=False,
                    daemon=False,
                    sessions={},
                ),
            ],
        )
        if "chat" in query:
            entry = next(r for r in self.catalog if r["session"] == query["session"][0])
            assert entry["source"] == query["source"][0]
            data.update(
                conversation=entry, items=[i for i in self.items if i.get("id") == entry["id"]]
            )
        else:
            data.update(catalog=self.catalog)
        return route.fulfill(json=data)


def test_tasks(page, output):
    fixture = Tasks()
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(5500)
    page.add_init_script(MOCK_BROWSER)
    page.route("**/*", fixture.serve)
    page.clock.set_fixed_time(NOW)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#openTasks")

    def snap(name):
        check_widths(page)
        if output:
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / (name + ".png"), scale="css")

    page.click("#openInbox")
    page.click("#pending")
    assert page.inner_text("#count") == "5"
    assert page.locator("#taskBoard .task-entry").count() == 2
    assert page.locator("article:visible").count() == 1
    assert page.locator("#taskIssues .task-entry").count() == 2
    assert "需电脑处理" in page.inner_text("#taskBoard")
    assert "核对申请" in page.inner_text("#taskBoard")
    assert "试验报告" not in page.inner_text("#taskBoard")
    snap("pending")
    page.select_option("#project", "报告")
    page.locator("#taskBoard .task-entry", has_text="训练申请").click()
    page.wait_for_selector("#threadBar")
    assert "训练申请" in page.inner_text("#threadName")
    page.click("#exitThread")
    page.wait_for_selector("#taskBoard")
    assert page.input_value("#project") == "报告"
    assert page.get_attribute("#pending", "aria-pressed") == "true"
    page.click("#openDirectory")
    page.click("#openTasks")
    rows = page.locator("#taskBoard .task-entry")
    assert rows.count() == 8
    assert "已处理" not in page.inner_text("#taskBoard")
    assert page.locator("article:visible").count() == 0
    snap("tasks")
    page.emulate_media(color_scheme="dark")
    page.wait_for_function("getComputedStyle(document.documentElement).colorScheme === 'dark'")
    assert page.evaluate("getComputedStyle(document.body).backgroundColor") == "rgb(21, 24, 23)"
    snap("tasks-dark")
    page.emulate_media(color_scheme="light")
    page.click('[data-gate="approval"]')
    assert rows.count() == 4
    assert "试验报告" in page.inner_text("#taskBoard")
    page.select_option("#taskDevice", label="实验室电脑")
    page.select_option("#taskProject", "报告")
    assert rows.count() == 2
    rows.first.click()
    page.wait_for_selector("#threadBar")
    page.click("#exitThread")
    page.wait_for_selector("#taskBoard")
    assert rows.count() == 2
    page.set_viewport_size(dict(width=1194, height=834))
    page.wait_for_selector("#directory")
    page.click('[data-gate="issues"]')
    assert rows.count() == 1
    rows.first.click()
    page.click("#composer .recover-turn")
    assert "不会重发问题" in page.inner_text("#historyContent")
    assert not fixture.actions
    page.click("#historyClose")
    page.click("#exitThread")
    page.wait_for_selector("#taskBoard")
    assert rows.count() == 1
    page.select_option("#taskDevice", "")
    assert rows.count() == 2
    page.locator("#taskBoard .task-entry", has_text="下载校验").click()
    page.wait_for_selector("#composer .chat-state")
    assert page.is_hidden("#composer .retry-turn")
    page.click("#exitThread")
    page.wait_for_selector("#taskBoard")
    page.select_option("#taskProject", "")
    page.click('[data-gate="all"]')
    assert rows.count() == 8
    if output:
        page.screenshot(path=output / "tasks-wide.png", scale="css")
    page.click("#openInbox")
    page.click("#pending")
    fixture.catalog[0]["approval_status"] = "handled"
    page.click("#refresh")
    page.locator("#count", has_text="4").wait_for()
    assert "训练申请" not in page.inner_text("#taskBoard")
    page.click("#settings")
    page.wait_for_selector("#prefs")
    page.click("#displayPrefs summary")
    page.select_option("#displayTheme", "dark")
    page.select_option("#displaySize", "xl")
    page.select_option("#displayWidth", "narrow")
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"
    assert page.eval_on_selector("#displaySample", "e => getComputedStyle(e).fontSize") == "21px"
    assert page.evaluate("document.documentElement.dataset.readingWidth") == "narrow"
    assert page.is_disabled("#save")
    check_widths(page)
    page.click("#displayReset")
    assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "light"
    page.click("#displayPrefs summary")
    page.click("#versions summary")
    page.locator("#versionRows", has_text="未上报版本").wait_for()
    assert "与云端一致" in page.inner_text("#versionRows")
    assert "anc update" in page.inner_text("#updateCommands")
    assert "agentnote-client update" in page.inner_text("#updateCommands")
    page.click("#stableCheck")
    page.locator("#versionResult", has_text="云端可更新").wait_for()
    assert "1 个电脑节点可更新" in page.inner_text("#versionResult")
    snap("versions")
    page.click("#versions summary")
    page.click("#diagnostics summary")
    page.locator("#checks", has_text="推送服务已接收").wait_for()
    assert "桥接离线" in page.inner_text("#checks")
    assert "桥接在线" in page.inner_text("#checks")
    assert "本机已订阅" in page.inner_text("#checkPush")
    snap("diagnostics")
    fixture.online = False
    page.click("#recheck")
    page.locator("#checks", has_text="云端请求失败").wait_for()
    fixture.online = True
    page.click("#recheck")
    page.locator("#checks", has_text="已连接").wait_for()
    focus = page.get_by_role("switch", name="本机只提醒待处理事项")
    focus.wait_for()
    assert not focus.is_checked()
    page.set_viewport_size(dict(width=320, height=640))
    focus.scroll_into_view_if_needed()
    check_widths(page)
    focus.click()
    page.wait_for_selector('#deviceFocus[aria-checked="true"]')
    assert fixture.focus_writes == [True]
    assert page.is_disabled("#save")
    page.click("#testPush")
    page.locator("#message", has_text="测试请求已提交").wait_for()
    page.wait_for_selector('#deviceFocus[aria-checked="true"]')
    assert fixture.actions == ["/api/test-push"]
    fixture.focus_error = "write"
    focus.click()
    page.locator("#message", has_text="本机推送偏好不可用").wait_for()
    page.wait_for_selector('#deviceFocus[aria-checked="true"]')
    fixture.focus_error = None
    focus.click()
    page.wait_for_selector('#deviceFocus[aria-checked="false"]')
    assert fixture.focus_writes == [True, False]
    fixture.focus_error = "read"
    with page.expect_response(lambda r: r.url.endswith("/preferences") and r.status == 422):
        page.click("#recheck")
    assert focus.is_hidden()
    assert page.is_visible("#testPush")
    fixture.focus_error = None
    page.click("#recheck")
    focus.wait_for()
    page.click("#disable")
    page.wait_for_selector("#enable")
    assert focus.is_hidden()
    page.click("#logout")
    page.wait_for_selector("#loginSubmit")
    assert not page.text_content("#checks")
    assert not page.text_content("#taskBoard")
    assert not page.text_content("#taskDevice")
    assert not errors, errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = b.new_page(
            viewport=dict(width=390, height=844),
            device_scale_factor=1,
            is_mobile=True,
            has_touch=True,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            service_workers="block",
        )
        test_tasks(page, args.screenshots)
        b.close()
    print("PASS task filters, review queue, approval visibility, return navigation and diagnostics")

"""Offline checks for mobile conversation actions and the live composer."""

import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import (  # noqa: E402
    INHERIT,
    MOCK_BROWSER,
    ORIGIN,
    SECONDS,
    Fixture,
    check_widths,
)


def conversation_actions(page):
    fixture = Fixture()
    scope = dict(device="owner", project="样本质控", session="a" * 32, source="测试电脑")
    row = dict(
        **scope,
        id="turn",
        title="核对样本",
        task="running",
        started_at=SECONDS - 12,
        created_at=SECONDS,
        pinned=False,
        count=1,
        unread=0,
        interrupt=dict(state="ready", ticket="ticket-one", key_id=INHERIT["key_id"]),
    )
    job = dict(id="next", status="running", text="检查日志", created_at=SECONDS, steerable=True)
    answer = "S05 的比对率为 **76%**。"
    message = dict(
        **scope,
        id="turn",
        category="stop",
        full_text=answer,
        body=answer,
        created_at=SECONDS - 60,
        read=True,
        followup=job,
        progress=[dict(kind="tool", created_at=SECONDS - 90, text="核对样本清单")],
    )
    errors, writes = [], []

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if req.method == "POST" and path == "/api/preferences":
            writes.append(req.post_data_json)
        if path != "/api/inbox":
            return fixture.serve(route)
        data = dict(server_now=SECONDS, items=[message])
        if "chat=1" in req.url:
            data.update(conversation=row)
        else:
            data.update(catalog=[row])
        return route.fulfill(json=data)

    page.set_default_timeout(6000)
    page.on("pageerror", lambda error: errors.append(error))
    page.route("**/*", serve)
    page.add_init_script(
        MOCK_BROWSER
        + """
        sessionStorage.setItem('agentnote.phone','example');
        Object.defineProperty(navigator, 'share', {value: async payload => window.shared = payload});
        Object.defineProperty(navigator, 'clipboard', {
            value: { writeText: async text => window.copied = text }
        });
        """
    )
    page.goto(ORIGIN)
    page.click("#runningRows .session-row")
    page.click(".run-progress summary")
    assert page.inner_text(".run-progress li div") == "核对样本清单"
    assert page.get_attribute(".run-progress time", "datetime")
    page.get_by_role("button", name="分享回答").click()
    assert page.evaluate("window.shared") == {"text": answer}
    check_widths(page)

    stop = page.locator("#composer .compose-stop")
    send = page.locator("#composer .compose-send")
    draft = page.locator("#composer textarea")
    assert stop.is_visible() and not send.is_visible()
    assert min(stop.bounding_box()[size] for size in ("width", "height")) >= 44
    stop.click()
    page.wait_for_selector("#historyDialog[open]")
    assert page.get_by_role("button", name="确认停止").is_disabled()
    page.get_by_role("button", name="取消", exact=True).click()
    text = "核对 S05\n包括日志\n保持文件不变"
    draft.fill(text)
    assert send.is_visible() and send.is_enabled() and not stop.is_visible()
    check_widths(page)
    draft.focus()
    old = stop.element_handle()
    row["interrupt"]["ticket"] = "ticket-two"
    page.evaluate("sync()")
    assert not old.evaluate("button => button.isConnected")
    assert draft.input_value() == text and draft.evaluate("el => document.activeElement === el")
    draft.fill("")
    assert stop.is_visible() and not send.is_visible()
    row.pop("interrupt")
    page.evaluate("sync()")
    assert not stop.count() and send.is_visible() and send.is_disabled()

    command = "printf '%s' " + "'<sample>" + "A" * 500 + "</sample>'\n"
    row.update(task="approval", approval_at=SECONDS)
    message.update(
        category="permission",
        approval=dict(
            state="waiting",
            command=command,
            reason="核对样本编号。",
            tool="Bash",
            expires_at=SECONDS + 90,
            key_id=INHERIT["key_id"],
        ),
    )
    page.evaluate("sync()")
    page.click("#composer .approval-open")
    assert page.text_content(".approval-operation pre") == command
    assert not page.locator(".approval-operation pre *").count()
    assert not page.is_visible(".prefix-choice")
    page.get_by_role("button", name="复制命令").click()
    assert page.evaluate("window.copied") == command
    check_widths(page)
    assert not errors and not writes, (errors, writes)


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        conversation_actions(
            browser.new_page(
                viewport=dict(width=390, height=844),
                is_mobile=True,
                has_touch=True,
                locale="zh-CN",
                service_workers="block",
            )
        )
        browser.close()
    print("PASS conversation progress, share scope, stop confirmation and steering draft")

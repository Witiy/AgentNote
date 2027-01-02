"""Offline phone UI checks for observing and steering an existing desktop turn."""

import hmac
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import (  # noqa: E402
    CODE,
    INHERIT,
    MOCK_BROWSER,
    ORIGIN,
    SECONDS,
    Fixture,
    check_widths,
)


def desktop_live(page):
    fixture = Fixture()
    scope = dict(device="owner", project="资料核对", session="a" * 64, source="演示电脑")
    mid, job_id, history_id = (str(uuid4()) for _ in range(3))
    row = dict(
        **scope,
        id=str(uuid4()),
        title="核对样本",
        created_at=SECONDS,
        task="stored",
        stub=True,
        count=1,
        history_count=1,
        pinned=False,
        unread=0,
        live_hint="running",
    )
    past = dict(
        **scope,
        id=history_id,
        history=True,
        category="stop",
        full_text="先前的回答。",
        body="先前的回答。",
        created_at=SECONDS - 60,
        read=True,
    )
    snapshot = dict(
        desktop_live=True,
        history_connect=True,
        server_now=SECONDS,
        version="0.14.0",
        items=[past],
    )
    live = dict(id=mid, steerable=False, steers=[])
    requests, sends, errors = [], [], []

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/api/inbox":
            if "chat=1" in req.url:
                return route.fulfill(json=dict(snapshot, conversation=row))
            return route.fulfill(json=dict(snapshot, catalog=[row]))
        if path == "/api/preferences" and req.method == "POST":
            data = req.post_data_json
            if data.get("action") == "history_request":
                requests.append(data)
                return route.fulfill(json=dict(id=job_id))
            if data.get("action") == "history_status":
                if "live" not in requests[-1]:
                    return route.fulfill(
                        json=dict(
                            id=job_id, kind="connect", status="failed", error="电脑正在工作。"
                        )
                    )
                row.pop("stub", None)
                row.update(
                    id=mid,
                    task="running",
                    temporary=True,
                    started_at=SECONDS - 12,
                    desktop_live=live,
                )
                snapshot["pending_progress"] = [
                    dict(kind="tool", created_at=SECONDS - 6, text="核对样本清单")
                ]
                return route.fulfill(
                    json=dict(id=job_id, kind="connect", status="completed", watching=True)
                )
        if path.startswith("/api/questions/"):
            sends.append((path, req.post_data_json))
            if len(sends) == 1:
                # Lose the response after submission. The UI must wait for a
                # matching receipt instead of offering an accidental replay.
                return route.abort()
            return route.fulfill(json=dict(ok=True, status="queued"))
        return fixture.serve(route)

    page.set_default_timeout(6500)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", serve)
    page.add_init_script(MOCK_BROWSER + "sessionStorage.setItem('agentnote.phone','example')")
    page.goto(ORIGIN)
    page.click("#directory .session-row")
    composer = page.locator("#composer")
    draft = composer.locator("textarea")
    send = composer.locator(".compose-send")
    connect = composer.locator(".connect-turn")
    expect(connect).to_have_text("连接并查看进展")
    expect(composer).to_contain_text("同步时正在运行")
    assert not draft.count() and not page.locator(".desktop-live-status").count()
    row.update(live_hint="approval")
    page.evaluate("sync()")
    expect(composer).to_contain_text("同步时等待审批")
    assert not page.locator(".approval-open").count()

    snapshot.pop("desktop_live")
    page.evaluate("sync()")
    expect(connect).to_have_text("连接原会话")
    connect.click()
    page.wait_for_selector("#historyError:visible")
    old_request = dict(action="history_request", kind="connect", latest_id=history_id, **scope)
    assert requests == [old_request]
    page.click("#historyClose")
    snapshot["desktop_live"] = True
    page.evaluate("sync()")
    connect.click()
    page.wait_for_selector("#historyDialog", state="hidden")
    expect(page.locator(".desktop-live-status")).to_contain_text("运行中")
    expect(page.locator(".live-progress")).to_contain_text("核对样本清单")
    assert requests[-1] == dict(old_request, live=True)
    assert not draft.count() and not page.locator(".history-connected").count()
    assert not sends and not connect.count()
    check_widths(page)

    live.update(steerable=True, permission_mode="inherit")
    page.evaluate("sync()")
    assert not draft.count()
    live.update(INHERIT)
    row.update(interrupt=dict(ticket=str(uuid4()), key_id=live["key_id"], state="ready"))
    page.evaluate("sync()")
    composer.locator(".verify-open").click()
    page.fill(".verify-sheet input", CODE)
    page.click(".verify-apply")
    expect(composer.locator(".compose-stop")).to_be_visible()
    assert not composer.locator(".model-controls,.file-plus").count()
    text = "核对 S05 的日志"
    draft.fill(text)
    page.context.set_offline(True)
    send.click()
    expect(page.locator("#message")).to_contain_text("未提交")
    assert not sends and draft.is_editable()
    # The desktop loses contact while the phone is offline. Let the real
    # online handler fetch the new state, without racing a second manual sync.
    row.update(task="disconnected")
    with page.expect_response(lambda r: "/api/inbox?" in r.url and "chat=1" in r.url):
        page.context.set_offline(False)
    expect(composer).to_contain_text("不要重复发送")
    expect(draft).to_have_count(0)
    expect(page.locator(".desktop-drafts")).to_contain_text(text)
    assert not sends
    row.update(task="approval")
    live.update(steerable=False)
    page.evaluate("sync()")
    expect(composer).to_contain_text("审批")
    assert not draft.count() and not composer.locator(".approval-open").count()
    expect(page.locator(".desktop-drafts")).to_contain_text(text)
    permission = dict(
        **scope,
        id=str(uuid4()),
        category="permission",
        created_at=SECONDS,
        read=True,
        approval=dict(
            state="waiting",
            tool="Bash",
            command="printf 'S05'",
            reason="核对编号",
            expires_at=SECONDS + 90,
            key_id=live["key_id"],
        ),
    )
    snapshot["items"].insert(0, permission)
    page.evaluate("sync()")
    composer.locator(".approval-open").click()
    expect(page.locator(".approval-review pre")).to_have_text("printf 'S05'")
    page.click("#historyClose")
    snapshot["items"].remove(permission)
    row.update(task="running")
    live.update(steerable=True)
    page.evaluate("sync()")
    expect(draft).to_have_value(text)
    send.click()
    expect(composer).to_contain_text("不要重复发送")
    expect(send).to_be_disabled()
    assert len(sends) == 1
    path, request = sends[0]
    assert path == f"/api/questions/{mid}/reply"
    fields = ["agentnote.inherit.v1", "steer", request["id"], mid, scope["session"], mid, text]
    payload = json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode()
    assert request == dict(
        id=request["id"],
        action="steer",
        running_id=mid,
        text=text,
        permission_mode="inherit",
        proof=hmac.digest(CODE.encode(), payload, "sha256").hex(),
    )
    entry = dict(id=request["id"], created_at=SECONDS, text=text, status="queued")
    live["steers"].append(entry)
    page.evaluate("sync()")
    expect(draft).to_have_value("")
    expect(page.locator(".user-message[data-job]")).to_contain_text(text)
    assert not sends[1:]
    draft.fill("暂不提交")
    live.update(key_id="f" * 24)
    page.evaluate("sync()")
    expect(draft).to_have_value("")
    expect(page.locator(".desktop-drafts")).to_contain_text("暂不提交")
    live.update(INHERIT)
    page.evaluate("sync()")
    expect(draft).to_have_value("暂不提交")
    live.update(id=str(uuid4()))
    page.evaluate("sync()")
    expect(draft).to_have_value("")
    expect(page.locator(".desktop-drafts")).to_contain_text("暂不提交")
    live.update(id=mid, steerable=False)
    page.evaluate("sync()")
    assert not draft.count()

    entry["status"] = "completed"
    row.pop("desktop_live")
    row.pop("interrupt")
    row.update(task="completed", temporary=False)
    snapshot.pop("pending_progress")
    snapshot["items"].insert(
        0,
        dict(
            **scope,
            id=mid,
            category="stop",
            body="全部完成。",
            full_text="全部完成。",
            can_reply=True,
            desktop_steers=[entry],
            created_at=SECONDS,
            read=True,
        ),
    )
    page.evaluate("sync()")
    expect(draft).to_have_value("")
    expect(page.locator(".user-message[data-job]")).to_have_count(1)
    assert not page.locator(".desktop-live-status,.live-progress").count()
    draft.fill("下一轮再核对")
    with page.expect_response(lambda res: res.url.endswith(f"/api/questions/{mid}/reply")):
        send.click()
    assert sends[-1][1]["action"] == "continue" and "running_id" not in sends[-1][1]
    assert len(sends) == 2 and not errors, errors


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        desktop_live(
            browser.new_page(
                viewport=dict(width=390, height=844),
                is_mobile=True,
                has_touch=True,
                locale="zh-CN",
                service_workers="block",
            )
        )
        browser.close()
    print("PASS desktop live observation, history, approval, signed steers and final continuation")

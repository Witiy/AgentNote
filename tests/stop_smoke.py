"""Real loopback inbox and browser, simulated Bridge. No external agent required."""

import hmac
import json
from uuid import uuid4

from browser_smoke import CODE, INHERIT, check_widths, post_api, wait_until


def stop_loopback(page, origin, tokens, http):
    def send(**data):
        return post_api(http, origin, "messages", tokens["agent"], **data)

    def offer():
        mid, ticket = str(uuid4()), str(uuid4())
        send(
            action="activity",
            source=source,
            project=project,
            session=session,
            id=mid,
            state="running",
            prompt_allowed=False,
        )
        task = dict(
            kind="desktop",
            project=project,
            session=session,
            id=mid,
            ticket=ticket,
            key_id=INHERIT["key_id"],
        )
        poll = dict(action="interrupt_poll", source=source, tasks=[task])
        assert send(**poll)["request"] is None
        return poll

    source, project, session = "测试电脑", "资料校对", "a" * 32
    send(
        kind="notify",
        category="stop",
        id=str(uuid4()),
        source=source,
        project=project,
        session=session,
        title="资料清单",
        body="已生成初稿。",
        full_text="已生成初稿。",
        can_reply=True,
        **INHERIT,
    )
    poll = offer()
    page.set_default_timeout(6000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#openTasks")
    page.wait_for_selector("#taskBoard .interrupt-stop")
    check_widths(page)
    page.click("#taskBoard .interrupt-stop")
    assert "独立启动" in page.inner_text("dialog[open]")
    page.get_by_role("button", name="取消", exact=True).click()
    assert send(**poll)["request"] is None

    page.click("#taskBoard .task-entry")
    page.wait_for_selector("#threadTask .interrupt-stop")
    check_widths(page)
    page.click("#threadTask .interrupt-stop")
    confirm = page.get_by_role("button", name="确认停止")
    assert confirm.is_disabled()
    code = page.locator("dialog[open] .project-verify input")
    code.fill("anp_" + "0" * 24)
    confirm.click()
    page.wait_for_selector("#historyError:visible")
    assert send(**poll)["request"] is None
    # An old sheet may not retarget the next turn of the same conversation.
    poll = offer()
    code.fill(CODE)
    confirm.click()
    page.wait_for_selector('#historyError:has-text("回合已变化")')
    assert send(**poll)["request"] is None
    page.click("#historyClose")
    page.click("#threadTask .interrupt-stop")
    with page.expect_response(lambda r: "/preferences" in r.url and r.request.method == "POST"):
        confirm.click()
    page.wait_for_selector('#threadTask:has-text("等待电脑确认停止")')
    assert not page.is_visible("#threadTask .interrupt-stop")
    task = poll["tasks"][0]
    response = send(**poll)["request"]
    fields = [
        "agentnote.interrupt.v1",
        response["id"],
        task["ticket"],
        "desktop",
        task["id"],
        session,
        project,
    ]
    signature = hmac.digest(
        CODE.encode(),
        json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode(),
        "sha256",
    ).hex()
    assert response == {"id": response["id"], "ticket": task["ticket"], "proof": signature}
    assert send(**poll)["request"] is None
    claim = dict(source=source, id=response["id"], ticket=task["ticket"])
    assert send(action="interrupt_consume", **claim)["ok"]
    assert send(action="interrupt_result", **claim, status="interrupted")["ok"]
    page.evaluate("sync()")
    assert "已停止" in page.inner_text("#threadTask")
    # Hold the catalog request. A confirmed receipt must already be available
    # when switching filters, even if the server takes a long time to reply.
    pending = []
    url = origin + "/api/inbox?catalog=1"
    page.route(url, lambda route: pending.append(route))
    with page.expect_request(url):
        page.click("#exitThread")
    page.click('#taskFilters [data-gate="done"]')
    assert len(pending) == 1
    assert "已停止" in page.inner_text("#taskBoard")
    assert not page.is_visible("#taskBoard .interrupt-stop")
    with page.expect_response(url):
        pending[0].continue_()
    page.unroute(url)
    wait_until(page, "document.querySelector('#clock').textContent.includes('更新')")
    assert "已停止" in page.inner_text("#taskBoard")
    print("PASS remote stop, cancellation, verification, stale turn, signed request and receipt")

"""Browser + real AgentNote API, no create permission or external model provider."""

from uuid import uuid4

from browser_smoke import check_widths, choose_model, post_api


def model_loopback(page, origin, tokens, http):
    def send(**body):
        return post_api(http, origin, "messages", tokens["agent"], **body)

    session, node = "a" * 32, "ab" * 6
    mid = str(uuid4())
    message = dict(
        kind="notify",
        category="stop",
        source="电脑",
        project="资料整理",
        session=session,
        title="资料目录",
        body="已整理资料目录。",
        full_text="已整理资料目录。",
        can_reply=True,
    )
    send(id=mid, **message)
    presence = dict(source="电脑", node=node, daemon=True, sessions={session: "loaded"})
    send(action="claim", sessions=[], presence=presence)
    page.set_default_timeout(8000)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#directory .session-row")
    page.fill("#composer textarea", "请列出目录内的文件。")
    assert not page.is_visible("#replyModelButton")
    models = [
        dict(model="lab-long-" + "a" * 70, efforts=["low"]),
        dict(model="lab", efforts=["high"]),
        dict(model="basic", efforts=[]),
    ] + [dict(model=f"extra-{i}", efforts=["low", "high"]) for i in range(12)]
    send(action="claim", sessions=[], presence=dict(presence, models=models))
    page.evaluate("sync()")
    assert page.input_value("#composer textarea") == "请列出目录内的文件。"
    assert not page.input_value("#replyModel") and page.is_disabled("#replyEffort")
    page.set_viewport_size(dict(width=390, height=844))
    choose_model(page, "reply", models[0]["model"], "low")
    assert page.locator("#composer").bounding_box()["height"] <= 150
    assert page.locator("#replyModelButton").bounding_box()["height"] >= 44
    assert page.evaluate("document.activeElement.matches('#composer textarea')")
    check_widths(page)
    page.click("#replyModelButton")
    assert page.locator(".model-list").evaluate("e => e.scrollHeight > e.clientHeight")
    assert page.locator(".effort-list").evaluate(
        "e => e.offsetHeight > 0 && e.getBoundingClientRect().bottom <= innerHeight"
    )
    page.click('.model-option[data-value="lab"]')
    assert "不适用" in page.inner_text(".model-menu .control-warning")
    page.keyboard.press("Escape")
    assert page.input_value("#replyModel") == models[0]["model"]
    assert page.input_value("#replyEffort") == "low"
    page.click("#replyModelButton")
    page.click('.model-option[data-value="basic"]')
    assert page.is_hidden(".effort-list")
    page.click(".model-menu .control-title button:first-child")
    assert page.input_value("#replyEffort") == "low"
    choose_model(page, "reply", "lab", "high")
    assert "lab / 高" in page.inner_text("#replyModelButton")
    page.reload()
    page.wait_for_selector("#replyModelButton")
    assert page.input_value("#replyModel") == "lab" and page.input_value("#replyEffort") == "high"
    assert page.input_value("#composer textarea") == "请列出目录内的文件。"
    # A vanished catalog should neither submit using defaults nor lose the draft.
    send(action="claim", sessions=[], presence=presence)
    page.evaluate("sync()")
    assert page.is_disabled("#composer .solid")
    assert "暂不可用" in page.inner_text("#composer")
    send(action="claim", sessions=[], presence=dict(presence, models=models))
    page.evaluate("sync()")
    assert page.input_value("#replyModel") == "lab" and page.input_value("#replyEffort") == "high"
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    job = send(action="claim", sessions=[session], model_node=node)["job"]
    assert job["model"] == "lab" and job["effort"] == "high"
    send(action="receipt", id=job["id"], status="failed", error="未提交。", not_submitted=True)
    page.click("#chatRefresh")
    page.get_by_text("编辑重发", exact=True).click()
    assert page.input_value("#replyModel") == "lab" and page.input_value("#replyEffort") == "high"
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    retry = send(action="claim", sessions=[session], model_node=node)["job"]
    assert (
        retry["continue_after"] == job["id"]
        and retry["model"] == "lab"
        and retry["effort"] == "high"
    )
    send(action="receipt", id=retry["id"], status="running", steerable=True)
    page.evaluate("sync()")
    page.wait_for_selector("#composer textarea")
    assert not page.is_visible("#replyModelButton")
    send(id=str(uuid4()), job_id=retry["id"], **message)
    page.evaluate("sync()")
    page.wait_for_selector("#cards .model-hint:has-text('已选 lab')")
    assert not page.input_value("#replyModel") and page.is_disabled("#replyEffort")
    page.close()

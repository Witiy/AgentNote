"""Browser + real AgentNote API, no create permission or external model provider."""

from uuid import uuid4

from browser_smoke import check_widths, post_api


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
    assert not page.is_visible("#replyModel")
    models = [
        dict(model="lab-long-" + "a" * 70, efforts=["low"]),
        dict(model="lab", efforts=["high"]),
    ]
    send(action="claim", sessions=[], presence=dict(presence, models=models))
    page.evaluate("sync()")
    assert page.input_value("#composer textarea") == "请列出目录内的文件。"
    assert not page.input_value("#replyModel") and page.is_disabled("#replyEffort")
    page.select_option("#replyModel", models[0]["model"])
    page.select_option("#replyEffort", "low")
    check_widths(page)
    page.select_option("#replyModel", "lab")
    assert not page.input_value("#replyEffort")
    page.select_option("#replyEffort", "high")
    page.reload()
    page.click("#directory .session-row")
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
    assert not page.is_visible("#replyModel")
    send(id=str(uuid4()), job_id=retry["id"], **message)
    page.evaluate("sync()")
    page.wait_for_selector("#cards .model-hint:has-text('已选 lab')")
    assert not page.input_value("#replyModel") and page.is_disabled("#replyEffort")
    page.close()

"""Exercise the mobile workspace with deterministic, fictional records.

python -IB tests/workspace_smoke.py [--screenshots /tmp/previews]
"""

import argparse
import hmac
import json
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import (  # noqa: E402
    CODE,
    INHERIT,
    MOCK_BROWSER,
    NOW,
    ORIGIN,
    SECONDS,
    Fixture,
    check_widths,
    choose_model,
    loopback,
    post_api,
    unlock_composer,
)
from edge_smoke import run as edge_push  # noqa: E402
from model_smoke import model_loopback  # noqa: E402
from performance_smoke import performance  # noqa: E402
from search_smoke import search_favorites  # noqa: E402
from stop_smoke import stop_loopback  # noqa: E402
from sync10_smoke import check as event_sync  # noqa: E402
from tasks_smoke import test_tasks  # noqa: E402
from workspace10_smoke import workspace as multi_window  # noqa: E402


class Workspace(Fixture):
    delayed = "11a7bb79-fe00-42ef-a7f7-b7727d9a30fd"

    def __init__(self):
        super().__init__()
        project = dict(
            device="owner", source="实验室服务器", project="图表分析", project_pinned=True
        )
        other = dict(device="owner", source="工作站", project="图表分析", project_pinned=False)
        self.create = dict(
            **project,
            epoch="1" * 32,
            access="workspace",
            **INHERIT,
            models=[
                dict(model="gpt-5.2", efforts=["low", "medium", "high"]),
                dict(model="gpt-5.2-codex", efforts=["medium", "high", "xhigh"]),
            ],
        )
        self.blank = dict(
            **other, epoch="2" * 32, access="readonly", permission_mode="readonly", models=[]
        )
        self.catalog = [
            dict(
                **project,
                session="a" * 18 + "79b04d",
                id="live",
                task="running",
                title="汇总交叉验证结果",
                started_at=SECONDS - 219,
                body="正在核对各组的样本数。",
            ),
            dict(
                **project,
                session="b" * 18 + "4ec152",
                id="done",
                task="completed",
                title="绘制分组散点图",
                body="散点图和图例已更新。",
                duration_seconds=105,
            ),
            dict(
                **dict(other, project="周报"),
                session="c" * 24,
                id="doc",
                task="completed",
                title="本周实验记录",
                body="已将实验记录整理为五页报告。",
            ),
        ]
        self.items = [
            dict(
                self.items[0],
                title="确认导出格式",
                body="本次报告需要导出为哪种格式？",
                options=["PDF", "PNG"],
                read=False,
            )
        ]
        for index, entry in enumerate(self.catalog):
            entry.update(created_at=SECONDS - 300 * (index + 1), pinned=False, unread=0, count=2)
            self.items.append(dict(**entry, category="stop", read=True, status="notice"))
        self.items.append(
            dict(
                id="note",
                category="notify",
                status="notice",
                source="工作站",
                title="备份完成",
                body="本周实验记录已归档。",
                read=True,
                created_at=SECONDS - 720,
            )
        )
        self.requests = []
        self.detail_reads = 0
        self.authorized = True
        self.pending = True
        self.other = False

    def serve(self, route):
        req = route.request
        url = urlsplit(req.url)
        query = parse_qs(url.query)
        if url.path == "/api/inbox":
            if "id" in query:
                assert query["id"] == [self.delayed]
                self.detail_reads += 1
                return route.fulfill(json=dict(self.items[2], id=self.delayed))
            data = dict(server_now=SECONDS, version="0.9.0", items=self.items)
            if self.other:
                data.update(items=[], catalog=[], create_projects=[self.create])
            elif "chat" in query:
                entry = next(x for x in self.catalog if x["session"] == query["session"][0])
                assert entry["source"] == query["source"][0]
                data.update(
                    conversation=entry,
                    items=[x for x in self.items if x.get("session") == entry["session"]],
                )
            else:
                data.update(
                    catalog=self.catalog,
                    create_projects=[self.create, self.blank] if self.authorized else [],
                )
            return route.fulfill(json=data)
        if self.other and url.path == "/api/preferences" and req.method == "GET":
            return route.fulfill(json=self.prefs)
        if url.path != "/api/preferences" or req.method != "POST":
            return super().serve(route)
        request = req.post_data_json
        self.requests.append(request)
        if request.get("action") == "project_pin":
            assert (
                request["source"] == self.blank["source"]
                and request["project"] == self.blank["project"]
            )
            self.blank["project_pinned"] = request["pinned"]
            return route.fulfill(json={"ok": True})
        if request.get("action") == "create":
            self.job = request
            return route.abort()  # Simulate a lost response after the server accepts the request.
        assert request == dict(action="create_status", id=self.job["id"])
        if self.pending:
            return route.fulfill(json=dict(id=self.job["id"], status="received"))
        scope = dict(
            device=self.job["device"],
            source=self.job["source"],
            project=self.job["project"],
            session="d" * 24,
        )
        self.catalog.insert(
            0,
            dict(
                **scope,
                id="anchor",
                task="running",
                title=self.job["text"],
                project_pinned=True,
                pinned=False,
                created_at=SECONDS,
                count=1,
            ),
        )
        self.items.insert(
            0,
            dict(
                **scope,
                id="anchor",
                category="stop",
                status="notice",
                title="占位",
                body="占位",
                read=True,
                mobile_start=True,
                created_at=SECONDS,
                followup=dict(
                    text=self.job["text"], created_at=SECONDS, status="running", id=self.job["id"]
                ),
            ),
        )
        return route.fulfill(json=dict(id=self.job["id"], status="bound", session=scope["session"]))


def workspace(page, output):
    fixture = Workspace()
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(6000)
    page.add_init_script(MOCK_BROWSER)
    page.route("**/*", fixture.serve)
    page.clock.set_fixed_time(NOW)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#runningRows .session-row")

    def snap(name):
        check_widths(page)
        if output:
            output.mkdir(parents=True, exist_ok=True)
            page.evaluate("document.fonts.ready")
            page.screenshot(path=output / (name + ".png"))
            page.screenshot(path=output / (name + "-small.png"), scale="css")

    def project():
        page.locator("#pinnedRows .project-row", has_text="实验室服务器").click()
        page.click("#newChat")

    assert page.locator("#recentRows .session-row").count() == 2
    assert not page.locator(".bridge-status:visible").count()  # v0.9.0 with no presence data
    assert page.inner_text("#inboxCount") == "1"
    snap("home")
    page.click("#openInbox")
    assert page.locator("article:visible").count() == 5
    page.click("#notices")
    assert page.locator("article:visible").count() == 2
    snap("notifications")
    page.click("#all")
    assert page.locator("article:visible").count() == 5
    page.click("#pending")
    assert page.locator("article:visible").count() == 1
    page.click("#openDirectory")
    page.wait_for_selector("#deviceRows .device-row")
    page.evaluate("window.openNotice({data:{reload:true,id:'done'}})")
    page.wait_for_selector('.turn[data-id="done"]')
    assert "散点图" in page.inner_text("#cards")
    page.goto(ORIGIN + "/#doc")
    page.wait_for_selector('.turn[data-id="doc"]')
    # The target itself has scrolled out of the inbox, but its chat is still available.
    page.goto(ORIGIN + "/#" + fixture.delayed)
    page.wait_for_selector('.turn[data-id="done"]')
    assert fixture.detail_reads == 1
    page.click("#exitThread")
    page.locator("#deviceRows .device-row", has_text="工作站").click()
    page.get_by_role("button", name="管理项目 图表分析").click()
    page.click("#pinToggle")
    page.wait_for_selector("#projectRows .pin-mark")
    page.locator("#projectRows .project-row", has_text="图表分析").click()
    page.click("#newChat")
    assert page.is_hidden(".start-form .project-verify") and page.is_disabled("#startModel")
    page.fill("#startText", "工作站草稿")
    page.click("#historyClose")
    page.click("#dirBack")
    page.click("#dirBack")
    page.locator("#pinnedRows .project-row", has_text="实验室服务器").click()
    page.wait_for_selector("#sessionRows .session-row")
    if output:
        page.wait_for_selector("#message", state="hidden")
    snap("project")
    page.click("#newChat")
    assert not page.input_value("#startText")
    assert page.is_disabled("#startEffort")
    choose_model(page, "start", "gpt-5.2-codex", "xhigh")
    choose_model(page, "start", "gpt-5.2")
    assert not page.input_value("#startEffort")
    choose_model(page, "start", "gpt-5.2", "high")
    page.fill("#startText", CODE)
    assert CODE not in page.evaluate("JSON.stringify(sessionStorage)")
    prompt = "请读取本周的实验结果，比较三组样本的分布，生成一份包含图表的 PDF 报告。"
    page.fill("#startText", prompt)
    page.click("#historyClose")
    fixture.other = True
    page.evaluate("sessionStorage.setItem('agentnote.phone','second')")
    page.reload()
    project()
    assert not page.input_value("#startText")
    page.click("#historyClose")
    fixture.other = False
    page.evaluate("sessionStorage.setItem('agentnote.phone','example')")
    page.reload()
    project()
    assert page.input_value("#startText") == prompt and page.input_value("#startEffort") == "high"
    assert page.input_value("#startModel") == "gpt-5.2"
    assert page.is_disabled("#historyBottom .solid")
    snap("compose")
    # A removed model or effort must not turn into a silently accepted default,
    # even after editing the draft and returning to it later.
    page.click("#historyClose")
    available = fixture.create["models"]
    fixture.create["models"] = []
    page.evaluate("sync()")
    for _ in range(2):
        page.click("#newChat")
        page.wait_for_selector("#historyError:has-text('重新选择')")
        page.fill("#startText", prompt + " ")
        assert page.is_disabled("#historyBottom .solid")
        page.click("#historyClose")
    fixture.create["models"] = [dict(model="gpt-5.2", efforts=["medium"])]
    page.evaluate("sync()")
    page.click("#newChat")
    page.click("#historyBottom .verify-open")
    page.fill("#project-code-new", "anp_" + "a" * 24)
    page.click(".verify-sheet .verify-apply")
    page.wait_for_selector(".verify-sheet .control-warning:has-text('不匹配')")
    assert len(fixture.requests) == 1
    page.fill("#project-code-new", CODE)
    page.click(".verify-sheet .verify-apply")
    page.wait_for_selector(".verify-sheet", state="hidden")
    assert page.is_disabled("#historyBottom .solid")
    choose_model(page, "start", "gpt-5.2")
    assert page.is_enabled("#historyBottom .solid")
    page.click("#historyClose")
    fixture.create["models"] = available
    page.evaluate("sync()")
    page.click("#newChat")
    choose_model(page, "start", "gpt-5.2", "high")
    page.fill("#startText", prompt)
    assert len(fixture.requests) == 1
    page.click("#historyBottom .solid")
    page.wait_for_selector(".start-status")
    page.wait_for_selector(".start-status:has-text('暂时无法确认')")
    command = fixture.job
    assert UUID(command["id"]).version == 4
    assert (
        command["text"] == prompt and command["model"] == "gpt-5.2" and command["effort"] == "high"
    )
    assert CODE not in json.dumps(fixture.requests)
    assert CODE not in page.evaluate("JSON.stringify([localStorage,sessionStorage])")
    payload = [
        "agentnote.create.v1",
        command["id"],
        fixture.create["project"],
        "1" * 32,
        "workspace",
        "gpt-5.2",
        "high",
        prompt,
    ]
    message = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert command["proof"] == hmac.new(CODE.encode(), message, "sha256").hexdigest()
    page.click("#historyClose")
    page.wait_for_selector("#newChat:has-text('查看新建进度')")
    page.click("#newChat")
    page.wait_for_selector(".start-status:has-text('电脑已接收')")
    page.reload()
    project()
    page.wait_for_selector(".start-status:has-text('电脑已接收')")
    fixture.pending = False
    page.wait_for_selector(".turn .user-message")
    assert prompt in page.inner_text("#cards") and "占位" not in page.inner_text("#cards")
    assert len([r for r in fixture.requests if r["action"] == "create"]) == 1
    assert prompt not in page.evaluate("JSON.stringify(sessionStorage)")
    fixture.authorized = False
    page.click("#exitThread")
    page.click("#newChat")
    page.wait_for_selector(".history-command")
    assert "mobile manage" in page.inner_text(".history-command")
    assert page.is_hidden("#startText")
    page.click("#historyClose")
    page.click("#dirBack")
    page.click("#dirBack")
    page.locator("#deviceRows .device-row", has_text="工作站").click()
    page.locator("#projectRows .project-row", has_text="图表分析").click()
    page.click("#newChat")
    assert "工作站草稿" in page.inner_text("#historyContent")
    page.get_by_role("button", name="清除草稿").click()
    assert "工作站草稿" not in page.evaluate("JSON.stringify(sessionStorage)")
    page.click("#historyClose")
    fixture.authorized = True
    page.click("#dirBack")
    page.click("#dirBack")
    page.click("#dirRefresh")
    project()
    page.fill("#startText", "退出前草稿")
    page.click("#historyClose")
    page.click("#settings")
    page.click("#logout")
    page.wait_for_selector("#intro")
    assert page.evaluate("!Object.keys(sessionStorage).some(k=>k.startsWith('agentnote.new.'))")
    assert not errors, errors


def reconnect(page, output):
    """No automatic retry. Only the latest, explicitly unsubmitted follow-up qualifies."""
    fixture = Workspace()
    row = fixture.catalog[1]
    item = fixture.items[2]
    row.update(
        task="failed", not_submitted=True, duration_seconds=None, title="整理三组样本的分析结果"
    )
    step = dict(
        id="bdaaad9e-f89c-40ab-bae3-18c12ffb8fd0",
        status="failed",
        text="请继续整理成一份 PDF 报告，保留原始图表和图注。",
        created_at=SECONDS - 60,
        error="原会话尚未加载，请在电脑上开启恢复权限或打开原会话。",
        retryable=True,
        not_submitted=True,
        recoverable=False,
    )
    item.update(
        **INHERIT,
        followup=step,
        desktop_prompt="先检查三组样本的分布，再给我一个报告提纲。",
        full_text=(
            "三组样本的散点图和图例已经更新。建议把报告分为三个部分。\n\n"
            "- **样本概览**　汇总每组样本量和质控结果。\n"
            "- **组间比较**　用同一套坐标轴展示三组分布。\n"
            "- **结果解读**　列出主要差异和需要复核的样本。"
        ),
    )
    active = dict(
        device="owner",
        source=row["source"],
        online=True,
        daemon=True,
        node="6b43e72b2029",
        sessions={row["session"]: "manual"},
        stamp=SECONDS - 8,
    )
    bridges = [
        dict(active, stamp=SECONDS, node="3de811c61404", sessions={}),
        dict(active, source="工作站", stamp=SECONDS - 48, node="198a1d7c8da2"),
        active,
    ]
    requests, errors = [], []

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.path == "/api/inbox":
            data = dict(
                version="0.9.1", server_now=SECONDS, bridges=bridges, history_projects=[row]
            )
            if "chat=1" in req.url:
                data.update(items=[item], conversation=row)
            else:
                data.update(items=fixture.items, catalog=fixture.catalog)
            return route.fulfill(json=data)
        if url.path == "/api/preferences" and req.method == "POST":
            query = req.post_data_json
            if query["action"] == "history_request":
                assert query["kind"] == "recover" and query["recover_id"] == item["followup"]["id"]
                return route.fulfill(json=dict(id="verify"))
            assert query == dict(action="history_status", id="verify")
            item["followup"].update(can_continue=True)
            return route.fulfill(
                json=dict(
                    id="verify",
                    kind="recover",
                    status="failed",
                    error="本轮已中断，没有完整回答。",
                    can_continue=True,
                )
            )
        if url.path == "/api/questions/done/reply":
            requests.append(req.post_data_json)
            if len(requests) == 1:
                return route.abort()
            row.update(task="queued", not_submitted=False)
            previous = [item["followup"]] if "continue_after" in requests[-1] else []
            item.update(
                followup=dict(
                    id=requests[-1]["id"],
                    text=requests[-1]["text"],
                    created_at=SECONDS,
                    status="queued",
                    previous=previous,
                )
            )
            return route.fulfill(json={"ok": True, "status": "queued"})
        return fixture.serve(route)

    def snap(name):
        check_widths(page)
        if output:
            page.evaluate("document.fonts.ready")
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / ("v091-" + name + ".png"))
            page.screenshot(path=output / ("v091-" + name + "-small.png"), scale="css")

    page.set_default_timeout(6000)
    page.add_init_script(MOCK_BROWSER + "sessionStorage.setItem('agentnote.phone','example')")
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", serve)
    page.clock.set_fixed_time(NOW)
    page.goto(ORIGIN)
    page.wait_for_selector(".device-row .bridge-status")
    assert page.locator(".device-row .bridge-status").all_text_contents() == ["在线", "离线"]
    assert "未提交" in page.inner_text("#recentRows")
    snap("devices")
    bridges.append(dict(active, device="unused", source="备用电脑", sessions={}))
    page.evaluate("sync()")
    page.locator(".device-row", has_text="备用电脑").click()
    assert page.is_visible("#bridgeNodes") and page.is_visible("#dirEmpty")
    assert page.is_hidden("#newChat") and page.is_hidden("#findLocal")
    page.click("#dirBack")
    bridges.pop()
    page.locator(".device-row", has_text=row["source"]).click()
    assert active["node"] in page.inner_text("#bridgeNodes")
    assert bridges[1]["node"] not in page.inner_text("#bridgeNodes")
    page.click("#projectRows .project-row")
    page.locator("#sessionRows .session-row", has_text=row["title"]).click()
    page.wait_for_selector("#composer .retry-turn")
    assert "未提交" in page.inner_text("#threadTask") and "未提交" in page.inner_text(
        ".user-status"
    )
    assert not page.locator(".recover-turn").count()
    assert "需手动恢复" in page.inner_text("#threadBridge")
    page.click("#threadPath")
    assert "anc manage" in page.inner_text("#bridgeDetails")
    assert "云端 · 已同步" in page.inner_text("#bridgeDetails")
    assert "上次心跳" in page.inner_text("#bridgeDetails")
    assert "Codex · 未加载" in page.inner_text("#bridgeDetails")
    assert active["node"] in page.inner_text("#bridgeDetails")
    snap("resume")
    page.click("#threadPath")
    active["sessions"][row["session"]] = "saved"
    page.evaluate("sync()")
    page.wait_for_selector("#threadBridge:has-text('发送时恢复')")
    snap("retry")
    page.click("#composer .retry-turn")
    assert not requests and page.is_disabled("#historyBottom .solid")
    assert step["text"] in page.inner_text("#historyContent")
    snap("confirm")
    page.fill("#project-code-done", CODE)
    step["retryable"] = False
    page.evaluate("sync()")
    page.click("#historyBottom .solid")
    page.wait_for_selector("#historyError")
    assert not requests
    page.click("#historyClose")
    assert not page.locator(".retry-turn,.recover-turn").count()
    step["retryable"] = True
    page.evaluate("sync()")
    page.click("#composer .retry-turn")
    page.fill("#project-code-done", CODE)
    page.click("#historyBottom .solid")
    page.wait_for_selector("#historyError:has-text('未确认')")
    assert len(requests) == 1
    command = requests[0]
    assert UUID(command["id"]).version == 4 and command["id"] != step["id"]
    assert command["retry_of"] == step["id"] and command["text"] == step["text"]
    assert command["action"] == "continue" and command["permission_mode"] == "inherit"
    payload = [
        "agentnote.inherit.v1",
        "continue",
        command["id"],
        item["id"],
        row["session"],
        "",
        step["text"],
    ]
    msg = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert command["proof"] == hmac.new(CODE.encode(), msg, "sha256").hexdigest()
    page.click("#historyBottom .solid")
    page.wait_for_selector("#threadTask:has-text('排队中')")
    assert requests == [command, command]
    assert not page.locator(".retry-turn,.recover-turn").count()
    if output:
        page.wait_for_selector("#message", state="hidden")

    # A failure without explicit evidence must stay read-only until the computer
    # confirms that the exact original turn has terminated.
    row.update(task="failed", duration_seconds=480)
    failed = item["followup"]
    failed.update(
        status="failed",
        recoverable=True,
        created_at=SECONDS - 480,
        error="本轮已中断，没有完整回答。",
        steers=[
            dict(
                id=str(uuid4()),
                status="completed",
                text="请使用横向版式。",
                created_at=SECONDS - 410,
            )
        ],
    )
    page.evaluate("sync()")
    assert not page.locator("#composer textarea").count()
    page.click("#composer .recover-turn")
    page.click("#historyBottom .solid")
    page.wait_for_selector("#historyBottom .solid:has-text('返回对话')")
    assert page.is_hidden("#historyError") and "没有重发" in page.inner_text("#historyContent")
    if output:
        page.screenshot(path=output / "v092-recovery.png", scale="css")
    page.click("#historyBottom .solid")
    assert not page.input_value("#composer textarea") and page.is_disabled("#composer .solid")
    assert "部分执行" in page.inner_text("#composer")
    if output:
        page.wait_for_function("innerHeight + scrollY >= document.documentElement.scrollHeight - 1")
        page.screenshot(path=output / "v092-continue.png", scale="css")
    check_widths(page)
    page.get_by_text("编辑重发", exact=True).click()
    assert page.input_value("#composer textarea") == failed["text"] and len(requests) == 2
    prompt = "先检查已导出的页面，只补齐未完成的部分。"
    page.fill("#composer textarea", prompt)
    assert page.is_disabled("#composer .continue-hint button")
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    new = requests[-1]
    assert new["continue_after"] == failed["id"] and new["id"] != failed["id"]
    assert new["action"] == "continue" and new["text"] == prompt and "retry_of" not in new
    payload = [
        "agentnote.inherit.v1",
        "continue",
        new["id"],
        item["id"],
        row["session"],
        "",
        prompt,
        failed["id"],
    ]
    msg = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    assert new["proof"] == hmac.new(CODE.encode(), msg, "sha256").hexdigest()
    assert page.locator(".user-message:not(.desktop-prompt) > div").all_text_contents() == [
        failed["text"],
        failed["steers"][0]["text"],
        prompt,
    ]
    row.update(task="completed")
    item["followup"].update(status="completed")
    page.evaluate("sync()")
    assert "过滤" in page.inner_text("#composer")
    item.update(stop_disabled=True)
    page.evaluate("sync()")
    assert "回合结束" in page.inner_text("#composer")
    page.click("#exitThread")
    page.click("#openInbox")
    page.click("#all")
    assert page.locator("article[data-id='done'] .response").count() == 3
    assert not errors, errors


def creation_loopback(page, origin, tokens, http):
    """The advertised, empty project is pinnable and uses the normal chat API once bound."""
    errors = []
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    grant = dict(project="新项目", access="readonly", epoch="b" * 32, key_id=INHERIT["key_id"])

    def bridge(action, **data):
        return post_api(
            http, origin, "messages", tokens["agent"], action=action, source="电脑", **data
        )

    assert not bridge("create_claim", projects=[grant])["job"]
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#deviceRows .device-row")
    page.click("#projectRows .more")
    page.click("#pinToggle")
    page.wait_for_selector("#projectRows .pin-mark")
    page.click("#projectRows .project-row")
    page.click("#newChat")
    text = "核对项目说明"
    assert "仅允许只读访问" in page.inner_text("#historyContent")
    page.fill("#startText", text)
    assert page.is_disabled("#historyBottom .solid")
    unlock_composer(page, "#historyBottom")
    assert "只读发送" in page.inner_text("#historyBottom")
    page.click("#historyBottom .solid")
    page.wait_for_selector(".start-status:has-text('等待电脑接收')")
    job = bridge("create_claim", projects=[grant])["job"]
    assert job["access"] == "readonly" and job["permission_mode"] == "inherit" and job["proof"]
    assert job["text"] == text and job["model"] is None and job["effort"] is None
    session = "x" * 24
    assert bridge("create_bind", id=job["id"], epoch=grant["epoch"], session=session)["ok"]
    page.wait_for_selector(".turn .user-message")
    assert page.inner_text(".turn .user-message") == text
    assert not page.locator(".turn .agent-text, .turn .author").count()
    page.click("#threadMore")
    page.get_by_text("管理云端记录", exact=True).click()
    page.get_by_text("选择消息", exact=True).click()
    page.wait_for_selector(".select-line")
    assert text in page.inner_text(".select-line")
    assert "手机首条消息" in page.inner_text(".select-line")
    assert "手机新建对话" not in page.inner_text(".select-line")
    page.click("#historyClose")
    page.click("#exitThread")
    page.wait_for_selector("#sessionRows .session-row")
    page.click("#openInbox")
    page.click("#all")
    assert not page.locator("article").count()
    retry_loopback(page, origin, tokens, http)
    assert not errors, errors
    page.close()


def retry_loopback(page, origin, tokens, http):
    """Use the real API to distinguish pre-submit rejection from an uncertain failure."""

    def send(**body):
        return post_api(http, origin, "messages", tokens["agent"], **body)

    session = "z" * 24
    mid = str(uuid4())
    send(
        id=mid,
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
    presence = dict(source="电脑", node="b" * 12, daemon=False, sessions={session: "unknown"})
    assert send(action="claim", sessions=[], presence=presence)["job"] is None
    history = dict(
        action="history_claim", source="电脑", projects=[dict(project="资料整理", prompts=False)]
    )
    assert send(**history)["job"] is None
    page.goto(origin + "/#" + mid)
    page.wait_for_selector("#threadBridge:has-text('按需启动')")
    text = "请列出目录内的文件名。"
    page.fill("#composer textarea", text)
    presence.update(daemon=True, sessions={session: "loaded"})
    send(action="claim", sessions=[], presence=presence)
    page.evaluate("sync()")
    assert page.input_value("#composer textarea") == text
    assert page.inner_text("#threadBridge") == "已加载"
    page.click("#composer .continue .solid")
    page.wait_for_selector(".user-status.queued")
    job = send(action="claim", sessions=[session])["job"]
    send(
        action="receipt",
        id=job["id"],
        status="failed",
        error="请等待当前任务结束。",
        not_submitted=True,
    )
    page.click("#chatRefresh")
    page.wait_for_selector("#composer .continue-hint")
    assert page.inner_text("#threadTask") == "未提交"
    assert not page.input_value("#composer textarea")
    page.get_by_text("编辑重发", exact=True).click()
    assert page.input_value("#composer textarea") == text
    assert send(action="claim", sessions=[session])["job"] is None
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    assert page.locator(".user-message").all_text_contents() == [text, text]
    retry = send(action="claim", sessions=[session])["job"]
    assert retry["id"] != job["id"] and retry["parent_id"] == mid and retry["text"] == text
    send(action="receipt", id=retry["id"], status="running")
    send(action="receipt", id=retry["id"], status="failed", error="未确认提交。")
    page.click("#chatRefresh")
    page.wait_for_selector("#composer .recover-turn")
    assert not page.locator(".retry-turn").count()
    page.click("#composer .recover-turn")
    with page.expect_response(
        lambda r: (
            r.url.endswith("/preferences")
            and r.request.post_data_json.get("action") == "history_request"
        )
    ):
        page.click("#historyBottom .solid")
    recovery = send(**history)["job"]
    assert recovery["recover_id"] == retry["id"] and recovery["verify_terminal"]
    send(
        action="history_finish",
        id=recovery["id"],
        status="failed",
        error="not_completed",
        terminal=True,
    )
    page.get_by_role("button", name="返回对话").click()
    assert not page.input_value("#composer textarea")
    assert send(action="claim", sessions=[session])["job"] is None
    page.fill("#composer textarea", "只需要列出 PDF。")
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    next_job = send(action="claim", sessions=[session])["job"]
    assert next_job["continue_after"] == retry["id"] and next_job["text"] == "只需要列出 PDF。"
    assert page.locator(".user-message").all_text_contents() == [text, text, next_job["text"]]


def connect_history_loopback(page, origin, tokens, http, output=None):
    """Imported text stays read-only. Only the separate verified anchor can accept a new turn."""
    errors, connects = [], []
    page.set_default_timeout(8500)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    source, project, session = "实验室服务器", "图表分析", uuid4().hex
    scope = dict(device="owner", source=source, project=project)

    def send(action, **body):
        return post_api(http, origin, "messages", tokens["agent"], action=action, **body)

    def claim():
        return send(
            "history_claim",
            source=source,
            live=True,
            projects=[dict(project=project, prompts=True)],
        )["job"]

    def request(kind, **options):
        result = post_api(
            http,
            origin,
            "preferences",
            tokens["phone"],
            action="history_request",
            kind=kind,
            **scope,
            **options,
        )
        assert claim()["id"] == result["id"]
        return result["id"]

    def snap(name):
        check_widths(page)
        if output:
            output.mkdir(parents=True, exist_ok=True)
            page.evaluate("document.fonts.ready")
            page.screenshot(path=output / f"v094-{name}.png")

    def capture(req):
        if req.method == "POST" and req.url.endswith("/preferences"):
            if req.post_data_json.get("action") == "history_request":
                connects.append(req.post_data_json)

    def legacy(route):
        result = route.fetch()
        data = result.json()
        data.pop("history_connect", None)
        data.pop("cursor", None)  # Older servers cannot start a live subscription.
        route.fulfill(response=result, json=data)

    assert claim() is None
    past = SECONDS - 14 * 86400
    discovery = request("discover")
    send(
        "history_batch",
        id=discovery,
        entries=[dict(id=str(uuid4()), session=session, updated=past)],
    )
    send("history_finish", id=discovery, status="completed")
    sync_id = request("sync", session=session, prompts=True)
    latest = str(uuid4())
    send(
        "history_batch",
        id=sync_id,
        turns=[
            dict(
                id=latest,
                created_at=past,
                desktop_prompt="组会汇报怎么展示模型对比结果？",
                full_text=(
                    "## 模型对比与结果展示\n\n"
                    "建议用一页展示整体表现，另一页解释各组之间的差异。\n\n"
                    "**第一页 · 整体表现**\n\n"
                    "- 左侧放三种模型的准确率对比图。\n"
                    "- 右侧用表格列出各项指标，保留两位小数。\n\n"
                    "**第二页 · 分组结果**\n\n"
                    "各组使用相同的坐标范围和配色，便于直接比较。"
                ),
            )
        ],
    )
    send("history_finish", id=sync_id, status="completed")
    presence = dict(source=source, node="b" * 12, daemon=True, sessions={})
    assert send("claim", sessions=[], presence=presence)["job"] is None
    page.on("request", capture)
    page.route("**/api/inbox*", legacy)
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#deviceRows .device-row")
    page.click("#projectRows .project-row")
    page.click("#sessionRows .session-row")
    page.wait_for_selector("#cards .source-history")
    assert "仅可查看" in page.inner_text("#composer")
    assert not page.locator("#composer button, #composer textarea").count()
    title = "模型对比结果 · 汇报排版"
    post_api(
        http,
        origin,
        "preferences",
        tokens["phone"],
        action="organize",
        id=page.evaluate("thread.info.id"),
        title=title,
    )
    page.unroute("**/api/inbox*", legacy)
    page.evaluate("sync()")
    action = page.get_by_role("button", name="连接原会话", exact=True)
    action.wait_for()
    assert not connects and not page.locator("#composer textarea").count()
    snap("connect")

    def connect():
        with page.expect_response(
            lambda r: (
                r.url.endswith("/preferences")
                and r.request.post_data_json.get("action") == "history_request"
            )
        ) as issued:
            action.click()
        job = claim()
        assert job["kind"] == "connect" and job["id"] == issued.value.json()["id"]
        assert job["latest_id"] == latest
        assert connects[-1] == dict(
            action="history_request",
            kind="connect",
            session=session,
            latest_id=latest,
            live=True,
            **scope,
        )
        return job["id"]

    failed = connect()
    send("history_finish", id=failed, status="failed", error="connect_latest")
    page.wait_for_selector("#historyError:visible")
    assert "同步" in page.inner_text("#historyError")
    assert not page.locator("#composer textarea").count()
    page.click("#historyClose")
    linked = connect()
    page.click("#historyClose")
    action.click()
    page.wait_for_selector(".history-progress")
    assert len(connects) == 2 and claim() is None
    presence["sessions"][session] = "loaded"
    assert send("claim", sessions=[session], presence=presence)["job"] is None
    send("history_connect", source=source, id=linked, latest_id=latest, permission_mode="readonly")
    page.wait_for_selector("#historyDialog", state="hidden")
    page.wait_for_selector("#composer textarea")
    assert page.inner_text("#threadName") == title
    assert not page.input_value("#composer textarea") and action.count() == 0
    assert page.locator("#cards .source-history").count() == 1
    assert page.locator("#cards .author").count() == 1
    assert page.locator("#cards .history-connected").count() == 1
    assert send("claim", sessions=[session])["job"] is None
    snap("connected")
    question = "请列出要展示的指标。"
    page.fill("#composer textarea", question)
    page.click("#composer .solid")
    page.wait_for_selector(".user-status.queued")
    job = send("claim", sessions=[session])["job"]
    assert job["text"] == question and job["parent_id"] == linked
    assert not errors, errors
    page.close()


def approvals_loopback(page, origin, tokens, http, output=None):
    """Explicit single-operation signatures. No approvals from plain text or stale requests."""
    source, project, session = "实验室服务器", "图表分析", uuid4().hex
    errors, decisions = [], []
    page.set_default_timeout(8500)
    page.on("pageerror", lambda exc: errors.append(str(exc)))

    def capture(req):
        if req.method == "POST" and req.url.endswith("/preferences"):
            if req.post_data_json.get("action") == "approval_decide":
                decisions.append(req.post_data_json)

    def send(**body):
        return post_api(http, origin, "messages", tokens["agent"], source=source, **body)

    def request(tool, command, reason, push=False, **extra):
        mid = str(uuid4())
        assert (
            send(
                action="approval_request",
                id=mid,
                project=project,
                session=session,
                tool=tool,
                command=command,
                reason=reason,
                key_id=INHERIT["key_id"],
                **extra,
            )["state"]
            == "waiting"
        )
        if push:
            page.evaluate("(id) => { location.hash = id }", mid)
        else:
            page.evaluate("sync()")
        page.locator(f'.turn[data-id="{mid}"] .approval-card button').click()
        assert page.locator(".approval-review pre").first.text_content() == command
        assert page.locator(".approval-review pre *").count() == 0
        assert reason in page.inner_text(".approval-review")
        assert "沙箱" in page.inner_text(".approval-review")
        return mid

    def snap(name):
        check_widths(page)
        if output:
            output.mkdir(parents=True, exist_ok=True)
            page.evaluate("document.fonts.ready")
            page.screenshot(path=output / f"v094-{name}.png")

    def verify(mid, tool, command, reason, decision, count, version=("agentnote.approval.v1",)):
        payload = json.dumps(
            [*version, mid, session, project, tool, command, reason, decision],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
        proof = hmac.digest(CODE.encode(), payload, "sha256").hex()
        assert decisions[-1] == dict(
            action="approval_decide", id=mid, decision=decision, proof=proof
        )
        assert len(decisions) == count
        assert send(action="approval_poll", id=mid) == dict(
            state="decided", decision=decision, proof=proof
        )
        send(action="approval_close", id=mid, handled=True)
        page.click("#historyClose")
        page.evaluate("sync()")
        card = page.locator(f'.turn[data-id="{mid}"] .approval-card')
        assert "电脑已核验" in card.inner_text() and not card.locator("button").count()

    page.on("request", capture)
    send(
        id=str(uuid4()),
        kind="notify",
        category="stop",
        project=project,
        session=session,
        title="汇报图表",
        body="汇报图表",
        full_text="图表已整理，下一步导出 PDF。",
        can_reply=True,
        **INHERIT,
    )
    send(
        id=str(uuid4()),
        kind="notify",
        category="permission",
        project=project,
        session=session,
        title="权限申请",
        body="这是上一版电脑端的权限通知。",
    )
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#deviceRows .device-row")
    page.click("#projectRows .project-row")
    page.click("#sessionRows .session-row")
    page.wait_for_selector("#cards .chat-notice")
    assert not page.locator(".approval-card").count()

    command = "python scripts/export_report.py --input figures --output reports/summary.pdf"
    reason = "将本次汇报的图表合并成一份 PDF，保存到报告目录。"
    mid = request("Bash", command, reason, push=True)
    code = page.locator(".approval-review .project-verify input")
    code.wait_for()
    snap("approval")
    page.get_by_role("button", name="仅允许这一次", exact=True).click()
    confirm = page.get_by_role("button", name="确认允许一次", exact=True)
    assert confirm.is_disabled()
    code.fill("anp_" + "z" * 24)
    confirm.click()
    page.wait_for_selector("#historyError:visible")
    assert not decisions
    code.fill(CODE)
    confirm.click()
    page.wait_for_selector("#historyContent:has-text('已提交，等待电脑核验')")
    verify(mid, "Bash", command, reason, "allow", 1)

    patch = (
        "*** Begin Patch\n*** Update File: report.md\n@@\n-草稿\n+<img src=x> 完成\n*** End Patch"
    )
    reason = "修改报告标题。"
    mid = request("apply_patch", patch, reason)
    assert not code.is_visible()
    page.get_by_role("button", name="拒绝", exact=True).click()
    assert len(decisions) == 1
    page.get_by_role("button", name="确认拒绝", exact=True).click()
    page.wait_for_selector("#historyContent:has-text('已提交，等待电脑核验')")
    verify(mid, "apply_patch", patch, reason, "deny", 2)

    mid = request("Bash", "ls -l figures", "核对文件名。")
    page.get_by_role("button", name="仅允许这一次", exact=True).click()
    send(action="approval_close", id=mid, handled=False)
    page.evaluate("sync()")
    page.wait_for_selector("#historyContent:has-text('核对')")
    assert confirm.count() == 0 and len(decisions) == 2
    page.click("#historyClose")

    mid = request("Bash", "echo " + "a" * 5000, "长命令也应完整展示。")
    check_widths(page)
    page.get_by_role("button", name="仅允许这一次", exact=True).click()
    page.evaluate("() => { taskClock += 121; tickTasks() }")
    page.wait_for_selector("#historyContent:has-text('已过期')")
    assert confirm.count() == 0 and len(decisions) == 2
    send(action="approval_close", id=mid, handled=False)
    page.click("#historyClose")
    command = "printf 'report ready'"
    reason = "核对本地输出。"
    mid = request("Bash", command, reason, live=True, reject="cancel", prefix=["printf"])
    page.locator(".prefix-choice").click()
    save = page.get_by_role("button", name="确认永久允许", exact=True)
    assert save.is_disabled() and len(decisions) == 2
    assert '["printf"]' in page.inner_text(".prefix-rule")
    page.locator(".prefix-ack input").check()
    snap("prefix")
    save.click()
    page.wait_for_selector("#historyContent:has-text('已提交，等待电脑核验')")
    verify(
        mid, "Bash", command, reason, "prefix", 3, ["agentnote.approval.v2", "cancel", ["printf"]]
    )
    assert not errors, errors
    page.close()


def inbox_loopback(page, origin, tokens, http, output=None):
    """Exercise real mobile cleanup, including cancellation and chat preservation."""
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(6500)

    def snap(name):
        check_widths(page)
        if output:
            output.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=output / (name + ".png"), scale="css")

    for idx, text in enumerate(
        [
            "已完成。\n## 分析结果\n**12 个样本通过检查。**\n已生成汇总报告。",
            "处理完成。\n**2 个文件校验失败。**\n请确认下载目录是否正确。",
        ]
    ):
        sent = post_api(
            http,
            origin,
            "messages",
            tokens["agent"],
            id=str(uuid4()),
            kind="notify",
            category="stop",
            source="实验室电脑",
            project="测序质控",
            session=str(idx) * 24,
            title="Codex 回合结束",
            body=text,
            full_text=text,
        )
        post_api(
            http,
            origin,
            "preferences",
            tokens["phone"],
            action="organize",
            id=sent["id"],
            title=("样本检查", "下载校验")[idx],
        )
    post_api(
        http,
        origin,
        "messages",
        tokens["agent"],
        id=str(uuid4()),
        kind="notify",
        category="notify",
        source="实验室电脑",
        title="数据同步",
        body="新报告已保存到项目目录。",
    )
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#openInbox")
    page.wait_for_selector(".notice-more")
    assert page.get_attribute("#all", "aria-pressed") == "true"
    assert page.text_content("#inboxCount") == "3"
    assert page.locator(".turn-title").count() == 2
    assert page.locator(".turn-title").first.inner_text() == "实验室电脑 - 测序质控 - 下载校验"
    assert (
        "请确认下载目录"
        in page.locator("article", has_text="校验失败").locator(".body").inner_text()
    )
    assert "12 个样本通过检查" in page.inner_text("#cards")
    assert "已完成。" not in page.inner_text("#cards")
    snap("inbox")
    page.click("#readAll")
    page.wait_for_selector("article.unread", state="detached")
    entry = page.locator("#cards article", has_text="校验失败")
    if entry.locator(".dismiss-notice").is_hidden():
        entry.locator(".notice-more").click()
    entry.locator(".dismiss-notice").click()
    page.get_by_role("button", name="取消", exact=True).click()
    if entry.locator(".dismiss-notice").is_hidden():
        entry.locator(".notice-more").click()
    entry.locator(".dismiss-notice").click()
    page.click("#historyBottom .erase-confirm")
    entry.wait_for(state="detached")
    page.click("#openDirectory")
    page.wait_for_selector("#recentRows .session-row")
    assert page.locator("#recentRows .session-row").count() == 2
    page.locator("#recentRows .session-row", has_text="校验失败").click()
    page.click("#threadMore")
    snap("chat-menu")
    page.click("#historyActions .warn-row")
    page.click("#historyBottom .erase-confirm")
    page.wait_for_selector("#deviceRows .device-row")
    page.locator("#recentRows .session-row", has_text="校验失败").wait_for(state="detached")
    assert page.locator("#recentRows .session-row").count() == 1
    page.click("#deviceRows .device-row")
    page.click("#projectRows .more")
    page.click("#historyActions .warn-row")
    page.wait_for_selector("#historyBottom .erase-confirm")
    assert "1 个云端对话" in page.inner_text("#historyContent")
    snap("project-review")
    page.click("#historyBottom .erase-confirm")
    page.wait_for_selector("#projectRows .project-row", state="detached")
    page.reload()
    page.wait_for_selector("#dirEmpty")
    assert not errors, errors


def wide_loopback(page, origin, tokens, http):
    """Real read receipts, two independent scrolling panes and a narrow split."""
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.set_default_timeout(7000)
    for index in range(12):
        title = f"校验报告 {index:02}"
        text = title + "\n\n" + ("检查记录。\n\n" * (85 if index == 11 else 2))
        mid = str(uuid4())
        post_api(
            http,
            origin,
            "messages",
            tokens["agent"],
            id=mid,
            kind="notify",
            category="stop",
            source="实验室电脑",
            project="数据校验",
            session=f"{index:024}",
            title="Codex 回合结束",
            body=text[:120],
            full_text=text,
            can_reply=True,
        )
        post_api(
            http, origin, "preferences", tokens["phone"], action="organize", id=mid, title=title
        )

    def resize(w, h, split):
        page.set_viewport_size(dict(width=w, height=h))
        page.wait_for_selector("#toggleDirectory", state="visible" if split else "hidden")
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        assert page.is_visible("#directory") == split
        if split:
            assert page.evaluate("""() => document.querySelector('#sidebar').getBoundingClientRect().right
                  <= document.querySelector('#cards').getBoundingClientRect().left""")

    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.wait_for_selector("#cards .turn-title")
    resize(1194, 834, True)
    assert page.inner_text("#inboxCount") == "12"
    page.locator("#recentRows .session-row", has_text="校验报告 11").click()
    field = page.locator("#composer textarea")
    field.wait_for()
    page.locator("#inboxCount", has_text="11").wait_for()
    active = "#directory .session-row[aria-current=page]"
    assert "校验报告 11" in page.inner_text(active)
    assert not page.locator(active + " .dir-count").count()
    field.fill("第一份报告的草稿")
    assert page.evaluate("document.documentElement.scrollHeight > innerHeight + 500")
    page.evaluate("scrollTo(0, 410)")
    page.click("#deviceRows .device-row")
    page.click("#projectRows .project-row")
    page.eval_on_selector("#directory", "el => el.scrollTop = el.scrollHeight")
    assert page.eval_on_selector("#directory", "el => el.scrollTop") > 0
    assert page.evaluate("scrollY") == 410
    page.locator("#sessionRows .session-row", has_text="校验报告 00").click()
    field.wait_for()
    assert not field.input_value()
    assert "校验报告 00" in page.inner_text("#threadName")
    page.locator("#sessionRows .session-row", has_text="校验报告 11").click()
    field.wait_for()
    assert field.input_value() == "第一份报告的草稿"

    # Opening the cached chat also refreshes the sidebar. Keep the directory
    # offline through the manual refresh so neither request can mask the other.
    catalog = "**/api/inbox?catalog=1"

    def offline(route):
        route.abort()

    page.route(catalog, offline)
    try:
        with page.expect_event(
            "requestfailed", predicate=lambda req: req.url.endswith("/api/inbox?catalog=1")
        ):
            page.click("#dirRefresh")
        page.wait_for_selector("#dirOffline")
        assert field.input_value() == "第一份报告的草稿"
    finally:
        page.unroute(catalog, offline)
    with page.expect_response(lambda res: res.url.endswith("/api/inbox?catalog=1") and res.ok):
        page.click("#dirRefresh")
    page.wait_for_selector("#dirOffline", state="hidden")
    assert field.input_value() == "第一份报告的草稿"
    resize(834, 1194, True)
    width = field.bounding_box()["width"]
    page.click("#toggleDirectory")
    assert page.get_attribute("#toggleDirectory", "aria-expanded") == "false"
    assert page.is_hidden("#directory") and field.bounding_box()["width"] > width
    page.click("#toggleDirectory")
    for w, h in ((507, 834), (844, 390), (375, 812), (768, 1024), (1366, 1024)):
        resize(w, h, w >= 740 and h >= 500)
        assert field.input_value() == "第一份报告的草稿"
    page.click("#settings")
    page.click("#back")
    assert field.input_value() == "第一份报告的草稿"
    page.click("#openInbox")
    page.wait_for_selector("#cards .turn-title")
    assert page.is_visible("#directory") and page.is_hidden("#threadBar")
    assert not page.locator(active).count()
    assert not errors, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        phone = dict(
            viewport=dict(width=390, height=844),
            device_scale_factor=3,
            is_mobile=True,
            has_touch=True,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            service_workers="block",
        )
        for test in (workspace, reconnect):
            page = browser.new_page(**phone)
            test(page, args.screenshots)
            page.close()
        loopback(
            browser.new_page(**phone),
            lambda *args_: inbox_loopback(*args_, output=args.screenshots),
        )
        loopback(browser.new_page(service_workers="block"), creation_loopback)
        loopback(
            browser.new_page(**phone),
            lambda *args_: connect_history_loopback(*args_, output=args.screenshots),
        )
        loopback(
            browser.new_page(**phone),
            lambda *args_: approvals_loopback(*args_, output=args.screenshots),
        )
        tablet = dict(phone, viewport=dict(width=1194, height=834), device_scale_factor=1)
        loopback(browser.new_page(**tablet), wide_loopback)
        loopback(
            browser.new_page(viewport=dict(width=1440, height=900), service_workers="block"),
            multi_window,
        )
        loopback(browser.new_page(**phone), performance)
        loopback(browser.new_page(**phone), model_loopback)
        loopback(browser.new_page(**phone), stop_loopback)
        loopback(browser.new_page(**phone), search_favorites)
        context = browser.new_context(
            viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True
        )
        loopback(context.new_page(), event_sync)
        context.close()
        edge_push(pw, browser)
        dashboard = browser.new_page(**phone)
        test_tasks(dashboard, args.screenshots)
        dashboard.close()
        browser.close()
    print(
        "PASS workspace, tablet layout, push routing, model choices, drafts, creation, Bridge status, "
        "safe retry, imported conversation connection and approvals, incremental sync, tasks and diagnostics"
    )


if __name__ == "__main__":
    main()

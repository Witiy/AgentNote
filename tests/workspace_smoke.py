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
from uuid import UUID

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
    loopback,
    post_api,
)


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
    assert page.inner_text("#inboxCount") == "1"
    snap("home")
    page.click("#openInbox")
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
    page.select_option("#startModel", "gpt-5.2-codex")
    page.select_option("#startEffort", "xhigh")
    page.select_option("#startModel", "gpt-5.2")
    assert not page.input_value("#startEffort")
    page.select_option("#startEffort", "high")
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
    page.fill("#project-code-new", "anp_" + "a" * 24)
    page.click("#historyBottom .solid")
    page.wait_for_selector("#historyError")
    assert len(fixture.requests) == 1
    page.fill("#project-code-new", CODE)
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
    assert "只读发送" in page.inner_text("#historyBottom")
    page.fill("#startText", text)
    assert page.is_disabled("#historyBottom .solid")
    page.fill("#project-code-new", CODE)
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
    assert not errors, errors
    page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        page = browser.new_page(
            viewport=dict(width=390, height=844),
            device_scale_factor=3,
            is_mobile=True,
            has_touch=True,
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            service_workers="block",
        )
        workspace(page, args.screenshots)
        page.close()
        loopback(browser.new_page(service_workers="block"), creation_loopback)
        browser.close()
    print(
        "PASS workspace, push routing, model choices, project drafts, signed create and reconnect"
    )


if __name__ == "__main__":
    main()

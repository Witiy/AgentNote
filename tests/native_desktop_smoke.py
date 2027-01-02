"""Steer a running desktop turn from the real phone UI.

Optional local smoke. From the repository root with Codex CLI on PATH:
CHROMIUM_PATH=/path/to/chromium python -IB tests/native_desktop_smoke.py [--hook]

By default the phone imports history and explicitly connects to the active turn.
With --hook, Codex runs AgentNote's actual UserPromptSubmit and Stop commands in
a temporary home, and the phone opens the live chat directly from the directory.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright
from websockets.sync.client import connect

FIRST = "请核对报告。"
SECOND = "再检查一次数据。"
APPEND = "请补充样本数量。"
FOLLOWUP = "继续说明结论。"
HISTORY = "第一轮核对完成。"
PROGRESS = "已读完数据，正在检查样本。"
ANSWER = "第二轮完成，共有二十个样本。"
CONTINUED = "第三轮结论已整理。"


class Fixture(BaseHTTPRequestHandler):
    """Pause after a complete public commentary item, before ending this model response."""

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.inputs.append(request["input"])
        n = len(self.server.inputs)
        if n > 4:
            self.send_error(400)
            return
        text = (HISTORY, PROGRESS, ANSWER, CONTINUED)[n - 1]
        item = dict(
            type="message",
            role="assistant",
            id=f"msg_{n}",
            phase="commentary" if n == 2 else "final_answer",
            content=[dict(type="output_text", text=text, annotations=[])],
        )
        meta = dict(id=f"resp_{n}", object="response", created_at=int(time.time()))
        events = [
            ("response.created", dict(response=dict(meta, status="in_progress"))),
            ("response.output_item.added", dict(output_index=0, item=item)),
            ("response.output_item.done", dict(output_index=0, item=item)),
            ("response.completed", dict(response=dict(meta, status="completed", output=[item]))),
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for kind, fields in events:
            if n == 2 and kind == "response.completed":
                self.server.progress.set()
                if not self.server.release.wait(90):
                    return
            data = json.dumps(dict(type=kind, **fields))
            self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())
            self.wfile.flush()


def open_desktop(url):
    for _ in range(100):
        try:
            return connect(url, proxy=None, compression=None)
        except ConnectionRefusedError:
            time.sleep(0.05)
    raise TimeoutError("Codex app-server did not start")


def install_fixture_hooks(call, work):
    """Enable only our two known commands in the new, disposable Codex home."""
    import manage

    home = work.parent / ".codex"
    if home != Path(os.environ["CODEX_HOME"]) or manage.HOOKS != home / "hooks.json":
        raise RuntimeError("Expected an isolated Codex home")
    groups = {name: [manage.group(name)] for name in ("UserPromptSubmit", "Stop")}
    with manage.HOOKS.open("x") as fp:
        json.dump({"hooks": groups}, fp)
    commands = {group[0]["hooks"][0]["command"] for group in groups.values()}

    def configured():
        entries = call("hooks/list", cwds=[str(work)])["data"][0]["hooks"]
        if (
            len(entries) != 2
            or {h["command"] for h in entries} != commands
            or not all(h["enabled"] and h["sourcePath"] == str(manage.HOOKS) for h in entries)
        ):
            raise RuntimeError("Expected only the two temporary AgentNote hooks")
        return entries

    with (home / "config.toml").open("a") as fp:
        for entry in configured():
            key, current = json.dumps(entry["key"]), json.dumps(entry["currentHash"])
            fp.write(f"\n[hooks.state.{key}]\ntrusted_hash = {current}\n")
    assert all(h["trustStatus"] == "trusted" for h in configured())


def wait_for_hook(condition):
    # The actual installed Hook group runs asynchronously in a new process.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("No matching desktop Hook delivery")


def check(page, origin, tokens, http, *, url, work, ws, fixture, hooks):
    import agentnote_common as common
    import agentnote_hook as hook
    import manage
    from browser_smoke import CODE, unlock_composer

    # Only the transport differs from production. All AgentNote checks, uploads,
    # history reads, signatures, claims, receipts and observation use real code.
    manage.daemon = lambda **kw: connect(url, proxy=None, compression=None)
    conf = common.config_file()
    conf.parent.mkdir(mode=0o700, parents=True)
    manage.atomic(conf, manage.encode(dict(url=origin, source="演示电脑", token=tokens["agent"])))
    cfg, scope = common.configuration(), uuid4().hex
    profile = common.profile_id(cfg)
    with common.mobile_db(create=True) as db:
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?,1,1)", (scope, profile, str(work), "报告核对")
        )
        db.execute("INSERT INTO inherited_grants VALUES(?,?)", (scope, CODE))
        db.execute("INSERT INTO desktop_steer_grants VALUES(?,?)", (scope, uuid4().hex))
        db.execute("INSERT INTO progress_grants VALUES(?)", (scope,))
        if not hooks:
            manage.add_history_grant(db, profile, scope)

    def receive(key):
        while True:
            obj = json.loads(ws.recv(timeout=15))
            if obj.get("method") == key:
                return obj["params"]
            if obj.get("id") == key:
                return obj["result"]

    def call(method, **params):
        ws.send(json.dumps(dict(id=method, method=method, params=params)))
        return receive(method)

    def desktop_turn(prompt):
        result = call("turn/start", threadId=tid, input=[dict(type="text", text=prompt)])
        return result["turn"]["id"]

    def completed():
        result = receive("turn/completed")
        assert result["threadId"] == tid and result["turn"]["status"] == "completed"
        return result["turn"]["id"]

    def history_request(selector, kind):
        with page.expect_response(
            lambda r: (
                r.url.endswith("/preferences")
                and r.request.method == "POST"
                and r.request.post_data_json.get("action") == "history_request"
            )
        ) as issued:
            page.click(selector)
        request = issued.value.request.post_data_json
        assert issued.value.ok and request["kind"] == kind
        assert not request.get("prompts")
        if kind == "connect":
            assert request["live"] is True
            assert request["latest_id"] == manage.stop_id(cfg, tid, first)
        manage.history_once(cfg)

    def phone_send(text, action):
        page.fill("#composer textarea", text)
        if action == "steer":
            assert page.is_disabled("#composer .compose-send")
            unlock_composer(page)
        with page.expect_response(
            lambda r: r.url.endswith("/reply") and r.request.method == "POST"
        ) as sent:
            page.click("#composer .compose-send")
        request = sent.value.request.post_data_json
        assert (
            sent.value.ok
            and request["action"] == action
            and request["permission_mode"] == "inherit"
        )
        assert request["text"] == text and CODE not in sent.value.request.post_data
        if action == "steer":
            assert request["running_id"] == manage.stop_id(cfg, tid, second)
            assert sent.value.url.endswith(f"/questions/{request['running_id']}/reply")
        return request["id"]

    call("initialize", clientInfo=dict(name="demo_terminal", version="1.0"))
    ws.send(json.dumps(dict(method="initialized")))
    if hooks:
        install_fixture_hooks(call, work)
    tid = call(
        "thread/start",
        cwd=str(work),
        approvalPolicy="on-request",
        approvalsReviewer="user",
        sandbox="read-only",
    )["thread"]["id"]
    session = common.session_key(scope, tid)

    def binding_is(turn):
        row = common.bindings(cfg).get(session)
        return row and row["turn"] == turn

    def observing():
        with common.mobile_db() as db:
            return db.execute(
                "SELECT 1 FROM desktop_runs WHERE session=? AND turn=?", (session, second)
            ).fetchone()

    first = desktop_turn(FIRST)
    assert completed() == first
    if hooks:
        wait_for_hook(lambda: binding_is(first))
    second = desktop_turn(SECOND)
    assert fixture.progress.wait(10)
    if hooks:
        wait_for_hook(observing)
    else:
        manage.history_once(cfg)
    workers = manage.BridgeWorkers(cfg, advertise=True)
    assert not workers.poll()
    errors = []
    page.set_default_timeout(12000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    if hooks:
        page.locator("#directory .session-row").first.click()
        page.wait_for_selector("#cards .agent-text")
        assert not page.locator(".connect-turn, .source-history").count()
    else:
        # Without Hook delivery there is no live activity or binding yet.
        page.click("#deviceRows .device-row")
        page.click("#projectRows .project-row")
        page.click("#findLocal")
        history_request('#historyBottom .solid:has-text("查找对话")', "discover")
        page.click(".discovery-choices button")
        history_request('#historyBottom .solid:has-text("开始同步")', "sync")
        page.click('#historyBottom .solid:has-text("查看对话")')
        page.wait_for_selector("#cards .source-history")
        assert page.evaluate("thread.info.live_hint") == "running"
        assert "连接并查看进展" in page.inner_text("#composer .connect-turn")
        assert not page.locator("#composer textarea, .live-progress").count()
        assert session not in common.bindings(cfg)
        history_request("#composer .connect-turn", "connect")
    assert page.inner_text("#cards").count(HISTORY) == 1
    sent = {}
    manage.observe_desktop(cfg, sent=sent)
    page.wait_for_selector("#historyDialog:not([open]), #historyError:visible", state="attached")
    assert page.is_hidden("#historyError"), page.inner_text("#historyError")
    page.evaluate("sync()")
    page.wait_for_selector(".desktop-live-status")
    page.wait_for_selector(".live-progress")
    assert page.inner_text(".live-progress").count(PROGRESS) == 1
    assert page.evaluate("thread.info.desktop_live.id") == manage.stop_id(cfg, tid, second)
    assert not page.locator(".history-connected").count()
    if hooks:
        assert binding_is(first)
        with common.mobile_db() as db:
            assert not db.execute("SELECT 1 FROM live_watches").fetchone()
    else:
        assert session not in common.bindings(cfg)
    assert len(fixture.inputs) == 2

    steer = phone_send(APPEND, "steer")
    assert not workers.poll()
    # Multiple observations cannot deliver a job twice.
    manage.observe_desktop(cfg, sent=sent)
    manage.observe_desktop(cfg, sent=sent)
    page.evaluate("sync()")
    page.wait_for_selector(f'.user-message[data-job="{steer}"] + .user-status.completed')
    assert page.inner_text("#cards").count(APPEND) == 1
    fixture.release.set()
    assert completed() == second
    if hooks:
        # No observation fallback may be responsible for this Stop.
        wait_for_hook(lambda: binding_is(second))
    manage.observe_desktop(cfg, sent=sent)
    manage.observe_desktop(cfg, sent=sent)
    page.evaluate("sync()")
    page.wait_for_selector("#composer textarea")
    assert not page.locator(".live-progress, .desktop-live-status").count()
    assert page.inner_text("#cards").count(ANSWER) == 1
    assert common.bindings(cfg)[session]["turn"] == second
    with common.mobile_db() as db:
        assert not db.execute("SELECT 1 FROM live_watches WHERE session=?", (session,)).fetchone()

    followup = phone_send(FOLLOWUP, "continue")
    assert workers.poll()
    third = completed()
    assert third not in {first, second}
    workers.workers[session].join(15)
    assert not workers.workers[session].is_alive()
    assert not workers.poll()
    # Replay just the late duplicate after the subsequent mobile turn. It
    # must not rewind the composer or duplicate the original answer.
    hook.deliver(
        dict(
            hook_event_name="Stop",
            session_id=tid,
            turn_id=second,
            cwd=str(work),
            last_assistant_message=ANSWER,
        ),
        "Stop",
    )
    assert common.bindings(cfg)[session]["turn"] == third
    page.evaluate("sync()")
    page.wait_for_selector("#composer textarea")
    text = page.inner_text("#cards")
    assert all(text.count(value) == 1 for value in (HISTORY, APPEND, ANSWER, FOLLOWUP, CONTINUED))
    # No prompt grant. Desktop user messages stay on the local Codex instance.
    assert FIRST not in text and SECOND not in text
    assert not errors, errors

    turns = call(
        "thread/turns/list", threadId=tid, itemsView="full", sortDirection="asc", limit=10
    )["data"]
    assert [turn["id"] for turn in turns] == [first, second, third]
    assert [
        [item.get("clientId") for item in turn["items"] if item["type"] == "userMessage"]
        for turn in turns
    ] == [[None], [None, steer], [followup]]
    assert len(fixture.inputs) == 4
    for items, expected in zip(
        fixture.inputs,
        [[FIRST], [FIRST, SECOND], [FIRST, SECOND, APPEND], [FIRST, SECOND, APPEND, FOLLOWUP]],
        strict=True,
    ):
        content = json.dumps(items, ensure_ascii=False)
        assert all(
            content.count(value) == int(value in expected)
            for value in (FIRST, SECOND, APPEND, FOLLOWUP)
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hook", action="store_true", help="Use native UserPromptSubmit and Stop")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        home, codex, work = root / "home", root / ".codex", root / "work"
        for folder in (home, codex, work):
            folder.mkdir(mode=0o700)
        clean = {k: os.environ[k] for k in ("PATH", "CHROMIUM_PATH") if k in os.environ}
        os.environ.clear()
        os.environ.update(clean)
        os.environ.update(
            HOME=str(home),
            CODEX_HOME=str(codex),
            NO_PROXY="127.0.0.1,localhost",
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
        )
        repo = Path(__file__).resolve().parents[1]
        sys.path[:0] = [str(repo / "client"), str(repo / "tests")]
        from browser_smoke import loopback

        fixture = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        fixture.inputs = []
        fixture.progress = threading.Event()
        fixture.release = threading.Event()
        threading.Thread(target=fixture.serve_forever, daemon=True).start()
        (codex / "config.toml").write_text(f"""
model = "gpt-5.2"
model_provider = "demo"
project_doc_max_bytes = 0
check_for_update_on_startup = false
web_search = "disabled"
[analytics]
enabled = false
[feedback]
enabled = false
[model_providers.demo]
name = "demo"
base_url = "http://127.0.0.1:{fixture.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
[projects.'{work}']
trust_level = "trusted"
""")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"ws://127.0.0.1:{sock.getsockname()[1]}"
        proc = subprocess.Popen(["codex", "app-server", "--listen", url], cwd=work)
        try:
            with sync_playwright() as pw, open_desktop(url) as ws:
                browser = pw.chromium.launch(executable_path=os.environ["CHROMIUM_PATH"])
                page = browser.new_page(
                    viewport=dict(width=390, height=844),
                    is_mobile=True,
                    has_touch=True,
                    service_workers="block",
                )
                loopback(
                    page,
                    lambda *args: check(
                        *args, url=url, work=work, ws=ws, fixture=fixture, hooks=options.hook
                    ),
                )
                browser.close()
        finally:
            fixture.release.set()
            proc.terminate()
            proc.wait(timeout=10)
            fixture.shutdown()
            fixture.server_close()
    mode = "native desktop hooks" if options.hook else "desktop history import"
    print(f"PASS {mode}, live commentary, authenticated steer and subsequent mobile turn")


if __name__ == "__main__":
    main()

"""Real loopback Hook → Bridge → service → phone, no account or external network."""

import argparse
import base64
import hashlib
import json
import os
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_mobile_client import MobileTests, manage  # noqa: E402

FLOW = """flowchart TD
A["输入矩阵"] --> B["特征<br/>8 × 16"]
C["细胞类型"] --> D["分组"]
B --> E["模型预测"]
D --> E
E --> F["分布"]
E --> G["预测值"]
style F fill:#d4edda
style G fill:#fff3cd"""


def restricted_gateway(case):
    """Use a real, path-restricted loopback gateway for both Bridge and the browser."""
    upstream = urlsplit(case.url)
    actions, scripts = set(), set()
    downloads = Queue()

    class Gateway(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if url.path.startswith("/api/") and url.path not in {
                "/api/inbox",
                "/api/messages",
                "/api/preferences",
                "/api/version",
            }:
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            watching = url.path == "/api/inbox" and "watch" in parse_qs(url.query)
            conn = HTTPConnection("127.0.0.1", upstream.port, timeout=27 if watching else 5)
            try:
                conn.request(self.command, self.path, body, dict(self.headers))
                reply = conn.getresponse()
                if reply.status == 200:
                    if body:
                        actions.add((url.path, json.loads(body).get("action")))
                    if url.path == "/api/version":
                        scripts.update(parse_qs(url.query).get("asset", []))
                self.send_response_only(reply.status)
                for name, value in reply.getheaders():
                    if name.lower() not in {"connection", "transfer-encoding"}:
                        self.send_header(name, value)
                self.end_headers()
                payload = reply.read()
                if reply.status == 200 and body and json.loads(body).get("action") == "media_fetch":
                    # The ticket has already been consumed. Delay or drop the body *after*
                    # its HTTP 200 headers have reached the phone.
                    mode = downloads.get_nowait()
                    step = max(1, len(payload) // 8)
                    for offset in range(0, len(payload), step):
                        try:
                            self.wfile.write(payload[offset : offset + step])
                            self.wfile.flush()
                        except OSError:
                            return
                        if mode == "truncate":
                            return
                        if isinstance(mode, threading.Event):
                            if not mode.wait(10):
                                return
                        elif offset + step < len(payload):
                            time.sleep(mode)
                else:
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                if not watching:
                    raise
            finally:
                conn.close()

        do_POST = do_GET

    proxy = case.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Gateway))
    worker = threading.Thread(target=proxy.serve_forever, daemon=True)
    worker.start()
    case.addCleanup(worker.join, 3)
    case.addCleanup(proxy.shutdown)
    case.url = f"http://127.0.0.1:{proxy.server_port}"
    case.store()
    return actions, scripts, downloads


def documents(browser, example):
    page = browser.new_page()
    try:
        if example:
            plot = example.read_bytes()
        else:
            plot = base64.b64decode(
                page.evaluate("""() => {
                const canvas=document.createElement('canvas');
                canvas.width=640; canvas.height=480;
                const ctx=canvas.getContext('2d');
                ctx.fillStyle='#07594f';ctx.fillRect(8,8,480,320);
                return canvas.toDataURL().split(',')[1];
            }""")
            )
        page.set_content(
            '<!doctype html><meta charset="utf-8"><style>'
            "@page{size:500px 640px;margin:30px}"
            'body{font:16px Arial,"Noto Sans CJK SC";color:#1b3633;margin:0}'
            "h1{font-size:24px;margin:5px 0 12px}small{color:#147263;letter-spacing:1px}"
            "p{line-height:1.5;margin:10px 0;font-size:15px}img{width:100%}</style>"
            "<small>FIGURE 01　/　SIMULATED DATA</small><h1>细胞分化轨迹</h1>"
            '<img src="data:image/png;base64,' + base64.b64encode(plot).decode() + '">'
            "<p>图 1　不同颜色代表不同细胞群，箭头表示预测的分化方向。图中数据仅用于界面演示。</p>"
            '<section style="break-before:page"><h1>分组说明</h1><p>第二页 · 模拟数据</p></section>'
            '<section style="break-before:page"><h1>分析小结</h1><p>第三页 · 模拟数据</p></section>'
        )
        page.evaluate("document.fonts.ready")
        return plot, page.pdf(prefer_css_page_size=True)
    finally:
        page.close()


def test_reader(page, case, plot, pdf, output, graph=FLOW, *, restricted=False, slow=False):
    def snap(key):
        if output:
            output.mkdir(exist_ok=True, parents=True)
            page.screenshot(path=output / (key + ".png"))
            page.screenshot(path=output / (key + "-small.png"), scale="css")

    def media_action(request):
        if request.method != "POST":
            return None
        if request.url.endswith("/api/preferences"):
            return request.post_data_json.get("action")
        if request.url.endswith("/api/media"):
            return "media_request"
        if "/api/media/" in request.url:
            return "media_cancel"
        return None

    errors = []
    media = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on(
        "request", lambda r: media.append(r.url) if media_action(r) == "media_request" else None
    )
    page.set_default_timeout(9500)
    page.add_init_script("""window.violations = [];
    document.addEventListener('securitypolicyviolation',e=>violations.push(e.violatedDirective))""")
    phone = case.server()
    if restricted:
        actions, scripts, downloads = restricted_gateway(case)
    else:
        # Keep exercising the original routes against a response with v0.8.1 capabilities.
        def old_inbox(route):
            response = route.fetch()
            data = response.json()
            data.pop("media_actions", None)
            data.pop("cursor", None)  # Legacy servers do not advertise long polling.
            route.fulfill(response=response, json=data)

        page.route("**/api/inbox*", old_inbox)
    case.enable(project="Demo", steer=True)
    case.mobile("media", "on", confirm="MEDIA")
    case.mobile("progress", "on", confirm="PROGRESS")
    case.prompts_on()
    (case.cwd / "cell_fate_umap.png").write_bytes(plot)
    (case.cwd / "Figure 1.pdf").write_bytes(pdf)
    case.trigger(
        hook_event_name="UserPromptSubmit",
        prompt="请画出模型的计算流程，再用 UMAP 展示细胞分化轨迹。",
    )
    info = phone.get("/api/inbox?catalog=1").json()["catalog"][0]
    with manage.mobile_db() as db:
        mid = db.execute("SELECT mid FROM desktop_runs").fetchone()[0]
    brief = [
        dict(kind="commentary", text="我先核对两份矩阵中的细胞编号和排列顺序。"),
        dict(kind="tool", text="执行命令"),
        dict(kind="commentary", text="细胞顺序一致。流程图已经画好，正在检查各分支的连线。"),
        dict(kind="tool", text="查看图片"),
        dict(
            kind="commentary", text="我正在给 UMAP 加上分化方向箭头，并调整标签位置，避免遮住散点。"
        ),
    ]
    ref = dict(kind="desktop", id=mid, project=info["project"], session=info["session"])
    manage.heartbeat(case.cfg, [dict(ref, state="running", progress=brief)])
    page.goto(case.url)
    page.fill("#token", phone.headers["Authorization"].split()[1])
    page.click("#loginSubmit")
    page.click("#runningRows .session-row")
    page.wait_for_selector(".live-progress li")
    snap("progress")
    page.click("#exitThread")
    page.click("#openInbox")
    page.wait_for_selector("#tabs")
    assert not page.locator("#cards .live-progress").count()
    page.click("#openDirectory")
    page.click("#runningRows .session-row")
    page.wait_for_selector(".live-progress li")
    page.click(".live-progress summary")
    page.click("#chatRefresh")
    assert not page.locator(".live-progress details").evaluate("d => d.open")
    case.trigger(
        last_assistant_message=(
            "## 1. 整体计算流\n\n~~~mermaid\n" + graph + "\n~~~\n\n"
            "## 2. 细胞分化轨迹\n每个点代表一个细胞，颜色表示细胞类型。箭头指向模型预测的分化方向。"
            "\n\n![细胞分化轨迹](cell_fate_umap.png)\n\n"
            "[图 1](<Figure 1.pdf>)\n\n"
            "![附图](supplement.png)\n\n"
            "![远端](https://example.invalid/invisible.png)\n\n"
            "`[代码](secret.pdf)`\n\n~~~mermaid\nunknownDiagram\n~~~"
        )
    )
    page.click("#chatRefresh")
    page.wait_for_selector(".diagram-preview svg")
    assert not page.locator(".live-progress").count()
    assert page.locator(".turn .run-progress:not([open])").count() == 1
    assert page.locator(".attachment").count() == 3 and not media
    assert "unknownDiagram" in page.locator(".code-block:visible pre").inner_text()
    page.locator(".mermaid").get_by_text("源码", exact=True).click()
    assert page.locator(".mermaid pre").text_content().strip() == graph.strip()
    page.locator(".mermaid").get_by_text("图表", exact=True).click()

    def align(selector, margin=4):
        page.locator(selector).first.evaluate(
            """(node, margin) => {
          const top = document.getElementById('threadBar').getBoundingClientRect().bottom;
          window.scrollBy(0, node.getBoundingClientRect().top - top - margin);
        }""",
            margin,
        )

    def save(expected):
        with page.expect_download() as result:
            page.locator(".viewer-controls").get_by_text("保存").click()
        data = result.value.path().read_bytes()
        if expected is not None:
            assert data == expected
        else:
            assert data.startswith(b"\x89PNG")

    def ios_save(expected, name, mime):
        # Exercise the share-sheet path independently of Playwright's download.
        # This checks the handoff, not the native UI or the Photos library.
        page.evaluate("""() => {
          window.shared = [];
          window.shareCalls = [];
          window.shareMode = 'normal';
          Object.defineProperties(navigator, {
            userAgent: {configurable:true, value:'Mozilla/5.0 (iPhone)'},
            canShare: {configurable:true, value:({files}) =>
              files.length === 1 && files[0] instanceof File},
            share: {configurable:true, value:async ({files:[file]}) => {
              shareCalls.push(shareMode);
              if (shareMode === 'cancel') throw new DOMException('cancel','AbortError');
              if (shareMode === 'blocked') throw new DOMException('blocked','NotAllowedError');
              shared.push(file);
            }},
          });
        }""")
        button = page.locator(".viewer-controls").get_by_text("保存")
        button.click()
        # Capture the file during the click. Await its digest directly, without
        # polling a string predicate that Chromium can reject under strict CSP.
        shared = page.evaluate("""async () => {
          const file = window.shared[0];
          const bytes = await crypto.subtle.digest('SHA-256',await file.arrayBuffer());
          return [file.name,file.type,Array.from(new Uint8Array(bytes))
            .map(n=>n.toString(16).padStart(2,'0')).join('')];
        }""")
        assert shared == [name, mime, hashlib.sha256(expected).hexdigest()]
        downloads = []

        def on_download(download):
            downloads.append(download)

        page.on("download", on_download)
        page.evaluate("shareMode = 'cancel'")
        button.click()
        page.evaluate("shareMode = 'blocked'")
        save(expected)
        assert len(downloads) == 1 and page.evaluate("shared.length") == 1
        assert page.evaluate("shareCalls") == ["normal", "cancel", "blocked"]
        page.remove_listener("download", on_download)
        page.evaluate("""() => {
          for (const key of ['userAgent','canShare','share']) delete navigator[key];
        }""")

    def pdf_has_content():
        # A page counter alone would pass even with a completely blank canvas.
        assert page.locator(".viewer-surface canvas").evaluate("""canvas => {
          const ctx = canvas.getContext('2d');
          const data = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
          let ink = 0;
          for (let i = 0; i < data.length; i += 64) {
            if (data[i+3] > 128 && data[i] < 190 && ++ink > 100) return true;
          }
          return false;
        }""")

    align(".markdown h4")
    if output:
        page.wait_for_selector("#message", state="hidden")
    snap("diagram")
    page.click(".diagram-preview")
    page.wait_for_selector(".viewer-controls > button:last-child:enabled")
    snap("flow")
    save(None)
    page.click(".viewer-head button")
    page.wait_for_selector(".media-viewer", state="detached")
    for index, kind in enumerate(("image", "pdf", "missing")):
        owner = page.locator(".attachment").nth(index)
        if restricted and kind != "missing":
            proceed = threading.Event()
            downloads.put(4.5 if slow else proceed)
        with page.expect_response(lambda r: media_action(r.request) == "media_request") as request:
            owner.locator("button").first.click()
        assert request.value.ok, request.value.status
        assert request.value.url.endswith("/api/preferences" if restricted else "/api/media")
        manage.media_once(case.cfg)
        if kind == "missing":
            owner.get_by_text("查看图片").wait_for()
            assert owner.locator(".media-note").is_visible()
            break
        try:
            if restricted:
                progress = owner.get_by_role("progressbar", name="正在下载到手机")
                try:
                    progress.wait_for()
                    assert progress.evaluate("p => p.value < p.max")
                finally:
                    proceed.set()
            owner.locator(".media-preview").wait_for(timeout=55000 if slow else 9500)
        except Exception:
            print(owner.inner_text(), errors, page.evaluate("violations"))
            raise
        if not index:
            align(".markdown h4:nth-of-type(2)")
        else:
            align(".markdown h4:nth-of-type(2)", -160)
        snap(kind)
        owner.locator(".media-preview").click()
        if index:
            page.get_by_text("1 / 3", exact=True).wait_for()
            pdf_has_content()
            snap("pdf-full")
            page.evaluate("""() => {
              const getPage = reading.pdf.getPage.bind(reading.pdf);
              reading.pdf.getPage = n => {
                if (n === 2) {
                  reading.pdf.getPage = getPage;
                  throw new Error('unreadable page');
                }
                return getPage(n);
              };
            }""")
            page.get_by_text("下一页").click()
            page.get_by_text("2 / 3", exact=True).wait_for()
            assert "无法显示" in page.inner_text(".viewer-status")
            assert not page.locator(".viewer-surface canvas").count()
            page.get_by_text("下一页").click()
            page.get_by_text("3 / 3", exact=True).wait_for()
            pdf_has_content()
            page.get_by_text("上一页").click()
            page.get_by_text("2 / 3", exact=True).wait_for()
            pdf_has_content()
            page.get_by_text("上一页").click()
            page.get_by_text("1 / 3", exact=True).wait_for()
        else:
            snap("image-full")
        page.get_by_label("放大", exact=True).click()
        assert "150%" in page.locator(".viewer-zoom").inner_text()
        if index:
            case.turn = case.hook["turn_id"] = str(uuid4())
            case.trigger(last_assistant_message="图注已经核对完毕。")
            page.evaluate("sync()")
            page.get_by_text("图注已经核对完毕。").wait_for()
            assert page.is_visible(".media-viewer") and "150%" in page.inner_text(".viewer-zoom")
            pdf_has_content()
        page.get_by_label("放大", exact=True).click()
        if not index:
            assert page.locator(".viewer-map").is_visible()
            snap("detail")
            transform = page.locator(".viewer-surface").evaluate("el => el.style.transform")
            page.mouse.move(188, 420)
            page.mouse.down()
            page.mouse.move(235, 397, steps=4)
            page.mouse.up()
            assert page.locator(".viewer-surface").evaluate("el => el.style.transform") != transform
        page.get_by_text("适应屏幕").click()
        assert "100%" in page.locator(".viewer-zoom").inner_text()
        save(pdf if index else plot)
        if index:
            ios_save(pdf, "Figure 1.pdf", "application/pdf")
        else:
            ios_save(plot, "cell_fate_umap.png", "image/png")
        page.keyboard.press("Escape")
        page.wait_for_selector(".media-viewer", state="detached")
    if restricted:
        # A truncated body must not trigger a second ticket or a permission hint.
        image = page.locator(".attachment").first
        previous = len(media)
        downloads.put("truncate")
        with page.expect_response(lambda r: media_action(r.request) == "media_request"):
            image.get_by_text("查看图片").click()
        manage.media_once(case.cfg)
        retry = image.get_by_text("重试", exact=True)
        retry.wait_for()
        assert "下载" in image.inner_text() and "授权" not in image.inner_text()
        assert len(media) == previous + 1
        snap("interrupted")
        # A user-initiated retry can be cancelled even after HTTP 200.
        proceed = threading.Event()
        downloads.put(proceed)
        with page.expect_response(lambda r: media_action(r.request) == "media_request"):
            retry.click()
        manage.media_once(case.cfg)
        try:
            image.get_by_role("progressbar", name="正在下载到手机").wait_for()
            image.get_by_text("取消", exact=True).click()
            assert page.evaluate("reading === null")
            assert len(media) == previous + 2
        finally:
            proceed.set()
        image.get_by_text("查看图片", exact=True).wait_for()
    # Cancel before claim. A subsequent Bridge poll must not pick this up.
    with page.expect_response(
        lambda r: media_action(r.request) == "media_request" and r.ok
    ) as pending:
        page.locator(".attachment").first.get_by_text("查看图片").click()
    with page.expect_response(lambda r: media_action(r.request) == "media_cancel" and r.ok):
        page.locator(".attachment").first.get_by_text("取消", exact=True).click()
    assert page.locator(".attachment").first.get_by_text("查看图片").is_visible()
    assert phone.get("/api/media/" + pending.value.json()["id"]).status_code == 404
    if restricted:
        for action in ("media_request", "media_fetch", "media_cancel"):
            assert ("/api/preferences", action) in actions
        for action in ("media_claim", "media_upload"):
            assert ("/api/messages", action) in actions
        assert {"pdf.min.mjs", "pdf.worker.min.mjs"} <= scripts
    # A real application denial must remain distinguishable from an empty gateway 403.
    phone.post("/api/preferences", json={"action": "mobile", "sync": False}).raise_for_status()
    # Apply the permission change before requesting the attachment.
    page.evaluate("sync()")
    # Poll without page-side eval, which strict CSP forbids.
    for _ in range(300):
        if page.evaluate("items.length > 0 && items.every(i => !i.can_reply)"):
            break
        page.wait_for_timeout(100)
    else:
        raise AssertionError("reply permissions did not update")
    image = page.locator(".attachment").first
    with page.expect_response(
        lambda r: (
            media_action(r.request) == "media_request"
            and r.status == 403
            and r.headers.get("content-type", "").startswith("application/json")
        )
    ) as denied:
        image.get_by_text("查看图片").click()
    detail = denied.value.json()["detail"]
    assert "全文同步已暂停" in detail
    image.get_by_text(detail, exact=False).wait_for()
    align(".markdown h4:nth-of-type(2)")
    snap("paused")
    for width in (320, 375, 430):
        page.set_viewport_size(dict(width=width, height=750))
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
    assert not errors and not page.evaluate("violations"), (errors, page.evaluate("violations"))
    print(
        "PASS restricted gateway" if restricted else "PASS direct",
        "progress, diagram, image, PDF, zoom, save, iOS handoff, missing file, cancel, denial, widths",
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--plot", type=Path)
    parser.add_argument("--diagram", type=Path)
    parser.add_argument("--webkit", action="store_true")
    parser.add_argument("--slow", action="store_true", help="Stream PNG and PDF for over 30s each")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        chromium = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        plot, pdf = documents(chromium, args.plot)
        browser = (
            playwright.webkit.launch(executable_path=os.getenv("WEBKIT_PATH"))
            if args.webkit
            else chromium
        )
        graph = args.diagram.read_text() if args.diagram else FLOW
        output = args.output.resolve() if args.output else None
        try:
            for restricted in (False, True):
                page = browser.new_page(
                    viewport={"width": 390, "height": 844},
                    device_scale_factor=3,
                    is_mobile=True,
                    has_touch=True,
                    locale="zh-CN",
                    timezone_id="Asia/Shanghai",
                    service_workers="block",
                )
                fixture = MobileTests("test_roundtrip")
                try:
                    fixture.setUp()
                    test_reader(
                        page,
                        fixture,
                        plot,
                        pdf,
                        output if restricted else None,
                        graph,
                        restricted=restricted,
                        slow=args.slow,
                    )
                finally:
                    page.close()
                    fixture.doCleanups()
        finally:
            browser.close()
            if chromium != browser:
                chromium.close()


if __name__ == "__main__":
    main()

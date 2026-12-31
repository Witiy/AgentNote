"""Encrypted project-file UI using the real relay and an isolated temporary computer."""

import contextlib
import json
import os
import sys
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reader_smoke import documents  # noqa: E402
from test_mobile_client import MobileTests, manage  # noqa: E402

LONG = "项目文件名很长_" + "table_" * 22 + ".csv"


def prepare(case, browser):
    phone = case.server()
    case.enable()
    results = case.cwd / "results"
    results.mkdir()
    inbox = case.cwd / "uploads"
    inbox.mkdir(mode=0o700)
    (case.cwd / "private-data.csv").write_text("restricted")
    (inbox / "new.txt").write_text("Keep me")
    plot, pdf = documents(browser, None)
    (results / "pca.png").write_bytes(plot)
    (results / "report.pdf").write_bytes(pdf)
    (results / LONG).write_text(
        "sample,count,group\n" + "".join(f"S{i},100,A\n" for i in range(128))
    )
    (results / "README.md").write_text("# 结果\n<img src=x onerror=alert(1)>")
    (results / "run.log").write_text("Task 1\nWARN Task 2\n")
    case.trigger(last_assistant_message="已完成 128 个样本的质控。")
    with manage.mobile_db() as db:
        scope = db.execute("SELECT scope FROM projects").fetchone()[0]
        db.execute(
            "INSERT INTO file_grants VALUES(?,?,?,?,?)",
            (
                scope,
                os.urandom(32).hex(),
                manage.listener_node(),
                json.dumps(["results"]),
                "uploads",
            ),
        )
        manage.file_pin_roots(db, scope, str(case.cwd), ["results"], "uploads")
        code = manage.file_pair_code(db, db.execute("SELECT * FROM file_grants").fetchone())
    stop = threading.Event()

    def poll():
        while not stop.is_set():
            # A superseded request can be cancelled between the claim and commit.
            with contextlib.suppress(manage.AgentNoteError):
                manage.file_once(case.cfg)
            stop.wait(0.06)

    worker = threading.Thread(target=poll, daemon=True)
    worker.start()
    case.addCleanup(worker.join, 5)
    case.addCleanup(stop.set)
    return phone, code


def run(page, case, phone, code):
    errors = []
    page.on("pageerror", lambda exc: errors.append(exc))
    page.set_default_timeout(13000)
    page.goto(case.url)
    page.fill("#token", phone.headers["Authorization"].split()[1])
    page.check("#remember")
    page.click("#loginSubmit")
    page.locator("#recentRows .session-row").first.click()
    page.click("#threadFiles")
    desk = page.locator("#appFiles")

    def tap(name):
        desk.get_by_role("button", name=name, exact=True).click()

    def entry(name):
        return desk.locator(".fd-entry-main").filter(has_text=name).first

    def fits(key):
        assert not errors, errors
        assert page.evaluate("""() => document.documentElement.scrollWidth <= innerWidth+1 &&
            [...document.querySelectorAll('#appFiles, .fd-main,.fd-head,.fd-foot, .fd-body:not(.fd-preview)')].every(el=>el.scrollWidth<=el.clientWidth+2)"""), (
            key
        )
        if os.getenv("FILES_UI_SHOTS"):
            page.screenshot(path=str(Path(os.environ["FILES_UI_SHOTS"]) / f"{key}.png"))

    desk.get_by_label("文件配对码").fill(code)
    fits("pair")
    tap("配对并打开文件")
    entry("results").wait_for()
    assert "private-data" not in desk.inner_text()
    entry("results").click()
    entry(LONG).wait_for()
    fits("mobile")
    page.set_viewport_size(dict(width=320, height=568))
    fits("small")
    entry(LONG).click()
    desk.locator("tbody").wait_for()
    fits("mobile-table")
    page.set_viewport_size(dict(width=1440, height=900))
    fits("desktop")
    tap("下一页")
    desk.get_by_text("S124", exact=True).wait_for()
    tap("返回")
    entry("pca.png").click()
    desk.locator(".fd-visual img").wait_for()
    page.set_viewport_size(dict(width=1194, height=834))
    fits("ipad")
    tap("返回")
    entry("report.pdf").click()
    desk.locator(".fd-visual canvas").wait_for()
    tap("返回")
    entry("README.md").click()
    desk.locator(".markdown").wait_for()
    assert not desk.locator(".markdown img").count()
    tap("查看源码")
    desk.locator(".fd-code").wait_for()
    tap("返回")
    entry("run.log").click()
    desk.locator(".fd-log").wait_for()
    tap("跟随")
    with (case.cwd / "results/run.log").open("a") as f:
        f.write("NEW ROW\n")
    desk.locator(".fd-log").get_by_text("NEW ROW").wait_for()
    tap("暂停")
    tap("下载")
    with page.expect_download() as saved:
        tap("保存原件")
    assert saved.value.path().read_text().endswith("NEW ROW\n")
    tap("返回目录")
    page.set_viewport_size(dict(width=390, height=844))
    tap("网格视图")
    desk.locator("img.fd-thumb").first.wait_for()
    fits("gallery")
    tap("列表视图")
    field = desk.get_by_placeholder("搜索项目内的文件和目录")
    field.fill("pca")
    field.press("Enter")
    desk.get_by_text("文件和目录搜索").wait_for()
    assert desk.locator(".fd-entry-main").count() == 1
    tap("文件操作 pca.png")
    page.get_by_role("button", name="收藏 pca.png", exact=True).last.click()
    page.locator(".fd-sheet").get_by_label("关闭", exact=True).click()
    tap("收藏")
    entry("pca.png").wait_for()
    tap("上传文件")
    with page.expect_file_chooser() as picker:
        tap("拖放单个文件或选择本机文件")
    picker.value.set_files({"name": "new.txt", "mimeType": "text/plain", "buffer": b"new content"})
    tap("确认上传")
    desk.get_by_text("确认另存").wait_for()
    fits("conflict")
    tap("确认另存")
    desk.get_by_text("上传完成").wait_for()
    assert (case.cwd / "uploads/new.txt").read_text() == "Keep me"
    assert (case.cwd / "uploads/new (1).txt").read_text() == "new content"
    tap("关闭文件")
    page.reload()
    page.locator("#threadFiles").wait_for()
    page.click("#threadFiles")
    entry("results").wait_for()
    tap("收藏")
    entry("pca.png").wait_for()
    assert not errors, errors
    tap("文件操作 pca.png")
    with page.expect_popup() as opened:
        page.locator(".fd-sheet").get_by_text("在新窗口预览", exact=True).click()
    preview = opened.value
    preview.locator(".fd-visual img").wait_for()
    assert "/file/" in preview.url and "pca" not in preview.url
    preview.close()
    print("Encrypted project files in Chromium passed")


def main():
    case = MobileTests("test_roundtrip")
    case.setUp()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
            phone, code = prepare(case, browser)
            page = browser.new_page(viewport=dict(width=390, height=844), service_workers="block")
            try:
                run(page, case, phone, code)
            finally:
                browser.close()
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()

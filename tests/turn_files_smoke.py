"""Real encrypted project previews, version checks and delivery to a simulated Codex."""

import argparse
import json
import os
import re
import sys
import threading
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_turn_files import files, fixture, m, mobile  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    output = parser.parse_args().output
    if output:
        output = output.resolve()
        output.mkdir(parents=True, exist_ok=True)
    case = mobile.MobileTests("test_roundtrip")
    stop = threading.Event()
    errors = []

    def pump():
        try:
            while not stop.is_set():
                if not m.file_once(case.cfg):
                    stop.wait(0.08)
        except Exception as exc:
            errors.append(str(exc))

    try:
        case.setUp()
        phone = case.server()
        case.enable()
        root = files(case)
        code = re.search(
            "anf_[0-9a-f]{96}",
            case.mobile("files", "readonly", "--allow", "results", confirm="FILES"),
        ).group()
        _, mid = fixture(case, "新增结果图 results/pca.png。对照图在 results/old.png。")
        worker = threading.Thread(target=pump, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
                page = browser.new_page(
                    viewport={"width": 390, "height": 844}, service_workers="block"
                )
                page.set_default_timeout(12000)
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.goto(case.url)
                page.evaluate(
                    "v=>localStorage.setItem('agentnote.phone',v)",
                    phone.headers["Authorization"][7:],
                )
                page.reload()
                page.click("#directory .session-row")
                page.wait_for_selector("#composer textarea")
                assert not page.is_visible(".turn-files")
                project = dict(source=case.cfg[2], device="owner", project="Study")
                page.evaluate(
                    "async ([p,c])=>{await pairFiles(p,c);refreshTurnFiles()}", [project, code]
                )
                card = page.locator(".turn-files")
                try:
                    card.locator(".turn-asset").first.wait_for()
                    assert card.locator(".turn-group").count() == 3
                    assert card.locator(".turn-asset").count() == 4
                    assert card.locator("img").count() == 2
                    assert "本轮生成的文件" in card.inner_text() and "已修改" in card.inner_text()
                    assert "回答中引用" in card.inner_text() and "report.pdf" in card.inner_text()
                    assert "other.png" not in card.inner_text()
                    page.wait_for_selector(".turn-picture.image img.fd-thumb")

                    def snap(name):
                        page.wait_for_timeout(180)
                        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
                        if output:
                            page.screenshot(path=output / (name + ".png"))

                    snap("phone")
                    card.locator(".turn-more", has_text="本轮文件").click()
                    groups = page.locator("#appFiles .fd-list .fd-group")
                    expect(groups).to_have_text(["新增 · 2", "已修改 · 1", "仅引用 · 1"])
                    page.get_by_role("button", name="关闭文件", exact=True).click()
                    card.locator(".turn-asset", has_text="pca.png").click()
                    page.wait_for_selector("#appFiles .fd-visual")
                    snap("image")
                    page.locator("#appFiles button", has_text="引用到对话").first.click()
                    page.wait_for_selector("#composer .file-chip")
                    page.fill("#composer textarea", "核对两个文件")
                    page.set_viewport_size({"width": 1194, "height": 834})
                    card.locator(".turn-asset", has_text="qc.tsv").click()
                    page.wait_for_selector("#appFiles table")
                    snap("ipad")
                    assert page.is_hidden("#sidebar")
                    assert page.evaluate("""() => {
                        const rect = id => document.getElementById(id).getBoundingClientRect();
                        return rect('cards').right <= rect('appFiles').left;
                    }""")
                    page.click('#appFiles [aria-label="全屏查看文件"]')
                    assert page.locator("#inbox").evaluate("el => el.inert")
                    page.click('#appFiles [aria-label="与对话并排"]')
                    assert not page.locator("#inbox").evaluate("el => el.inert")
                    page.set_viewport_size({"width": 1440, "height": 900})
                    snap("desktop")
                    assert page.is_visible("#sidebar")
                    assert page.evaluate("""() => {
                        const rect = id => document.getElementById(id).getBoundingClientRect();
                        return rect('sidebar').right <= rect('cards').left &&
                            rect('cards').right <= rect('appFiles').left;
                    }""")
                    page.locator("#appFiles button", has_text="引用到对话").first.click()
                    expect(page.locator("#composer .file-chip")).to_have_count(2, timeout=30000)
                    if page.locator("#appFiles[open]").count():
                        page.locator('#appFiles [aria-label="关闭文件"]').first.click()
                    assert page.input_value("#composer textarea") == "核对两个文件"
                    (root / "qc.tsv").write_text("ID\tvalue\nnew\t2\n")
                    page.click("#composer .solid")
                    page.wait_for_selector("dialog.file-review[open]")
                    assert not phone.get("/api/inbox?id=" + mid).json().get("followup")
                    page.locator("dialog.file-review button", has_text="使用当前版本").click()
                    page.click("#composer .solid")
                    for _ in range(300):
                        if page.evaluate(
                            "!document.querySelector('#composer .solid') || !document.querySelector('#composer textarea')?.value"
                        ):
                            break
                        page.wait_for_timeout(100)
                    else:
                        raise AssertionError("file message did not leave the composer")
                    q = phone.get("/api/inbox?id=" + mid).json()["followup"]
                    assert (
                        "文件引用" in q["text"]
                        and "qc.tsv" not in q["text"]
                        and "pca.png" not in q["text"]
                    )
                    m.bridge(once=True)
                    observed = [
                        json.loads(x) for x in (case.home / "proxy.log").read_text().splitlines()
                    ]
                    turns = [r["params"] for r in observed if r["method"] == "turn/start"]
                    assert len(turns) == 1
                    content = turns[0]["input"][0]["text"]
                    assert "results/qc.tsv" in content and "results/pca.png" in content
                    assert "results/old.png" not in content and str(case.cwd) not in content
                    assert turns[0]["sandboxPolicy"] == dict(type="readOnly", networkAccess=False)
                    assert not errors, errors
                except Exception:
                    print("errors", errors, "page", page.inner_text("body")[-800:])
                    if output:
                        page.screenshot(path=output / "error.png")
                    raise
                browser.close()
        finally:
            stop.set()
            worker.join(6)
    finally:
        case.doCleanups()
    print(
        "PASS encrypted output cards, cited-only path, tablet and desktop, draft revalidation, one read-only turn"
    )


if __name__ == "__main__":
    main()

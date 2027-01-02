"""Chromium WebCrypto ↔ Python AEAD on the production app with a temporary account.

Use --large for the complete 8 MiB roundtrip. No live accounts, production
files, external network requests, console logging of secrets, or real Codex.
"""

import argparse
import base64
import json
import os
import re
import sys
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mobile_client as mobile  # noqa: E402

manage = mobile.manage


def ready(page):
    # Poll through direct CDP evaluation. wait_for_function's page-side
    # eval is not available under a strict Content-Security-Policy.
    for _ in range(150):
        if page.evaluate("window.agentNoteReady && typeof pairFiles==='function' && fileActions"):
            return
        page.wait_for_timeout(100)
    raise AssertionError("file UI did not finish login")


def main():
    args = argparse.ArgumentParser()
    args.add_argument("--large", action="store_true")
    amount = (8192 if args.parse_args().large else 1000) * 1024
    case = mobile.MobileTests("test_roundtrip")
    try:
        case.setUp()
        phone = case.server()
        case.enable()
        (case.cwd / "incoming").mkdir(mode=0o700)
        (case.cwd / "reports").mkdir(mode=0o700)
        screen = case.mobile(
            "files", "upload", "--allow", "reports", "--inbox", "incoming", confirm="FILES"
        )
        code = re.search("anf_[0-9a-f]{96}", screen).group()
        project = dict(device="owner", source=case.cfg[2], project="Study")
        name = "sample-private.csv"
        payload = b"private_content_a9,300\n" * (amount // 23)
        payload += b" " * (amount - len(payload))
        body = base64.b64encode(payload).decode()
        forbidden = (name, body[:60], "private_content_a9", code[36:], "incoming", "reports")
        chunks = 0
        failures = []

        def verify_wire(path, value):
            nonlocal chunks
            if not isinstance(value, dict) or not value.get("action", "").startswith("file_"):
                return
            action = value["action"]
            if action in ("file_put", "file_result"):
                chunks += 1
            serialized = json.dumps(value, ensure_ascii=False)
            if (
                path not in ("/api/preferences", "/api/messages")
                or len(serialized.encode()) > 32768
            ):
                failures.append("gateway")
            if any(marker in serialized for marker in forbidden):
                failures.append("unexpected plaintext")

        stop = threading.Event()
        corrupt = threading.Event()
        original = manage.api

        def observed(url, path, token=None, payload=None):
            if corrupt.is_set() and payload and payload.get("action") == "file_result":
                # Simulate in-flight damage to a sealed response without
                # changing its length, index, ticket or the application code.
                raw = bytearray(base64.b64decode(payload["data"]))
                raw[-1] ^= 1
                payload = dict(payload, data=base64.b64encode(raw).decode())
            verify_wire(path, payload)
            return original(url, path, token, payload)

        def pump():
            try:
                while not stop.is_set():
                    if not manage.file_once(case.cfg):
                        stop.wait(0.25)
            except Exception:
                failures.append("file worker")
                raise

        def telephone(request):
            path = request.url.removeprefix(case.url)
            if request.method == "POST" and request.post_data:
                verify_wire(path, request.post_data_json)

        with patch.object(manage, "api", observed), sync_playwright() as runner:
            thread = threading.Thread(target=pump, daemon=True)
            thread.start()
            try:
                browser = runner.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
                page = browser.new_page(service_workers="block")
                page.on("pageerror", lambda _: failures.append("browser exception"))
                page.on("request", telephone)
                page.goto(case.url)
                page.evaluate(
                    'v=>localStorage.setItem("agentnote.phone",v)',
                    phone.headers["Authorization"][7:],
                )
                page.reload()
                ready(page)
                status = page.evaluate("([p,code])=>pairFiles(p,code)", [project, code])
                assert status["peer"] == code[4:36]
                assert not status.get("temporaryPair")
                page.reload()
                ready(page)
                assert page.evaluate(
                    """async p=>{
                    // Opening a file link and loading turn cards can race in a cold tab.
                    const client = await fileClient(p);
                    stopFileCalls(client.keyId);
                    const [pair, other] = await Promise.all([fileConnection(client), fileConnection(client)]);
                    return pair === other && pair?.key?.extractable===false && await filesPaired(p);
                }""",
                    project,
                )
                item = page.evaluate(
                    """async ([project,name,data])=>{
                    const dir=await fileRPC(project,{op:'list'});
                    return (await fileRPC(project,{
                      op:'upload',id:dir.uploadDir.id,requestId:crypto.randomUUID(),name,data
                    })).item;
                }""",
                    [project, name, body],
                )
                assert (case.cwd / "incoming" / name).read_bytes() == payload
                data = page.evaluate(
                    """async ([project,file])=>{
                    return (await fileRPC(project,{op:'download',id:file.id,version:file.version})).data;
                }""",
                    [project, item],
                )
                assert data == body and chunks >= 100

                assert page.evaluate(
                    """async project=>{
                    const dir = await fileRPC(project,{op:'list'});
                    const controller = new AbortController();
                    try {
                      await fileRPC(project, {
                        op:'upload',id:dir.uploadDir.id,requestId:crypto.randomUUID(),
                        name:'cancelled.txt',data:btoa('x'.repeat(180000)),
                      },{signal:controller.signal,onProgress:()=>controller.abort()});
                    } catch (e) {
                      return e.name==='AbortError' && fileSlots===0 && !fileCalls.size;
                    }
                }""",
                    project,
                )
                assert not (case.cwd / "incoming" / "cancelled.txt").exists()
                corrupt.set()
                assert page.evaluate(
                    """async project=>{
                    try{await fileRPC(project,{op:'status'});}
                    catch(e){return e.status===422 && e.message.includes('完整性');}
                }""",
                    project,
                )
                corrupt.clear()
                assert (
                    page.evaluate("async p=>(await fileRPC(p,{op:'status'})).project", project)
                    == project["project"]
                )
                assert page.evaluate(
                    """async p=>{
                    const client = await fileClient(p);
                    stopFileCalls(client.keyId);
                    const pending = fileConnection(client);
                    stopFileCalls(client.keyId);
                    return !await pending && !fileKeys.has(client.keyId);
                }""",
                    project,
                )
                page.evaluate("p=>forgetFiles(p)", project)
                assert not page.evaluate("p=>filesPaired(p)", project)
                browser.close()
            finally:
                stop.set()
                thread.join(4)
                assert not thread.is_alive()
        assert not failures, failures[:3]
        print(
            f"Encrypted file transport OK · {amount} bytes each direction · {chunks} sealed blocks"
        )
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()

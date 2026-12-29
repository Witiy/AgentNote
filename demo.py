"""Run a disposable loopback inbox and a real stdio MCP client. No push, Codex or public port."""

import argparse
import asyncio
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent
PY = sys.executable


async def exchange(home, phone, origin, check):
    params = StdioServerParameters(
        command=PY, args=["-IB", str(ROOT / "client/agentnote_mcp.py")], env={"HOME": str(home)}
    )
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(name, **kwargs):
            response = await session.call_tool(name, arguments=kwargs)
            if response.isError:
                raise RuntimeError(response.content[0].text)
            return response.structuredContent or json.loads(response.content[0].text)

        await call("notify", title="报告已生成", body="这是本机测试，所有消息将在退出后清理。")
        question = await call(
            "ask",
            title="报告格式",
            body="你想先看哪一份？",
            options=["PDF 报告", "Excel 表格"],
            ttl_seconds=600,
            wait_seconds=0,
        )
        if question["status"] != "pending":
            raise RuntimeError("测试问题未成功创建。")
        qid = question["question_id"]
        if check:
            async with httpx.AsyncClient(
                base_url=origin, trust_env=False, headers={"Authorization": "Bearer " + phone}
            ) as client:
                inbox = (await client.get("/api/inbox")).raise_for_status().json()
                if len(inbox["items"]) != 2 or inbox["items"][0]["id"] != qid:
                    raise RuntimeError("收件箱数据不符合预期。")
                (
                    await client.post(f"/api/questions/{qid}/reply", json={"answer": "PDF 报告"})
                ).raise_for_status()
                prefs = (await client.get("/api/preferences")).raise_for_status().json()
                prefs.pop("server_time")
                prefs["levels"]["ask"] = "off"
                (await client.post("/api/preferences", json=prefs)).raise_for_status()
                disabled = await call(
                    "ask", title="关闭测试", body="本条不应入箱。", wait_seconds=0
                )
                if disabled.get("delivery") != "off":
                    raise RuntimeError("关闭分类后未过滤提问。")
        else:
            print("在本机浏览器打开", origin)
            print("临时手机端令牌", phone, flush=True)
            print("打开「报告格式」并确认回复。有效期 10 分钟。按 Ctrl+C 退出。", flush=True)
        while question["status"] == "pending":
            question = await call(
                "wait_for_reply", question_id=qid, wait_seconds=0 if check else 15
            )
            if check and question.get("answer") != "PDF 报告":
                raise RuntimeError("MCP 未收到预期的回复。")
        if question["status"] == "answered":
            print("MCP 已收到回复", json.dumps(question["answer"], ensure_ascii=False), flush=True)
        else:
            print("问题已过期。")
        if not check:
            await asyncio.Event().wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="自动回复，验证后退出")
    args = parser.parse_args()
    os.umask(0o077)
    with TemporaryDirectory(prefix="agentnote-demo-") as temp, socket.socket() as sock:
        home = Path(temp)
        env = dict(
            os.environ,
            HOME=temp,
            AGENTNOTE_HOME=str(home / "state"),
            AGENTNOTE_SENDERS="127.0.0.1",
            AGENTNOTE_PROXY="0",
        )
        output = subprocess.check_output(
            [PY, "-IB", str(ROOT / "server/admin.py"), "init"], env=env, text=True
        )
        tokens = dict(re.findall(r"(agent|phone) = (\S+)", output))
        sock.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        cfg = home / ".config/agentnote/client.json"
        cfg.parent.mkdir(parents=True, mode=0o700)
        cfg.write_text(json.dumps({"url": origin, "token": tokens["agent"], "source": "本机演示"}))
        server = subprocess.Popen(
            [
                PY,
                "-IB",
                "-m",
                "uvicorn",
                "app:app",
                "--app-dir",
                str(ROOT / "server"),
                "--fd",
                str(sock.fileno()),
                "--no-access-log",
                "--no-proxy-headers",
                "--log-level",
                "warning",
            ],
            env=env,
            pass_fds=(sock.fileno(),),
            start_new_session=True,
        )
        try:
            for _ in range(120):
                if server.poll() is not None:
                    raise SystemExit("服务启动失败。")
                try:
                    if httpx.get(origin + "/healthz", trust_env=False, timeout=0.5).is_success:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
            else:
                raise SystemExit("本地服务超时。")
            asyncio.run(exchange(home, tokens["phone"], origin, args.check))
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass

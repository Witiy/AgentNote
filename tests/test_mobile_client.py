"""Real loopback server, hooks and phone requests. No account, live Codex or Web Push."""

import argparse
import asyncio
import contextlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect
from websockets.sync.server import serve, unix_serve

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "client"
sys.path.insert(0, str(CLIENT))
import agentnote_common as common  # noqa: E402
import agentnote_hook as hook  # noqa: E402
import agentnote_mcp as mcp  # noqa: E402
import manage  # noqa: E402


def fake_daemon(conn):
    # Policy failures intentionally close this connection with status 1011.
    with contextlib.suppress(ConnectionClosed):
        handle_connection(conn)


def handle_connection(conn):
    # WebSocket + JSON-RPC, never a real user session. Only the socket address is patched.
    thread = os.environ["TEST_THREAD"]
    turn = os.environ["TEST_TURN"]
    target = os.environ["TEST_NEXT"]
    fixture = os.environ.get("TEST_FAIL", "")

    def send(**data):
        conn.send(json.dumps(data))

    def answer():
        for t, kind, text in [
            (target, "commentary", "never share"),
            (turn, "final_answer", "stale answer"),
            (target, "final_answer", "mobile result"),
        ]:
            send(
                method="item/completed",
                params=dict(
                    threadId=thread, turnId=t, item=dict(type="agentMessage", phase=kind, text=text)
                ),
            )
        send(
            method="turn/completed",
            params=dict(threadId=thread, turn=dict(id=target, status="completed")),
        )

    for line in conn:
        message = json.loads(line)
        with (Path.home() / "proxy.log").open("a") as stream:
            print(line, file=stream)
        method = message.get("method")
        if method is None:
            assert "error" in message
            continue
        params = message.get("params", {})
        result = {}
        if method == "initialized":
            continue
        if method != "initialize":
            assert params["threadId"] == thread
        if method in ("thread/read", "thread/resume"):
            status = "active" if fixture == "busy" else "idle"
            result["thread"] = dict(
                id=thread,
                status=dict(type=status),
                cwd=str(Path.home()) if fixture == "moved" else os.environ["TEST_DIR"],
            )
            result["sandbox"] = dict(
                type="workspaceWrite" if fixture == "write" else "readOnly", networkAccess=False
            )
            result["approvalsReviewer"] = "user"
        if method == "thread/turns/list":
            result["data"] = [dict(id=target if fixture == "stale" else turn, status="completed")]
        if method == "turn/start":
            assert params["sandboxPolicy"] == dict(type="readOnly", networkAccess=False)
            result["turn"] = dict(id=target)
        if method == "turn/steer":
            assert params["expectedTurnId"] == target
            result["turnId"] = target
        send(id=message["id"], result=result)
        if method == "turn/start":
            send(method="item/commandExecution/requestApproval", id=999, params={})
            if not os.environ.get("TEST_WAIT"):
                answer()
        if method == "turn/steer":
            answer()


class MobileTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.home / "project one"
        self.cwd.mkdir()
        self.enterContext(contextlib.chdir(self.cwd))
        self.thread, self.turn, self.next = (str(uuid4()) for _ in range(3))
        self.enterContext(
            patch.dict(
                os.environ,
                HOME=str(self.home),
                CODEX_HOME=str(self.home / ".codex"),
                TEST_THREAD=self.thread,
                TEST_TURN=self.turn,
                TEST_NEXT=self.next,
                TEST_DIR=str(self.cwd),
            )
        )
        directory = self.home / ".codex" / "app-server-control"
        directory.mkdir(parents=True, mode=0o700)
        sock = directory / "app-server-control.sock"
        self.enterContext(patch.object(manage, "CODEX", directory.parent))
        try:
            # The production path is exercised on ordinary Linux CI runners.
            server = unix_serve(fake_daemon, path=str(sock))
            sock.chmod(0o600)
        except PermissionError:
            # Some hosted runners prohibit AF_UNIX. Keep the actual WebSocket transport.
            server = serve(fake_daemon, "127.0.0.1", 0)
            self.enterContext(
                patch.object(
                    manage,
                    "daemon",
                    lambda: connect(
                        f"ws://127.0.0.1:{server.socket.getsockname()[1]}",
                        proxy=None,
                        compression=None,
                        open_timeout=5,
                        close_timeout=2,
                    ),
                )
            )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.token = "an_agent_" + secrets.token_urlsafe(32)
        self.url = "https://example.org"
        self.config = common.config_file()
        self.config.parent.mkdir(mode=0o700, parents=True)
        self.store()
        self.hook = dict(
            session_id=self.thread,
            turn_id=self.turn,
            cwd=str(self.cwd),
            hook_event_name="Stop",
            last_assistant_message="only my answer",
            tool_input="do not forward",
        )
        self.messages = []
        self.policy = {"sync": True, "reply": True}
        self.event = {"action": "continue", "id": str(uuid4()), "text": "--version ; ' / $(exit 1)"}

    def store(self):
        manage.atomic(
            self.config, manage.encode(dict(url=self.url, source="school", token=self.token))
        )
        self.cfg = common.configuration()

    def enable(self, reply=True, steer=False):
        with patch("builtins.input", return_value="ENABLE"):
            manage.mobile_project(
                argparse.Namespace(operation="enable", project="Study", reply=reply, steer=steer)
            )

    def api(self, url, path, token, payload):
        self.assertEqual((url, path, token), (self.url, "/api/messages", self.token))
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode()), 32768)
        self.messages.append(payload)
        if payload.get("action") == "policy":
            return 200, self.policy
        if payload.get("action"):
            return 200, {"ok": True}
        return 200, dict(id=payload["id"], status="notice", delivery="silent")

    def test_project_local_privacy_and_limits(self):
        with patch.object(hook, "api", self.api):
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("only my", str(self.messages))
            self.assertNotIn("session", self.messages[-1])
            self.enable(reply=False)
            hook.deliver(dict(self.hook, last_assistant_message="基" * 120010), "Stop")
            result = self.messages[-1]
            self.assertEqual(result["chunks"], 24)
            self.assertTrue(result["truncated"])
            self.assertFalse(result["can_reply"])
            self.assertEqual(result["body"], "基" * 179 + "…")
            self.assertNotIn(self.thread, str(self.messages))
            self.assertNotIn(self.turn, str(self.messages))
            self.assertNotIn(str(self.cwd), str(self.messages))
            self.assertNotIn("do not forward", str(self.messages))
            self.assertEqual(common.bindings(self.cfg), {})
            self.messages.clear()
            self.enable()
            self.policy["sync"] = False
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("only my", str(self.messages))
            self.assertFalse(self.messages[-1]["can_reply"])
            self.assertFalse(common.bindings(self.cfg))
            self.policy["sync"] = True
            hook.deliver(self.hook, "Stop")
            self.assertTrue(self.messages[-1]["can_reply"])
            self.assertEqual(len(common.bindings(self.cfg)), 1)
            self.token = "an_agent_" + secrets.token_urlsafe(32)
            self.store()
            self.assertEqual(common.bindings(self.cfg), {})
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("full_text", self.messages[-1])

    def test_chunk_timeout_sends_complete_prefix(self):
        body = {"id": str(uuid4()), "project": "demo"}
        with (
            patch.object(hook, "api", self.api),
            patch.object(hook.time, "monotonic", side_effect=[0, 4]),
        ):
            hook.attach_text(self.cfg, body, "文" * 15000, deadline=3.5)
        self.assertTrue(body["truncated"])
        self.assertEqual(body["chunks"], 1)
        self.assertEqual(self.messages[0]["text"], "文" * 5000)

    def test_project_label_on_mcp_messages(self):
        seen = []

        def respond(req):
            payload = json.loads(req.content)
            seen.append(payload)
            return httpx.Response(
                200,
                json=dict(
                    id=payload["id"], status="pending" if payload["kind"] == "ask" else "notice"
                ),
            )

        def transport(*args):
            return httpx.AsyncClient(base_url=self.url, transport=httpx.MockTransport(respond))

        with patch.object(mcp, "transport", transport):
            asyncio.run(mcp.ask("标题", "内容", wait_seconds=0, project="Demo"))
            asyncio.run(mcp.notify("标题", "内容", category="progress", project="Demo"))
            asyncio.run(mcp.notify("标题", "内容"))
            self.assertEqual([item.get("project") for item in seen], ["Demo", "Demo", None])
            self.assertNotIn("project", seen[-1])
            with self.assertRaises(common.AgentNoteError):
                asyncio.run(mcp.notify("标题", "内容", project=str(self.cwd)))
            self.assertNotIn(str(self.cwd), str(seen))

    def test_reject_invalid_target_and_replay(self):
        self.enable()
        with patch.object(hook, "api", self.api):
            hook.deliver(self.hook, "Stop")
            row = next(iter(common.bindings(self.cfg).values()))
            job = dict(
                id=str(uuid4()),
                text="test",
                mode="reply",
                parent_id=row["mid"],
                project=row["project"],
                session=row["session"],
            )
            for field in ("session", "project", "parent_id", "mode", "id"):
                with self.subTest(field=field), self.assertRaises(common.AgentNoteError):
                    manage.run_job(self.cfg, {**job, field: "bad"}, row)
            for kind in ("stale", "busy", "moved", "write"):
                with (
                    self.subTest(kind=kind),
                    patch.dict(os.environ, TEST_FAIL=kind),
                    self.assertRaises(common.AgentNoteError),
                ):
                    manage.run_job(self.cfg, dict(job, id=str(uuid4())), row)
            self.assertNotIn("turn/start", (self.home / "proxy.log").read_text())
            manage.validate_job(self.cfg, job, "reply", row)
            with self.assertRaises(common.AgentNoteError):
                manage.validate_job(self.cfg, job, "reply", row)
            manage.mobile_project(argparse.Namespace(operation="disable"))
            self.assertFalse(common.bindings(self.cfg))
            with self.assertRaises(common.AgentNoteError):
                manage.validate_job(self.cfg, dict(job, id=str(uuid4())), "reply", row)

    def server(self):
        host = self.enterContext(socket.socket())
        host.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{host.getsockname()[1]}"
        env = dict(
            os.environ,
            AGENTNOTE_HOME=str(self.home / "data"),
            AGENTNOTE_SENDERS="127.0.0.1",
            AGENTNOTE_PROXY="0",
        )
        raw = subprocess.check_output(
            [sys.executable, "-IB", ROOT / "server/admin.py", "init"], env=env, text=True
        )
        tokens = dict(re.findall(r"(phone|agent) = (\S+)", raw))
        srv = subprocess.Popen(
            [
                sys.executable,
                "-IB",
                "-m",
                "uvicorn",
                "app:app",
                "--app-dir",
                ROOT / "server",
                "--no-access-log",
                "--no-proxy-headers",
                "--fd",
                str(host.fileno()),
                "--log-level",
                "warning",
            ],
            env=env,
            pass_fds=(host.fileno(),),
        )
        self.addCleanup(srv.wait, 10)
        self.addCleanup(srv.terminate)
        phone = self.enterContext(
            httpx.Client(
                base_url=self.url,
                headers={"Authorization": "Bearer " + tokens["phone"]},
                trust_env=False,
            )
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if srv.poll() is not None:
                self.fail("server stopped")
            try:
                if phone.get("/healthz", timeout=0.3).is_success:
                    return phone
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
        self.fail("server unavailable")

    def trigger(self, **kwargs):
        result = subprocess.run(
            [sys.executable, "-ISB", CLIENT / "agentnote_hook.py", "Stop"],
            input=json.dumps({**self.hook, **kwargs}).encode(),
            capture_output=True,
            check=True,
            timeout=8,
        )
        self.assertEqual((result.stdout, result.stderr), (b"{}\n", b""))

    def test_roundtrip(self):
        phone = self.server()
        pair = (
            phone.post("/api/preferences", json=dict(action="pair", role="agent", name="school"))
            .raise_for_status()
            .json()["code"]
        )
        with (
            patch("builtins.input", side_effect=["YES", self.url]),
            patch.object(manage.getpass, "getpass", return_value=pair),
        ):
            manage.configure(pair=True)
        self.cfg = common.configuration()
        self.assertNotEqual(self.cfg[1], self.token)
        self.enable(steer=True)
        self.trigger(last_assistant_message="全" * 15000)
        self.trigger(session_id=str(uuid4()), turn_id=str(uuid4()))

        def inbox():
            return phone.get("/api/inbox").raise_for_status().json()["items"]

        other, first = inbox()
        self.assertNotEqual(other["session"], first["session"])
        self.assertTrue(first["can_reply"])
        self.assertEqual(
            phone.get("/api/inbox?id=" + first["id"]).json()["full_text"], "全" * 15000
        )
        path = "/api/questions/" + first["id"] + "/reply"
        self.assertEqual(
            phone.post(path, json=self.event).raise_for_status().json()["status"], "queued"
        )
        manage.bridge(check=True)
        with patch.dict(os.environ, TEST_WAIT="1"), ThreadPoolExecutor(max_workers=1) as pool:
            bridge = pool.submit(manage.bridge, True)
            for _ in range(60):
                item = phone.get("/api/inbox?id=" + first["id"]).json()["followup"]
                if item["steerable"]:
                    break
                time.sleep(0.05)
            self.assertTrue(item["steerable"], item)
            # Stop from the daemon's own mobile turn must not generate a duplicate.
            self.trigger(turn_id=self.next)
            phone.post(
                path,
                json=dict(
                    action="steer", id=str(uuid4()), text="extra", running_id=self.event["id"]
                ),
            ).raise_for_status()
            bridge.result(timeout=12)
        result, other2, before = inbox()
        self.assertEqual(other2, other)
        self.assertEqual(result["session"], first["session"])
        self.assertEqual(result["body"], "mobile result")
        self.assertEqual(before["followup"]["status"], "completed")
        self.assertEqual(before["followup"]["steers"][0]["status"], "completed")
        self.assertEqual(before["followup"]["result_id"], result["id"])
        self.assertEqual(result["parent_id"], before["id"])
        # Second round-trip uses the newly received answer as its exact target.
        with patch.dict(os.environ, TEST_TURN=self.next, TEST_NEXT=str(uuid4())):
            phone.post(
                "/api/questions/" + result["id"] + "/reply", json=dict(self.event, id=str(uuid4()))
            ).raise_for_status()
            manage.bridge(once=True)
        self.assertEqual(inbox()[0]["parent_id"], result["id"])
        log = (self.home / "proxy.log").read_text().splitlines()
        starts = [json.loads(line) for line in log if "turn/start" in line]
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0]["params"]["input"][0]["text"], self.event["text"])
        self.assertTrue(any(json.loads(line).get("error") for line in log))

"""Real loopback server, hooks and phone requests. No account, live Codex or Web Push."""

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import io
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


def sign(row, payload):
    fields = [
        "agentnote.inherit.v1",
        payload["action"],
        payload["id"],
        row["mid"],
        row["session"],
        payload.get("running_id") or "",
        payload["text"],
    ]
    if payload.get("continue_after"):
        fields.append(payload["continue_after"])
    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.digest(row["project_key"].encode(), body, "sha256").hex()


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
            (target, "final_answer", os.environ.get("TEST_ANSWER", "mobile result")),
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
            raise AssertionError("Bridge must never answer requests for the original CLI")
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
                type="workspaceWrite" if fixture in ("write", "desktop") else "readOnly",
                networkAccess=fixture in ("network", "desktop"),
            )
            result["approvalsReviewer"] = (
                "auto_review" if fixture in ("reviewer", "desktop") else "user"
            )
            if method == "thread/resume":
                assert set(params) == {"threadId", "excludeTurns"}
        if method == "thread/turns/list":
            result["data"] = [dict(id=target if fixture == "stale" else turn, status="completed")]
        if method == "turn/start":
            if os.environ.get("TEST_INHERIT"):
                assert set(params) == {"threadId", "input", "clientUserMessageId"}
            else:
                assert params["sandboxPolicy"] == dict(type="readOnly", networkAccess=False)
            # A server request may use the same numeric id as the bridge's pending call.
            send(method="item/fileChange/requestApproval", id=message["id"], params={})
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
                    lambda *, history=False: connect(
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

    def enable(self, reply=True, steer=False, inherit=False, project="Study"):
        with (
            patch.object(manage, "require_private_terminal"),
            patch("builtins.input", return_value="INHERIT" if inherit else "ENABLE"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            manage.mobile_project(
                argparse.Namespace(
                    operation="enable", project=project, reply=reply, steer=steer, inherit=inherit
                )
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

    def test_outbox_retries_only_the_authorized_final_notice(self):
        self.enable()
        with patch.object(hook, "api", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                hook.deliver(self.hook, "Stop")
            with self.assertRaises(TimeoutError):
                hook.deliver(
                    dict(self.hook, hook_event_name="PermissionRequest", tool_name="Shell"),
                    "PermissionRequest",
                )
        with common.mobile_db() as db:
            (entry,) = db.execute("SELECT * FROM notice_outbox").fetchall()
            self.assertNotIn("do not forward", str(tuple(entry)))
            self.assertNotIn(self.token, str(tuple(entry)))
        with patch.object(hook, "api", self.api):
            hook.retry_notice(self.cfg)
            hook.retry_notice(self.cfg)
        self.assertEqual([m.get("action") for m in self.messages], ["policy", None])
        final = self.messages[-1]
        self.assertEqual(final["id"], hook.event_id(self.hook, self.token, self.cfg[2]))
        self.assertEqual(final["full_text"], self.hook["last_assistant_message"])
        self.assertNotIn("desktop_prompt", final)
        self.assertNotIn("job_id", final)
        self.assertNotIn("tool_input", final)
        self.assertIn(final["session"], common.bindings(self.cfg))

    def test_outbox_drops_old_turn_or_removed_grant(self):
        self.enable()
        for mode in ("newer", "removed"):
            with patch.object(hook, "api", return_value=(503, {})):
                with self.assertRaises(common.AgentNoteError):
                    hook.deliver(dict(self.hook, turn_id=str(uuid4())), "Stop")
            with common.mobile_db() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM notice_outbox").fetchone()[0], 1)
            with patch.object(hook, "api", self.api):
                if mode == "newer":
                    hook.deliver(dict(self.hook, turn_id=self.next), "Stop")
                else:
                    self.mobile("disable")
                self.messages.clear()
                hook.retry_notice(self.cfg)
                self.assertFalse(self.messages)

    def test_outbox_expiry_and_generic_fallback(self):
        with patch.object(hook, "api", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                hook.deliver(self.hook, "Stop")
        with common.mobile_db() as db:
            row = db.execute("SELECT * FROM notice_outbox").fetchone()
            self.assertIsNone(row["answer"])
            self.assertIsNone(row["thread"])
            self.assertNotIn(str(self.cwd), str(tuple(row)))
        with patch.object(hook, "api", self.api):
            hook.retry_notice(self.cfg)
        self.assertNotIn("only my answer", str(self.messages))
        self.enable()
        with patch.object(hook, "api", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                hook.deliver(self.hook, "Stop")
        with common.mobile_db() as db:
            db.execute("UPDATE notice_outbox SET stamp=1")
        with patch.object(hook, "api", self.api):
            hook.retry_notice(self.cfg)
        self.assertEqual(len(self.messages), 1)
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM notice_outbox").fetchone())

    def test_outbox_only_transient_and_checks_current_policy(self):
        self.enable()
        with patch.object(hook, "api", return_value=(401, {})):
            with self.assertRaises(common.AgentNoteError):
                hook.deliver(self.hook, "Stop")
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM notice_outbox").fetchone())
        with patch.object(hook, "api", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                hook.deliver(self.hook, "Stop")
        self.policy["sync"] = False
        with patch.object(hook, "api", self.api):
            hook.retry_notice(self.cfg)
        self.assertNotIn("only my answer", str(self.messages))
        self.assertFalse(self.messages[-1]["can_reply"])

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

    def mobile(self, *args, confirm=""):
        result = io.StringIO()
        with (
            patch.object(manage, "require_private_terminal"),
            contextlib.redirect_stdout(result),
            patch.object(sys, "argv", ["manage.py", "mobile", *args]),
            patch("builtins.input", return_value=confirm),
        ):
            manage.main()
        return result.getvalue()

    def test_secret_not_printed_into_pipes(self):
        with (
            patch.object(hook, "api", self.api),
            patch("builtins.input", return_value="INHERIT"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.policy["supports_inherit"] = True
            with self.assertRaisesRegex(common.AgentNoteError, "交互终端"):
                manage.mobile_project(
                    argparse.Namespace(
                        operation="enable", project="Exam", reply=True, steer=False, inherit=True
                    )
                )
            self.assertIsNone(common.grant(self.cfg, str(self.cwd)))
            self.enable(inherit=True)
            with self.assertRaisesRegex(common.AgentNoteError, "交互终端"):
                manage.mobile_project(argparse.Namespace(operation="key"))
            with self.assertRaisesRegex(common.AgentNoteError, "交互终端"):
                manage.mobile_project(argparse.Namespace(operation="prompts", mode="on"))

    def prompts_on(self):
        return self.mobile("prompts", "on", confirm="PROMPTS")

    def submit_input(self, text, **kwargs):
        event = dict(self.hook, hook_event_name="UserPromptSubmit", prompt=text, **kwargs)
        hook.deliver(event, "UserPromptSubmit")

    def test_optional_prompts_exact_turn_and_grant(self):
        self.policy.update(supports_prompts=True, prompt_sync=True)
        with patch.object(hook, "api", self.api):
            self.submit_input("unshared")
            self.assertEqual(self.messages, [])
            with self.assertRaises(common.AgentNoteError):
                self.prompts_on()
            self.enable(reply=False)
            self.mobile("prompts", "on", confirm="ENABLE")
            self.assertIn("电脑提示词关闭", self.mobile("list"))
            self.submit_input("before consent")
            self.assertFalse(self.messages[-1]["prompt_allowed"])
            self.prompts_on()
            self.assertIn("电脑提示词已授权", self.mobile("list"))
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("desktop_prompt", self.messages[-1])
            self.assertNotIn("before consent", str(self.messages))
            other = str(uuid4())
            turn = str(uuid4())
            self.submit_input("child event", turn_id=turn, agent_type="helper")
            self.submit_input("private", session_id="bad", turn_id=turn)
            self.submit_input("question " + "🧪" * 4050, turn_id=turn)
            activity = self.messages[-1]
            self.assertEqual(activity["state"], "running")
            self.assertNotIn("question", str(self.messages))
            self.assertNotIn(turn, str(self.messages))
            self.submit_input("another", turn_id=other)
            hook.deliver(dict(self.hook, turn_id=other), "Stop")
            self.assertEqual(self.messages[-1]["desktop_prompt"], "another")
            self.assertFalse(self.messages[-1]["prompt_truncated"])
            hook.deliver(dict(self.hook, turn_id=turn, last_assistant_message="长" * 60000), "Stop")
            self.assertEqual(self.messages[-1]["id"], activity["id"])
            self.assertTrue(self.messages[-1]["prompt_truncated"])
            self.assertEqual(len(self.messages[-1]["desktop_prompt"]), 4000)
            self.assertNotIn("question", str(self.messages[:-1]))
            self.submit_input("too late", turn_id=turn)
            with common.mobile_db() as db:
                self.assertFalse(
                    db.execute("SELECT 1 FROM prompt_turns WHERE prompt IS NOT NULL").fetchone()
                )

    def test_live_prompt_requires_explicit_capabilities_and_matching_grant(self):
        self.enable()
        self.policy.update(
            supports_prompts=True,
            prompt_sync=True,
            supports_live_prompts=True,
            live_prompt_sync=True,
        )
        with patch.object(hook, "api", self.api):
            self.submit_input("no local consent")
            self.assertFalse(self.messages[-1]["prompt_allowed"])
            self.assertNotIn("no local consent", str(self.messages))
            self.assertIn("提交后", self.prompts_on())
            for key in (
                "sync",
                "supports_prompts",
                "prompt_sync",
                "supports_live_prompts",
                "live_prompt_sync",
            ):
                for value in (None, False, 1, "true"):
                    with self.subTest(key=key, value=value), patch.dict(self.policy, {key: value}):
                        self.messages.clear()
                        self.submit_input("private", turn_id=str(uuid4()))
                        self.assertNotIn("private", str(self.messages))
                        self.assertNotIn("prompt_truncated", self.messages[-1])
            text = "🔍" * 4100
            self.submit_input(text, turn_id=self.next)
            active = self.messages[-1]
            self.assertEqual(active["desktop_prompt"], text[:4000])
            self.assertTrue(active["prompt_truncated"])
            self.assertEqual(active["state"], "running")
            self.assertNotIn(self.thread, str(active))
            self.assertNotIn(self.next, str(active))
            self.assertNotIn(str(self.cwd), str(active))
            self.assertNotIn("do not forward", str(active))
            self.submit_input("duplicate", turn_id=self.next)
            self.assertNotIn("duplicate", str(self.messages))
            hook.deliver(dict(self.hook, turn_id=self.next), "Stop")
            self.assertEqual(self.messages[-1]["id"], active["id"])
            self.assertEqual(self.messages[-1]["desktop_prompt"], text[:4000])
            self.submit_input("too late", turn_id=self.next)
            self.assertNotIn("too late", str(self.messages))

    def test_live_prompt_guard_during_policy_and_fallback_after_network_failure(self):
        self.enable()
        self.prompts_on()
        self.policy.update(
            supports_prompts=True,
            prompt_sync=True,
            supports_live_prompts=True,
            live_prompt_sync=True,
        )

        def disconnect(url, path, token, payload):
            if payload.get("action") == "activity":
                raise OSError("connection closed")
            return self.api(url, path, token, payload)

        with patch.object(hook, "api", disconnect):
            with self.assertRaises(OSError):
                self.submit_input("retained only for Stop")
            hook.deliver(self.hook, "Stop")
            self.assertEqual(self.messages[-1]["desktop_prompt"], "retained only for Stop")

        def revoke(url, path, token, payload):
            result = self.api(url, path, token, payload)
            self.mobile("prompts", "off")
            self.prompts_on()
            return result

        with patch.object(hook, "api", revoke):
            self.submit_input("revoked while waiting", turn_id=self.next)
            self.assertEqual(self.messages[-1]["action"], "policy")
            self.assertNotIn("revoked while waiting", str(self.messages))

    def test_prompt_revocation_phone_jobs_and_secrets(self):
        self.policy.update(
            supports_prompts=True,
            prompt_sync=True,
            supports_live_prompts=True,
            live_prompt_sync=True,
        )
        self.enable()
        self.prompts_on()
        with patch.object(hook, "api", self.api):
            self.submit_input("before switch")
            self.mobile("prompts", "off")
            with common.mobile_db() as db:
                self.assertFalse(db.execute("SELECT 1 FROM prompt_turns").fetchone())
            self.prompts_on()
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("desktop_prompt", self.messages[-1])
            for reason in (
                "submit-paused",
                "stop-paused",
                "expired",
                "secret",
                "key",
                "interrupt",
                "new-grant",
            ):
                with self.subTest(reason=reason):
                    turn = str(uuid4())
                    text = {"secret": self.token, "key": "anp_" + secrets.token_urlsafe(18)}.get(
                        reason, "test question"
                    )
                    self.messages.clear()
                    self.policy["prompt_sync"] = reason != "submit-paused"
                    self.submit_input(text, turn_id=turn)
                    if reason in ("submit-paused", "secret", "key"):
                        self.assertNotIn(text, str(self.messages))
                    else:
                        self.assertEqual(self.messages[-1]["desktop_prompt"], text)
                    self.messages.clear()
                    self.policy["prompt_sync"] = reason != "stop-paused"
                    if reason == "expired":
                        with common.mobile_db() as db:
                            db.execute("UPDATE prompt_turns SET stamp=0")
                    if reason == "interrupt":
                        event = dict(self.hook, hook_event_name="Interrupt", turn_id=turn)
                        hook.deliver(event, "Interrupt")
                        self.assertEqual(self.messages[-1]["state"], "interrupted")
                    if reason == "new-grant":
                        self.enable()
                        self.assertIn("电脑提示词关闭", self.mobile("list"))
                        self.prompts_on()
                    hook.deliver(dict(self.hook, turn_id=turn), "Stop")
                    self.assertNotIn("desktop_prompt", self.messages[-1])
                    self.assertNotIn(text, str(self.messages))
            row = next(iter(common.bindings(self.cfg).values()))
            with common.mobile_db() as db:
                db.execute(
                    "INSERT INTO runs VALUES(?,?,?,?)",
                    (str(uuid4()), row["session"], self.next, int(time.time())),
                )
            self.submit_input("from phone", turn_id=self.next)
            self.assertEqual(self.messages[-1]["action"], "policy")
            hook.deliver(dict(self.hook, turn_id=self.next), "Stop")
            self.assertNotIn("from phone", str(self.messages))
            self.submit_input("must clear", turn_id=str(uuid4()))
            self.mobile("disable")
            with common.mobile_db() as db:
                self.assertFalse(db.execute("SELECT 1 FROM prompt_turns").fetchone())

    def test_prompt_legacy_policy_and_local_revoke_while_sending(self):
        self.enable()
        self.prompts_on()

        def legacy(url, path, token, payload):
            if payload.get("action") == "policy" and "source" in payload:
                return 422, {}
            return self.api(url, path, token, payload)

        with patch.object(hook, "api", legacy):
            self.submit_input("old server")
            hook.deliver(self.hook, "Stop")
            self.assertNotIn("prompt_allowed", self.messages[-1])
            self.assertNotIn("desktop_prompt", self.messages[-1])
            self.assertTrue(self.messages[-1]["can_reply"])
        self.policy.update(supports_prompts=True, prompt_sync=True)
        with patch.object(hook, "api", self.api):
            self.submit_input("invalidated", turn_id=self.next)
            original = hook.attach_text

            def revoke(*args):
                self.mobile("prompts", "off")
                return original(*args)

            with patch.object(hook, "attach_text", revoke):
                hook.deliver(dict(self.hook, turn_id=self.next), "Stop")
            self.assertFalse(self.messages[-1]["prompt_allowed"])
            self.assertNotIn("desktop_prompt", self.messages[-1])

    def test_reconfigure_drops_old_prompt_grants_and_cache(self):
        self.policy.update(
            supports_prompts=True,
            prompt_sync=True,
            supports_live_prompts=True,
            live_prompt_sync=True,
        )
        self.enable()
        self.prompts_on()
        with patch.object(hook, "api", self.api):
            self.submit_input("old account only")
        with (
            patch("builtins.input", side_effect=["YES", self.url, "school"]),
            patch.object(
                manage.getpass, "getpass", return_value="an_agent_" + secrets.token_urlsafe(32)
            ),
            patch.object(manage, "api", side_effect=[(200, {"version": "0.6.0"}), (404, {})]),
        ):
            manage.configure()
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM prompt_turns").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM prompt_grants").fetchone())
        self.store()
        self.assertIn("电脑提示词关闭", self.mobile("list"))

    def test_v04_migration_confirmation_and_project_isolation(self):
        self.enable(steer=True)
        with common.mobile_db() as db:
            db.execute("DROP TABLE inherited_grants")
        with patch.object(hook, "api", self.api):
            hook.deliver(self.hook, "Stop")
            original = next(iter(common.bindings(self.cfg).values()))
            self.assertEqual(common.permission_mode(original), "readonly")
            with self.assertRaisesRegex(common.AgentNoteError, "v0.5"):
                self.mobile("permissions", "inherit", confirm="INHERIT")
            self.policy["supports_inherit"] = True
            self.mobile("permissions", "inherit", confirm="ENABLE")
            self.assertEqual(common.bindings(self.cfg)[original["session"]], original)
            child = self.cwd / "child"
            child.mkdir()
            with contextlib.chdir(child):
                self.enable(project="Second")
                hook.deliver(dict(self.hook, cwd=str(child), turn_id=str(uuid4())), "Stop")
                other = self.messages[-1]["session"]
            self.assertEqual(len(common.bindings(self.cfg)), 2)
            result = self.mobile("permissions", "inherit", confirm="INHERIT")
            upgraded = common.grant(self.cfg, str(self.cwd))
            secret = upgraded["project_key"]
            self.assertRegex(secret, r"^anp_[A-Za-z0-9_-]{24}$")
            self.assertIn(secret, result)
            self.assertTrue(upgraded["steer"])
            self.assertNotEqual(original["scope"], upgraded["scope"])
            self.assertEqual(set(common.bindings(self.cfg)), {other})
            self.assertEqual(common.permission_mode(common.grant(self.cfg, str(child))), "readonly")
            self.assertNotIn(secret, self.mobile("list"))
            self.assertNotIn(secret, self.mobile("key", confirm="NO"))
            self.assertIn(secret, self.mobile("key", confirm="SHOW"))
            hook.deliver(dict(self.hook, turn_id=str(uuid4())), "Stop")
            self.assertEqual(self.messages[-1]["permission_mode"], "inherit")
            self.assertNotIn(secret, str(self.messages))
            self.mobile("permissions", "inherit")
            self.assertEqual(common.grant(self.cfg, str(self.cwd)), upgraded)
            self.mobile("permissions", "readonly")
            self.assertIsNone(common.grant(self.cfg, str(self.cwd))["project_key"])
            self.assertEqual(set(common.bindings(self.cfg)), {other})
            with common.mobile_db() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM inherited_grants").fetchone()[0], 0
                )
                self.assertEqual(len(db.execute("PRAGMA table_info(projects)").fetchall()), 6)

    def test_inherited_jobs_need_exact_proof_and_live_grant(self):
        self.policy["supports_inherit"] = True
        with patch.object(hook, "api", self.api):
            self.enable(steer=True, inherit=True)
            hook.deliver(self.hook, "Stop")
            row = next(iter(common.bindings(self.cfg).values()))
            payload = dict(self.event, text='新一轮 "检查"\n下一行 🧪')
            job = dict(
                id=payload["id"],
                text=payload["text"],
                mode="reply",
                project=row["project"],
                parent_id=row["mid"],
                session=row["session"],
                permission_mode="inherit",
                proof=sign(row, payload),
            )
            for changes in (
                {"permission_mode": "readonly"},
                {"permission_mode": None},
                {"text": "other"},
                {"proof": None},
                {"proof": "0" * 64},
                {"id": str(uuid4())},
                {"mode": "steer"},
                {"running_id": str(uuid4())},
            ):
                with self.subTest(changes=changes), self.assertRaises(common.AgentNoteError):
                    manage.run_job(self.cfg, {**job, **changes}, row)
            after = str(uuid4())
            continued = dict(
                job, continue_after=after, proof=sign(row, dict(payload, continue_after=after))
            )
            manage.verify_permission(row, continued, "reply", None)
            for tampered in (
                dict(continued, continue_after=str(uuid4())),
                dict(job, proof=continued["proof"]),
                dict(job, continue_after=after),
            ):
                with self.assertRaises(common.AgentNoteError):
                    manage.verify_permission(row, tampered, "reply", None)
            steering = dict(payload, action="steer", id=str(uuid4()), running_id=job["id"])
            extra = dict(
                job,
                id=steering["id"],
                mode="steer",
                running_id=job["id"],
                proof=sign(row, steering),
            )
            with self.assertRaises(common.AgentNoteError):
                manage.validate_job(self.cfg, extra, "steer", row, str(uuid4()))
            self.policy.pop("supports_inherit")
            with self.assertRaises(common.AgentNoteError):
                manage.run_job(self.cfg, job, row)
            self.policy.update(supports_inherit=True, job_valid=True)
            with (
                patch.object(
                    manage.LocalCodex,
                    "attach",
                    side_effect=lambda _, **kw: self.mobile("permissions", "readonly"),
                ),
                self.assertRaises(common.AgentNoteError),
            ):
                manage.run_job(self.cfg, job, row)
            with self.assertRaises(common.AgentNoteError):
                manage.validate_job(self.cfg, extra, "steer", row, job["id"])
            self.assertFalse((self.home / "proxy.log").exists())

    def test_revocation_during_attach_blocks_submit(self):
        with (
            patch.object(hook, "api", self.api),
            # Both RPCs are mocked here. An idle socket can outlive the test's environment.
            patch.object(manage, "daemon", side_effect=contextlib.nullcontext),
            patch.object(manage.LocalCodex, "submit") as submit,
        ):
            for inherit in (False, True):
                self.policy.update(supports_inherit=True, reply=True, job_valid=True)
                self.enable(inherit=inherit)
                hook.deliver(self.hook, "Stop")
                row = next(iter(common.bindings(self.cfg).values()))
                job = dict(
                    id=str(uuid4()),
                    mode="reply",
                    text="test",
                    project=row["project"],
                    parent_id=row["mid"],
                    session=row["session"],
                )
                if inherit:
                    job.update(
                        permission_mode="inherit", proof=sign(row, dict(job, action="continue"))
                    )
                change = {"job_valid": False}
                with (
                    self.subTest(inherit=inherit),
                    patch.object(
                        manage.LocalCodex,
                        "attach",
                        side_effect=lambda _, **kw: self.policy.update(change),
                    ),
                    self.assertRaisesRegex(common.AgentNoteError, "追问已失效"),
                ):
                    manage.run_job(self.cfg, job, row)
                self.assertEqual(self.messages[-1]["job_id"], job["id"])
                self.assertEqual(self.messages[-1]["source"], self.cfg[2])
            submit.assert_not_called()

    def test_no_inheritance_after_server_downgrade_or_reauthorization(self):
        self.policy["supports_inherit"] = True
        with patch.object(hook, "api", self.api):
            self.mobile("enable", "--project", "One", "--inherit", confirm="INHERIT")
            before = common.grant(self.cfg, str(self.cwd))
            self.assertTrue(before["reply"])
            hook.deliver(self.hook, "Stop")
            self.assertTrue(self.messages[-1]["can_reply"])
            self.policy.pop("supports_inherit")
            hook.deliver(dict(self.hook, turn_id=str(uuid4())), "Stop")
            self.assertFalse(self.messages[-1]["can_reply"])
            self.assertNotIn("key_id", self.messages[-1])
            self.assertFalse(common.bindings(self.cfg))
            self.policy["supports_inherit"] = True
            self.mobile("enable", "--project", "One", "--inherit", confirm="INHERIT")
            after = common.grant(self.cfg, str(self.cwd))
            self.assertNotEqual(before["project_key"], after["project_key"])
            self.mobile("disable")
            self.assertIsNone(common.grant(self.cfg, str(self.cwd)))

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
            for kind in ("stale", "busy", "moved", "write", "network", "reviewer"):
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
        self.token = tokens["agent"]
        self.store()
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
            [
                sys.executable,
                "-ISB",
                CLIENT / "agentnote_hook.py",
                kwargs.get("hook_event_name", "Stop"),
            ],
            input=json.dumps({**self.hook, **kwargs}).encode(),
            capture_output=True,
            check=True,
            timeout=8,
        )
        self.assertEqual((result.stdout, result.stderr), (b"{}\n", b""))

    def test_prompts_real_hook_and_phone_pause(self):
        # A real HTTP service and isolated hook processes; no calls to Codex.
        phone = self.server()
        self.enable()
        self.prompts_on()

        def conversation():
            result = phone.get("/api/inbox?catalog=1").raise_for_status().json()
            (item,) = result["catalog"]
            self.assertNotIn("AN-00", str(result))
            return item

        self.trigger(hook_event_name="UserPromptSubmit", prompt="AN-001 新会话第一条输入")
        item = conversation()
        self.assertTrue(item["temporary"])
        self.assertTrue(item["prompt_allowed"])
        self.assertEqual(item["task"], "running")
        self.assertFalse(common.bindings(self.cfg))
        q = dict(
            chat=1,
            session=item["session"],
            device=item["device"],
            project=item["project"],
            source=item["source"],
        )

        def chat():
            return phone.get("/api/inbox", params=q).raise_for_status().json()

        pending = chat()
        self.assertEqual(pending["items"], [])
        self.assertEqual(pending["pending_input"]["text"], "AN-001 新会话第一条输入")
        self.assertEqual(pending["pending_input"]["id"], item["id"])
        self.trigger()
        result = chat()
        self.assertIsNone(result["pending_input"])
        self.assertEqual(result["items"][0]["id"], item["id"])
        self.assertEqual(str(result).count("AN-001"), 1)
        self.assertFalse(conversation().get("temporary"))

        self.trigger(
            hook_event_name="UserPromptSubmit", turn_id=self.next, prompt="AN-002 正在进行的第二轮"
        )
        self.assertEqual(conversation()["task"], "running")
        pending = chat()
        self.assertEqual(len(pending["items"]), 1)
        self.assertEqual(pending["pending_input"]["text"], "AN-002 正在进行的第二轮")
        self.trigger(turn_id=self.next)
        result = chat()
        self.assertIsNone(result["pending_input"])
        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(str(result).count("AN-002"), 1)
        self.assertEqual(conversation()["task"], "completed")

        interrupted = str(uuid4())
        self.trigger(
            hook_event_name="UserPromptSubmit", turn_id=interrupted, prompt="AN-003 中途停止"
        )
        self.assertEqual(chat()["pending_input"]["text"], "AN-003 中途停止")
        self.trigger(hook_event_name="Interrupt", turn_id=interrupted)
        self.assertEqual(conversation()["task"], "failed")
        self.assertIsNone(chat()["pending_input"])
        self.assertNotIn("AN-003", str(chat()))

        def sync(enabled):
            phone.post(
                "/api/preferences", json=dict(action="organize", id=item["id"], prompt_sync=enabled)
            ).raise_for_status()

        sync(False)
        paused = str(uuid4())
        self.trigger(hook_event_name="UserPromptSubmit", turn_id=paused, prompt="PRIVATE-TEST-005")
        self.assertEqual(conversation()["task"], "running")
        self.assertIsNone(chat()["pending_input"])
        self.trigger(turn_id=paused, last_assistant_message="第五轮测试完成")
        self.assertEqual(conversation()["task"], "completed")
        self.assertEqual(chat()["items"][0]["full_text"], "第五轮测试完成")
        self.assertNotIn("PRIVATE-TEST-005", str(chat()))
        sync(True)
        resumed = str(uuid4())
        self.trigger(hook_event_name="UserPromptSubmit", turn_id=resumed, prompt="AN-006 恢复同步")
        self.assertEqual(chat()["pending_input"]["text"], "AN-006 恢复同步")
        self.trigger(turn_id=resumed)
        result = chat()
        self.assertIsNone(result["pending_input"])
        self.assertEqual(len(result["items"]), 4)
        self.assertEqual(str(result).count("AN-006"), 1)
        self.assertNotIn("PRIVATE-TEST-005", str(result))

    def test_live_desktop_to_phone_same_conversation(self):
        phone = self.server()
        self.enable()
        self.prompts_on()
        self.trigger(hook_event_name="UserPromptSubmit", prompt="AN-004 Project Alpha 样本 A、B、C")
        self.trigger(last_assistant_message="Sample_A 100 万，Sample_B 200 万，Sample_C 300 万")
        entry = phone.get("/api/inbox").raise_for_status().json()["items"][0]
        question = "项目叫什么？增加 Sample_D 400 万后各占多少？"
        answer = "Project Alpha。A 10%，B 20%，C 30%，D 40%。"
        phone.post(
            "/api/questions/" + entry["id"] + "/reply", json=dict(self.event, text=question)
        ).raise_for_status()
        with patch.dict(os.environ, TEST_ANSWER=answer):
            manage.bridge(once=True)
        # A second hook from the daemon's own mobile turn must not duplicate this input.
        self.trigger(hook_event_name="UserPromptSubmit", turn_id=self.next, prompt=question)
        self.trigger(turn_id=self.next, last_assistant_message=answer)
        result = (
            phone.get(
                "/api/inbox",
                params=dict(
                    chat=1,
                    session=entry["session"],
                    device=entry["device"],
                    source=entry["source"],
                    project=entry["project"],
                ),
            )
            .raise_for_status()
            .json()
        )
        latest, first = result["items"]
        self.assertEqual(first["followup"]["text"], question)
        self.assertEqual(first["followup"]["result_id"], latest["id"])
        self.assertEqual(latest["full_text"], answer)
        self.assertFalse(latest.get("desktop_prompt"))
        self.assertIsNone(result["pending_input"])
        log = (self.home / "proxy.log").read_text().splitlines()
        (start,) = [json.loads(line) for line in log if "turn/start" in line]
        self.assertEqual(start["params"]["threadId"], self.thread)
        self.assertEqual(start["params"]["input"][0]["text"], question)

    def test_roundtrip(self):
        self.roundtrip(False)

    def test_inherit_roundtrip(self):
        with patch.dict(os.environ, TEST_INHERIT="1", TEST_FAIL="desktop"):
            self.roundtrip(True)

    def roundtrip(self, inherit):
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
        self.enable(steer=True, inherit=inherit)
        self.trigger(last_assistant_message="全" * 15000)
        self.trigger(session_id=str(uuid4()), turn_id=str(uuid4()))

        def inbox():
            return phone.get("/api/inbox").raise_for_status().json()["items"]

        other, first = inbox()
        self.assertEqual(first["permission_mode"], "inherit" if inherit else "readonly")

        def verified(event, item):
            if not inherit:
                return event
            row = common.bindings(self.cfg)[item["session"]]
            self.assertNotIn(row["project_key"], str(item))
            self.assertEqual(
                item["key_id"], hashlib.sha256(row["project_key"].encode()).hexdigest()[:24]
            )
            return dict(event, permission_mode="inherit", proof=sign(row, event))

        self.assertNotEqual(other["session"], first["session"])
        self.assertTrue(first["can_reply"])
        self.assertEqual(
            phone.get("/api/inbox?id=" + first["id"]).json()["full_text"], "全" * 15000
        )
        path = "/api/questions/" + first["id"] + "/reply"
        self.assertEqual(
            phone.post(path, json=verified(self.event, first)).raise_for_status().json()["status"],
            "queued",
        )
        manage.bridge(check=True)
        with patch.dict(os.environ, TEST_WAIT="1"), ThreadPoolExecutor(max_workers=1) as pool:
            bridge = pool.submit(manage.bridge, True)
            for _ in range(200):
                item = phone.get("/api/inbox?id=" + first["id"]).json()["followup"]
                if item["steerable"]:
                    break
                time.sleep(0.05)
            self.assertTrue(item["steerable"], item)
            # Stop from the daemon's own mobile turn must not generate a duplicate.
            self.trigger(turn_id=self.next)
            phone.post(
                path,
                json=verified(
                    dict(
                        action="steer",
                        id=str(uuid4()),
                        text="追加说明 🔍",
                        running_id=self.event["id"],
                    ),
                    first,
                ),
            ).raise_for_status()
            bridge.result(timeout=12)
        result, other2, before = inbox()
        self.assertEqual(other2, other)
        self.assertEqual(result["session"], first["session"])
        self.assertEqual(result["permission_mode"], first["permission_mode"])
        self.assertEqual(result["body"], "mobile result")
        self.assertEqual(before["followup"]["status"], "completed")
        self.assertEqual(before["followup"]["steers"][0]["status"], "completed")
        self.assertEqual(before["followup"]["result_id"], result["id"])
        self.assertEqual(result["parent_id"], before["id"])
        # Second round-trip uses the newly received answer as its exact target.
        with patch.dict(os.environ, TEST_TURN=self.next, TEST_NEXT=str(uuid4())):
            phone.post(
                "/api/questions/" + result["id"] + "/reply",
                json=verified(dict(self.event, id=str(uuid4())), result),
            ).raise_for_status()
            manage.bridge(once=True)
        self.assertEqual(inbox()[0]["parent_id"], result["id"])
        log = (self.home / "proxy.log").read_text().splitlines()
        starts = [json.loads(line) for line in log if "turn/start" in line]
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[0]["params"]["input"][0]["text"], self.event["text"])
        self.assertTrue(all("method" in json.loads(line) for line in log))
        # A successful steer has no independent turn. Its reservation must
        # not suppress the next real desktop turn during the 120s ACK window.
        desktop = str(uuid4())
        self.trigger(hook_event_name="UserPromptSubmit", turn_id=desktop, prompt="desktop")
        with common.mobile_db() as db:
            self.assertEqual(db.execute("SELECT turn FROM desktop_runs").fetchone()[0], desktop)
        if inherit:
            self.assertTrue(
                all(
                    set(msg["params"]) == {"threadId", "input", "clientUserMessageId"}
                    for msg in starts
                )
            )

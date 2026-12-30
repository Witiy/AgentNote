"""A live PermissionRequest has one short-lived, explicitly signed decision."""

import hashlib
import hmac
import io
import json
import signal
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

common, hook = mobile.common, mobile.hook
ARGS = ["PermissionRequest", "--mobile-approval"]


def sign(key, request, choice):
    fields = [
        "agentnote.approval.v1",
        request["id"],
        request["session"],
        request["project"],
        request["tool"],
        request["command"],
        request["reason"],
        choice,
    ]
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return hmac.new(key.encode(), data, hashlib.sha256).hexdigest()


def decision(choice):
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": choice},
        }
    }


class ApprovalHook(unittest.TestCase):
    def setUp(self):
        fx = self.fx = mobile.MobileTests("test_roundtrip")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.event = dict(
            hook_event_name="PermissionRequest",
            session_id=fx.thread,
            turn_id=fx.turn,
            cwd=str(fx.cwd),
            tool_name="Bash",
            tool_input={"command": "printf '核对结果\\n'", "description": "检查运行环境"},
        )
        self.policy = dict(sync=True, reply=True, supports_inherit=True, supports_approvals=True)
        self.calls = []
        self.vote = "allow"
        self.reply = {}
        self.mutate = lambda action: None
        self.addCleanup(signal.signal, signal.SIGALRM, signal.getsignal(signal.SIGALRM))

    def enable(self):
        with patch.object(hook, "api", self.relay):
            self.fx.enable(inherit=True)
        project = common.grant(self.fx.cfg, self.event["cwd"])
        self.key = project["project_key"]
        self.session = common.session_key(project["scope"], self.fx.thread)
        with common.mobile_db() as db:
            db.execute("INSERT INTO approval_grants VALUES(?,?)", (project["scope"], uuid4().hex))

    def relay(self, url, path, token, payload):
        action = payload.get("action")
        self.calls.append(action)
        self.mutate(action)
        if action == "policy":
            return 200, self.policy
        if action == "approval_request":
            self.request = payload.copy()
            return 200, dict(ok=True, state="waiting", expires_at=int(time.time()) + 120)
        if action == "approval_poll":
            proof = sign(self.key, self.request, self.vote)
            return 200, {**dict(state="decided", decision=self.vote, proof=proof), **self.reply}
        if action == "approval_close":
            self.closed = payload["handled"]
            return 200, {"ok": True}
        return self.fx.api(url, path, token, payload)

    def invoke(self, event=None, *, args=ARGS):
        self.calls.clear()
        self.fx.messages.clear()
        self.closed = None
        raw = json.dumps(event or self.event).encode()
        out = io.StringIO()
        with (
            patch.object(hook, "api", self.relay),
            patch.object(hook.time, "sleep", return_value=None),
            patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw))),
            patch.object(sys, "argv", ["hook", *args]),
            redirect_stdout(out),
        ):
            hook.main()
        return json.loads(out.getvalue())

    def test_one_use_allow_and_deny(self):
        self.enable()
        self.assertEqual(self.invoke(), decision("allow"))
        self.assertEqual(
            self.calls, ["policy", "approval_request", "approval_poll", "policy", "approval_close"]
        )
        self.assertTrue(self.closed)
        payload = self.request
        self.assertEqual(payload["session"], self.session)
        self.assertEqual(payload["key_id"], hashlib.sha256(self.key.encode()).hexdigest()[:24])
        for secret in (self.fx.thread, self.fx.turn, self.event["cwd"], self.key):
            self.assertNotIn(secret, str(payload))
        self.vote = "deny"
        command = "*** Begin Patch\n*** Add File: notes.md\n+说明\n*** End Patch\n"
        event = dict(self.event, tool_name="apply_patch", tool_input=dict(command=command))
        self.assertEqual(self.invoke(event), decision("deny"))
        self.assertNotEqual(self.request["id"], payload["id"])
        self.assertEqual(self.request["command"], command)
        self.assertEqual(self.request["reason"], "")
        self.assertFalse(self.fx.messages)

    def test_explicit_local_grant_and_capability_required(self):
        with patch.object(hook, "api", self.relay):
            self.fx.enable(inherit=True)
        self.assertEqual(self.invoke(), {})
        self.assertEqual(self.calls, [None])
        row = common.grant(self.fx.cfg, self.event["cwd"])
        with common.mobile_db() as db:
            db.execute("INSERT INTO approval_grants VALUES(?,?)", (row["scope"], uuid4().hex))
        for k in self.policy:
            with self.subTest(field=k), patch.dict(self.policy, {k: False}):
                self.assertEqual(self.invoke(), {})
                self.assertEqual(self.calls, ["policy", None])
        self.assertEqual(self.invoke(args=["PermissionRequest"]), {})
        self.assertEqual(self.calls, [None])
        with common.mobile_db() as db:
            db.execute("DELETE FROM inherited_grants")
        self.assertEqual(self.invoke(), {})
        self.assertEqual(self.calls, [None])

    def test_ambiguous_or_sensitive_input_never_sent(self):
        self.enable()
        cases = [
            dict(agent_id="sub"),
            dict(is_subagent=True),
            dict(tool_name="mcp__db__read"),
            dict(session_id="x"),
            dict(turn_id=None),
            dict(cwd=str(self.fx.home)),
            dict(tool_input="opaque"),
            dict(tool_input=dict(command="x", other=True)),
            dict(tool_input=dict(command="x", description="network-access test.invalid:443")),
            dict(tool_input=dict(command="x", description="reason" * 100)),
            dict(tool_input=dict(command="x", description=self.fx.token)),
        ]
        for command in (
            "",
            "x" * 6001,
            "x\r",
            "foo\u202eabc",
            "x\0",
            self.key,
            self.fx.token,
            "network-access test.invalid",
            "export API_KEY=secret123",
            "cmd --password=abc",
            "curl -u user:password123 https://host.invalid",
            "mysql -pabc",
            "PGPASSWORD=hidden psql",
        ):
            cases.append(dict(tool_input=dict(command=command)))
        for fields in cases:
            with self.subTest(index=cases.index(fields)):
                self.assertEqual(self.invoke(dict(self.event, **fields)), {})
                self.assertNotIn("approval_request", self.calls)
                self.assertTrue(
                    all(
                        m["body"] == hook.MESSAGES["PermissionRequest"][2] for m in self.fx.messages
                    )
                )

    def test_replay_tampering_and_malformed_responses(self):
        self.enable()
        self.assertEqual(self.invoke(), decision("allow"))
        replay = sign(self.key, self.request, "allow")
        for response in (
            dict(proof=replay),
            dict(proof="00" * 32),
            dict(decision="always"),
            dict(proof=None),
            dict(state="expired"),
            dict(decision="deny"),
        ):
            self.reply = response
            self.assertEqual(self.invoke(), {})
            self.assertIs(self.closed, False)
        for field in ("session", "id", "project", "tool", "command", "reason"):
            with self.subTest(field=field):
                self.reply = {}

                def tamper(action):
                    if action == "approval_poll":
                        self.request[field] += "x"

                self.mutate = tamper
                self.assertEqual(self.invoke(), {})
                self.assertIs(self.closed, False)

    def test_expiry_revocation_and_failed_ack(self):
        self.enable()
        for mode in ("offline", "epoch", "policy", "late", "ack", "revoke_on_ack"):
            with self.subTest(mode=mode):
                self.policy["reply"] = True
                now = time.monotonic()

                def change(action):
                    nonlocal now
                    if action == "approval_poll":
                        if mode == "offline":
                            raise TimeoutError()
                        if mode == "epoch":
                            with common.mobile_db() as db:
                                db.execute(
                                    "UPDATE approval_grants SET approval_epoch=?", (uuid4().hex,)
                                )
                        if mode == "policy":
                            self.policy["reply"] = False
                        if mode == "late":
                            now += 121
                    if action == "approval_close":
                        if mode == "ack":
                            raise OSError()
                        if mode == "revoke_on_ack":
                            with common.mobile_db() as db:
                                db.execute("DELETE FROM approval_grants")

                self.mutate = change
                with patch.object(hook.time, "monotonic", side_effect=lambda: now):
                    self.assertEqual(self.invoke(), {})
                self.assertIn("approval_close", self.calls)
                self.assertEqual(self.calls.count("approval_request"), 1)
                self.assertFalse(self.fx.messages)

    def test_real_synchronous_hook_roundtrip(self):
        phone = self.fx.server()
        self.enable()
        self.event["tool_input"]["command"] = "mkdir -p 模拟项目"
        self.event["tool_input"]["sandbox_permissions"] = "require_escalated"
        with subprocess.Popen(
            [sys.executable, "-ISB", hook.__file__, *ARGS],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                proc.stdin.write(json.dumps(self.event).encode())
                proc.stdin.close()
                proc.stdin = None
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    items = phone.get("/api/inbox").json()["items"]
                    if items:
                        break
                    time.sleep(0.05)
                (item,) = items
                scope = {k: item[k] for k in ("source", "device", "project", "session")}
                (card,) = phone.get("/api/inbox", params=dict(chat=1, **scope)).json()["items"]
                req = card["approval"]
                self.assertEqual(req["command"], self.event["tool_input"]["command"])
                self.assertIn("沙箱外", req["reason"])
                proof = sign(self.key, dict(req, id=item["id"], **scope), "allow")
                phone.post(
                    "/api/preferences",
                    json=dict(
                        action="approval_decide", id=item["id"], decision="allow", proof=proof
                    ),
                ).raise_for_status()
                out, err = proc.communicate(timeout=12)
                self.assertEqual(
                    (proc.returncode, json.loads(out), err), (0, decision("allow"), b"")
                )
            finally:
                if proc.poll() is None:
                    proc.kill()

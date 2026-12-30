"""Client tests with private temporary HOME and no external calls."""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import agentnote_common as common
import agentnote_hook as hook
import agentnote_mcp as mcp
import manage


class ClientTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="client test ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        env = patch.dict(os.environ, HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)
        codex = self.home / ".codex"
        codex.mkdir(mode=0o700)
        paths = patch.multiple(
            manage,
            CODEX=codex,
            HOOKS=codex / "hooks.json",
            BACKUP=codex / "agentnote-hooks.backup.json",
        )
        paths.start()
        self.addCleanup(paths.stop)
        self.config = common.config_file()
        self.config.parent.mkdir(mode=0o700, parents=True)
        self.token = "an_agent_" + secrets.token_urlsafe(32)
        self.url = "https://notes.example.org:8443"
        common.validate(dict(url=self.url, token=self.token, source="Demo"))
        manage.atomic(
            self.config, manage.encode(dict(url=self.url, token=self.token, source="Demo"))
        )

    def test_origin(self):
        for url in (
            "http://example.org",
            "https://guest@example.org",
            "https://example.org/api",
            "https://example.org?x=y",
            "https://example.org#docs",
            "https://example.org:0",
            "https://example.org:",
            "https://bad host",
            "https://example.org:65536",
            "https://192.0.2.999",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                common.origin(url)
        for url in (
            "http://127.0.0.1:8765",
            "https://192.0.2.28",
            "https://notes.example.org",
            self.url,
            "https://[2001:db8::1]:8443",
        ):
            self.assertEqual(common.origin(url + "/"), url)

    def test_configure_before_replace(self):
        for status in (401, 404):
            answers = ["YES", "https://demo.example.org", "Test"]
            with (
                patch("builtins.input", side_effect=answers),
                patch.object(manage.getpass, "getpass", return_value=self.token),
                patch.object(manage, "api", side_effect=[(200, {"version": "0.2"}), (status, {})]),
            ):
                if status == 401:
                    with self.assertRaises(common.AgentNoteError):
                        manage.configure()
                    self.assertEqual(common.configuration()[0], self.url)
                else:
                    manage.configure()
                    self.assertEqual(common.configuration()[2], "Test")
        self.config.chmod(0o644)
        with self.assertRaises(common.AgentNoteError):
            common.configuration()

    def test_keep_other_hooks_and_detect_changes(self):
        groups = [{"hooks": [{"type": "command", "command": "another_tool"}]}]
        before = json.dumps({"hooks": {"Stop": groups}}).encode()
        manage.atomic(manage.HOOKS, before)
        manage.hooks("install")
        after = manage.HOOKS.read_bytes()
        manage.hooks("install")
        self.assertEqual(after, manage.HOOKS.read_bytes())
        self.assertEqual(manage.parse(after)["hooks"]["Stop"], groups + [manage.group("Stop")])
        self.assertEqual(manage.BACKUP.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(self.token, manage.BACKUP.read_text())
        manage.HOOKS.write_bytes(after + b" ")
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("rollback")
        manage.HOOKS.write_bytes(after)
        manage.hooks("rollback")
        self.assertEqual(manage.HOOKS.read_bytes(), before)
        manage.HOOKS.unlink()
        manage.hooks("install")
        manage.hooks("rollback")
        self.assertFalse(manage.HOOKS.exists())

    def test_duplicate_key_and_invalid_events_are_safe(self):
        bad = b'{"hooks": {}, "hooks": {}}'
        manage.atomic(manage.HOOKS, bad)
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("install")
        self.assertEqual(bad, manage.HOOKS.read_bytes())
        for payload in (b"not json", b'{"hook_event_name":"Stop","agent_id":"sub"}'):
            p = subprocess.run(
                [sys.executable, "-I", "-S", str(manage.HERE / "agentnote_hook.py"), "Stop"],
                input=payload,
                capture_output=True,
                timeout=8,
            )
            self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"{}\n", b""))

    def test_optional_prompt_hooks_restore_existing_install(self):
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("prompts")
        manage.hooks("install")
        previous = manage.HOOKS.read_bytes()
        saved = manage.BACKUP.read_bytes()
        for _ in range(2):
            manage.hooks("prompts")
            manage.hooks("install")
            entries = manage.parse(manage.HOOKS.read_bytes())["hooks"]
            for event in (*manage.EVENTS.values(), *manage.PROMPT_EVENTS):
                self.assertEqual(entries[event], [manage.group(event)])
                self.assertTrue(entries[event][0]["hooks"][0]["async"])
            self.assertEqual(entries["Interrupt"][0]["hooks"][0]["timeout"], 3)
            self.assertEqual(manage.BACKUP.read_bytes(), saved)
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("rollback")
        raw = manage.HOOKS.read_bytes()
        manage.HOOKS.write_bytes(raw + b" ")
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("prompts-rollback")
        manage.HOOKS.write_bytes(raw)
        manage.hooks("prompts-rollback")
        self.assertEqual(previous, manage.HOOKS.read_bytes())
        manage.hooks("rollback")
        self.assertFalse(manage.HOOKS.exists())

    def test_approval_hook_is_separate_stackable_and_revoked_before_restoring(self):
        with self.assertRaises(common.AgentNoteError):
            manage.hooks("approvals")
        other = {"type": "command", "command": "notify-other"}
        before = json.dumps({"hooks": {"PermissionRequest": [{"hooks": [other]}]}}).encode()
        manage.atomic(manage.HOOKS, before)
        manage.hooks("install")
        installed = manage.HOOKS.read_bytes()
        for first, second in (("approvals", "prompts"), ("prompts", "approvals")):
            manage.hooks(first)
            manage.hooks(second)
            both = manage.HOOKS.read_bytes()
            for action in ("install", "prompts", "approvals"):
                manage.hooks(action)
                self.assertEqual(manage.HOOKS.read_bytes(), both)
            entries = manage.parse(both)["hooks"]
            self.assertEqual(entries["Stop"], [manage.group("Stop")])
            self.assertEqual(entries["UserPromptSubmit"], [manage.group("UserPromptSubmit")])
            self.assertEqual(entries["PermissionRequest"][0], {"hooks": [other]})
            command = entries["PermissionRequest"][1]["hooks"][0]
            self.assertIs(command["async"], False)
            self.assertEqual(command["timeout"], 135)
            self.assertTrue(command["command"].endswith("PermissionRequest --mobile-approval"))
            self.assertEqual(
                (manage.CODEX / "agentnote-approvals.backup.json").stat().st_mode & 0o777, 0o600
            )
            with common.mobile_db(create=True) as db:
                db.execute(
                    "INSERT OR IGNORE INTO projects VALUES('scope','demo','/demo','demo',1,0)"
                )
                db.execute("INSERT INTO approval_grants VALUES('scope','epoch')")
            with self.assertRaises(common.AgentNoteError):
                manage.hooks(first + "-rollback")
            self.assertEqual(manage.HOOKS.read_bytes(), both)
            with common.mobile_db() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM approval_grants").fetchone()[0], 1
                )
            manage.hooks(second + "-rollback")
            manage.hooks(first + "-rollback")
            self.assertEqual(manage.HOOKS.read_bytes(), installed)
            with common.mobile_db() as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM approval_grants").fetchone()[0], 0
                )
                self.assertEqual(db.execute("SELECT count(*) FROM projects").fetchone()[0], 1)
        manage.hooks("rollback")
        self.assertEqual(manage.HOOKS.read_bytes(), before)

    def test_school_hook_upgrade_preserves_siblings_and_rejects_ambiguous_entries(self):
        command = manage.group("PermissionRequest")["hooks"][0]["command"]
        old = {"type": "command", "command": command}
        other = {"type": "command", "command": "notify-other"}
        entries = {
            "Stop": [manage.group("Stop")],
            "PermissionRequest": [{"hooks": [other, old], "matcher": "Bash"}],
        }
        before = json.dumps({"hooks": entries}).encode()
        manage.atomic(manage.HOOKS, before)
        manage.hooks("approvals")
        manage.hooks("approvals")
        (item,) = manage.parse(manage.HOOKS.read_bytes())["hooks"]["PermissionRequest"]
        self.assertEqual(item, {"matcher": "Bash", "hooks": [other, manage.approval_command()]})
        manage.hooks("approvals-rollback")
        self.assertEqual(manage.HOOKS.read_bytes(), before)
        for commands in ([old, old], [other], [dict(old, command=command + " --unknown")]):
            entries["PermissionRequest"] = [dict(hooks=commands)]
            raw = json.dumps({"hooks": entries}).encode()
            manage.atomic(manage.HOOKS, raw)
            with self.assertRaises(common.AgentNoteError):
                manage.hooks("approvals")
            self.assertEqual(manage.HOOKS.read_bytes(), raw)

    def test_fixed_notification_and_independent_approvals(self):
        sent = []

        def respond(url, path, token, body):
            self.assertEqual((url, path, token), (self.url, "/api/messages", self.token))
            sent.append(body)
            return 200, {"id": body["id"], "status": "notice", "delivery": "silent"}

        event = dict(
            hook_event_name="PermissionRequest",
            session_id="hidden",
            turn_id="hidden",
            tool_name="Bash",
            tool_input={"command": "hidden"},
            cwd="hidden",
            last_assistant_message="hidden",
        )
        with patch.object(hook, "api", respond):
            for call in ("a", "a", "b", None, None):
                hook.deliver(dict(event, call_id=call), "PermissionRequest")
            self.assertEqual(sent[0], sent[1])
            self.assertNotEqual(sent[0], sent[2])
            self.assertNotEqual(sent[3], sent[4])
            self.assertNotIn("hidden", json.dumps(sent))

    def test_suppression_and_reply(self):
        requests = []

        def respond(req):
            requests.append(req)
            if req.method == "GET":
                return httpx.Response(
                    200, json=dict(id=req.url.path.split("/")[-1], status="answered", answer="OK")
                )
            data = json.loads(req.content)
            if data["kind"] == "ask":
                if data["title"] == "blocked":
                    result = dict(status="suppressed", delivery="off")
                else:
                    result = dict(status="pending", delivery="push")
            else:
                result = dict(status="notice", delivery="silent")
            return httpx.Response(200, json=dict(id=data["id"], **result))

        def transport(url, token):
            return httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(respond))

        with patch.object(mcp, "transport", transport):
            self.assertEqual(asyncio.run(mcp.ask("blocked", "a"))["status"], "suppressed")
            self.assertEqual(asyncio.run(mcp.notify("b", "c", "progress"))["delivery"], "silent")
            question = asyncio.run(mcp.ask("allowed", "d", wait_seconds=0))
            reply = asyncio.run(mcp.wait_for_reply(question["question_id"], wait_seconds=0))
            self.assertEqual(reply["answer"], "OK")
            self.assertEqual(len(requests), 4)
            self.assertEqual(json.loads(requests[1].content)["category"], "progress")


if __name__ == "__main__":
    unittest.main()

"""Exercise the project launcher using only a temporary home and a synthetic Codex."""

import contextlib
import fcntl
import io
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import agentnote_common as common  # noqa: E402
import manage  # noqa: E402


class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "项目 1"
        self.cwd.mkdir()
        self.enterContext(contextlib.chdir(self.cwd))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(manage, "CODEX", self.home / ".codex"))
        self.enterContext(patch.object(manage, "HOOKS", manage.CODEX / "hooks.json"))
        path = common.config_file()
        path.parent.mkdir(mode=0o700, parents=True)
        cfg = dict(
            url="http://127.0.0.1:1", token="an_agent_" + secrets.token_urlsafe(32), source="Test"
        )
        manage.atomic(path, manage.encode(cfg))
        self.cfg = common.configuration()
        self.profile = common.profile_id(self.cfg)
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        self.answer = self.enterContext(patch("builtins.input", return_value="y"))
        self.exec = self.enterContext(patch.object(os, "execvp"))
        self.policy = self.enterContext(
            patch.object(manage, "post", return_value={"supports_inherit": True})
        )

    def launch(self):
        with (
            patch.object(manage, "check_start", return_value="0.7.2"),
            patch.object(manage, "ensure_bridge"),
        ):
            manage.start()

    def test_upgrade_keeps_grants_with_history_on_compatible_servers(self):
        self.launch()
        before = common.grant(self.cfg, str(self.cwd))
        with patch.object(manage, "daemon"), patch.object(manage, "LocalCodex"):
            for number in (
                "0.7.3",
                "0.8.0",
                "0.8.2",
                "0.9.0",
                "0.9.42",
                "0.10.0",
                "0.10.13",
                "0.11.0",
                "0.11.1",
                "0.12.0",
                "0.13.0",
                "0.13.5",
                "0.14.0",
                "0.14.5",
                "0.15.0",
                "0.15.5",
            ):
                with patch.object(
                    manage, "api", side_effect=[(200, {"version": number}), (404, {})]
                ):
                    self.assertEqual(manage.bridge(check=True), number)
            for number in (
                "0.6.1",
                "0.7.",
                "0.8.evil",
                "0.8.01",
                "0.9.01",
                "0.16.0",
                "0.010.1",
                "0.10.01",
                "1.0.0",
                None,
            ):
                with patch.object(manage, "api", return_value=(200, {"version": number})):
                    with self.assertRaises(manage.AgentNoteError):
                        manage.bridge(check=True)
        self.assertEqual(before, common.grant(self.cfg, str(self.cwd)))

    def test_single_consent_then_reuse_and_preserve_bindings(self):
        self.launch()
        self.answer.assert_called_once()
        row = common.grant(self.cfg, str(self.cwd))
        self.assertEqual(row["project"], self.cwd.name)
        self.assertTrue(
            all(row[k] for k in ("reply", "steer", "project_key", "epoch", "history_epoch"))
        )
        self.assertEqual(self.output.getvalue().count(row["project_key"]), 1)
        self.assertNotIn(self.cfg[1], self.output.getvalue())
        self.policy.assert_called_once_with(
            self.cfg, {"action": "policy", "project": self.cwd.name}
        )
        self.exec.assert_called_once_with(
            "codex", ["codex", "--remote", "unix://", "-C", str(self.cwd)]
        )
        common.remember_turn(row, str(uuid4()), str(uuid4()), str(uuid4()), replyable=True)
        bound = common.bindings(self.cfg)
        self.assertEqual(len(bound), 1)
        alias = self.home / "linked"
        alias.symlink_to(self.cwd)
        with contextlib.chdir(alias):
            self.launch()
        self.assertEqual(self.output.getvalue().count(row["project_key"]), 1)
        self.assertEqual(self.answer.call_count, 1)
        self.assertEqual(common.grant(self.cfg, str(alias)), row)
        self.assertEqual(common.bindings(self.cfg), bound)

    def test_no_upgrade_of_readonly_or_text_only_grant(self):
        with common.mobile_db(create=True) as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,1,0)",
                (uuid4().hex, self.profile, str(self.cwd), "Manual"),
            )
        row = common.grant(self.cfg, str(self.cwd))
        self.launch()
        self.assertEqual(row, common.grant(self.cfg, str(self.cwd)))
        self.answer.assert_not_called()
        self.policy.assert_not_called()
        self.assertNotIn("anp_", self.output.getvalue())
        self.exec.assert_called_once()

    def test_missing_hooks_show_guidance_only(self):
        manage.start_hooks(True)
        self.assertIn("hooks install", self.output.getvalue())
        self.assertIn("hooks prompts", self.output.getvalue())
        self.assertFalse(manage.HOOKS.exists())
        manage.CODEX.mkdir()
        entries = {e: [manage.group(e)] for e in ("Stop", *manage.PROMPT_EVENTS)}
        raw = manage.encode({"hooks": entries})
        manage.atomic(manage.HOOKS, raw)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            manage.start_hooks(True)
        self.assertNotIn("hooks prompts", output.getvalue())
        self.assertNotIn("hooks install", output.getvalue())
        self.assertEqual(manage.HOOKS.read_bytes(), raw)

    def test_child_directory_unique_name_and_no_path_in_policy(self):
        self.launch()
        child = self.cwd / self.cwd.name
        child.mkdir()
        with contextlib.chdir(child):
            self.launch()
        self.assertEqual(self.answer.call_count, 2)
        self.assertEqual(common.grant(self.cfg, str(child))["project"], self.cwd.name + "-2")
        self.assertNotIn(str(self.home), str(self.policy.call_args_list))
        self.assertEqual(manage.project_name(Path("/"), None, self.profile), "项目")
        self.assertEqual(manage.project_name(Path(self.cfg[1]), None, self.profile), "项目")
        self.assertLessEqual(len(manage.project_name(Path("x" * 80), None, self.profile)), 60)

    def test_reject_pipes_implicit_yes_and_empty_consent_without_side_effects(self):
        with (
            patch.object(manage, "check_start") as check,
            patch.object(manage, "ensure_bridge") as run,
        ):
            for stream in (sys.stdin, sys.stdout):
                with (
                    patch.object(stream, "isatty", return_value=False),
                    self.assertRaises(common.AgentNoteError),
                ):
                    manage.start()
            self.answer.assert_not_called()
            for answer in ("", "n", "yes", "ENABLE", "y extra"):
                self.answer.return_value = answer
                manage.start()
            check.assert_not_called()
            run.assert_not_called()
        self.policy.assert_not_called()
        self.exec.assert_not_called()
        self.assertFalse(common.config_file().with_name("mobile.sqlite3").exists())
        self.assertNotIn("anp_", self.output.getvalue())

    def test_no_partial_grants_or_secret_on_failure(self):
        self.policy.return_value = {}
        with self.assertRaises(common.AgentNoteError):
            self.launch()
        self.policy.return_value = {"supports_inherit": True}
        with (
            patch.object(manage, "add_history_grant", side_effect=common.AgentNoteError("limit")),
            self.assertRaises(common.AgentNoteError),
        ):
            self.launch()
        self.assertIsNone(common.grant(self.cfg, str(self.cwd)))
        self.assertNotIn("anp_", self.output.getvalue())
        self.exec.assert_not_called()

    def test_concurrent_grant_is_never_overwritten(self):
        def race(*args):
            with common.mobile_db(create=True) as db:
                db.execute(
                    "INSERT INTO projects VALUES(?,?,?,?,0,0)",
                    (uuid4().hex, self.profile, str(self.cwd), "Manual"),
                )
            return {"supports_inherit": True}

        self.policy.side_effect = race
        with self.assertRaises(common.AgentNoteError):
            self.launch()
        self.assertEqual(common.grant(self.cfg, str(self.cwd))["project"], "Manual")
        self.exec.assert_not_called()

    def test_start_only_for_missing_or_refused_daemon(self):
        with patch.object(subprocess, "run") as run, patch.object(manage, "bridge") as check:
            check.side_effect = common.AgentNoteError("wrong daemon")
            with self.assertRaises(common.AgentNoteError):
                manage.check_start()
            check.side_effect = ["0.7.2", manage.DaemonOffline(), "0.7.2"]
            self.assertEqual(manage.check_start(), "0.7.2")
            run.assert_not_called()
            self.assertEqual(manage.check_start(), "0.7.2")
            self.assertEqual(run.call_args.args[0], ["codex", "app-server", "daemon", "start"])
            self.assertEqual(run.call_count, 1)

    def test_manual_lock_stop_ticket_and_upgrade(self):
        lock = common.config_file().with_name("bridge.lock")
        with (
            os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as fp,
            patch.object(subprocess, "Popen") as launch,
        ):
            fcntl.flock(fp, fcntl.LOCK_EX)
            for ticket in ("", None, uuid4().hex):
                if ticket != "":
                    fp.seek(0)
                    fp.write(
                        manage.encode(dict(host=manage.bridge_host(), ticket=ticket, recover=True))
                    )
                    fp.truncate()
                    fp.flush()
                hint = "bridge --stop" if ticket else r"Ctrl\+C"
                with self.assertRaisesRegex(common.AgentNoteError, hint):
                    manage.ensure_bridge()
                self.assertFalse(lock.with_name("bridge.stop").exists())
            manage.bridge_watch(fp, False)
            manage.ensure_bridge()
            manage.bridge_control(stop=True)
            self.assertFalse(lock.with_name("bridge.stop").exists())
            watch = manage.bridge_watch(fp, True)
            manage.ensure_bridge()
            launch.assert_not_called()
            self.assertTrue(manage.bridge_continue(watch))
            with (
                patch.object(manage, "bridge_host", return_value="another node"),
                self.assertRaises(common.AgentNoteError),
            ):
                manage.ensure_bridge()
            manage.bridge_control(stop=True)
            self.assertFalse(manage.bridge_continue(watch))
            with self.assertRaises(common.AgentNoteError):
                manage.ensure_bridge()
            next_run = manage.bridge_watch(fp, True)
            self.assertTrue(manage.bridge_continue(next_run))
            with patch.object(manage, "bridge_files", return_value=()):
                self.assertFalse(manage.bridge_continue(next_run))
        self.assertIsNone(manage.bridge_state())

    def test_real_background_process_stop_and_reuse(self):
        # Use a real child and flock even on machines where binding sockets is forbidden.
        init = """
import contextlib, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv.pop(1)).parent))
import manage
manage.daemon = contextlib.nullcontext
manage.LocalCodex.initialize = lambda self: None
manage.main()
"""
        children = []
        popen = subprocess.Popen

        def launch(args, **kwargs):
            self.assertEqual(args[-2:], ["bridge", "--background"])
            self.assertTrue(kwargs["start_new_session"])
            for stream in ("stdin", "stdout", "stderr"):
                self.assertEqual(kwargs[stream], subprocess.DEVNULL)
            child = popen([*args[:2], "-c", init, *args[2:]], **kwargs)
            children.append(child)
            return child

        try:
            with patch.object(subprocess, "Popen", side_effect=launch):
                manage.ensure_bridge()
                manage.ensure_bridge()
            self.assertEqual(len(children), 1)
            self.assertTrue(manage.bridge_state()["ticket"])
            manage.bridge_control(stop=True)
            self.assertEqual(children[0].wait(timeout=9), 0)
            self.assertIsNone(manage.bridge_state())
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=5)

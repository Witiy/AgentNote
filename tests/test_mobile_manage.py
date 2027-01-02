"""Interactive permissions under an isolated home, without a real daemon, tty or cloud."""

import contextlib
import io
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import agentnote_common as common
import manage


class ManageTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "科研项目"
        self.cwd.mkdir()
        self.enterContext(contextlib.chdir(self.cwd))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch.object(manage, "HOOKS", self.home / ".codex/hooks.json"))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys.stdout, "isatty", return_value=True))
        path = common.config_file()
        path.parent.mkdir(mode=0o700, parents=True)
        cfg = dict(
            url="https://example.org", token="an_agent_" + secrets.token_urlsafe(32), source="Demo"
        )
        manage.atomic(path, manage.encode(cfg))
        self.cfg = common.configuration()
        self.profile = common.profile_id(self.cfg)
        self.policy = self.enterContext(
            patch.object(manage, "post", return_value={"supports_inherit": True})
        )
        self.stop_media = self.enterContext(patch.object(manage, "stop_media"))
        self.stop_progress = self.enterContext(patch.object(manage, "stop_progress"))
        self.enterContext(
            patch.object(manage, "api", side_effect=AssertionError("unexpected network"))
        )

    def row(self, path=None):
        with common.mobile_db() as db:
            return common.management_row(db, self.profile, str(path or self.cwd)) if db else None

    def cli(self, *choices, command=("manage",)):
        self.output.seek(0)
        self.output.truncate()
        with (
            patch.object(sys, "argv", ["manage.py", "mobile", *command]),
            patch("builtins.input", side_effect=choices),
            patch("os.umask"),
        ):
            manage.main()
        text = self.output.getvalue()
        self.assertNotIn(self.cfg[1], text)
        return text

    def test_runtime_status_checks_only_saved_permissions(self):
        old = manage.preset_values(1, manage.permission_settings(None))
        self.assertEqual(manage.local_bridge_status(), "未运行")
        self.assertEqual(manage.local_hook_status(old), "未注册")
        manage.HOOKS.parent.mkdir(exist_ok=True, parents=True)
        entries = {"Stop": [manage.group("Stop")]}
        manage.HOOKS.write_bytes(manage.encode({"hooks": entries}))
        self.assertEqual(manage.local_hook_status(old), "缺配置")
        entries.update({e: [manage.group(e)] for e in manage.PROMPT_EVENTS})
        manage.HOOKS.write_bytes(manage.encode({"hooks": entries}))
        self.assertEqual(manage.local_hook_status(old), "已注册")
        with patch.object(
            manage, "api", return_value=(200, {"version": manage.CLIENT_VERSION})
        ) as api:
            self.assertEqual(manage.service_status(self.cfg[0]), "可访问")
            api.assert_called_once_with(self.cfg[0], "/api/version")
            api.side_effect = TimeoutError()
            self.assertEqual(manage.service_status(self.cfg[0]), "未连接")
        with patch.object(manage, "daemon", side_effect=manage.DaemonOffline("offline")):
            self.assertEqual(manage.local_codex_status(), "未运行")

    def test_status_bar_width_and_warnings(self):
        old = manage.permission_settings(None)
        status = ("运行中", "已连接", "缺配置", "未连接")
        frame = manage.grouped_frame(
            self.cfg, "test", "/demo", old, old, "preset", "", 68, False, False, status
        )
        self.assertEqual(len(frame), 22)
        self.assertIn("按 U 复查", frame[-4])
        self.assertIn("! Hook 缺配置", frame[2])
        self.assertIn("× 服务器 未连接", frame[2])
        self.assertLess(sum(1 if c.isascii() else 2 for c in frame[2]), 68)
        self.assertIn("\033[31m", manage.status_line(status, 76, True))

    def test_grouped_draft_and_presets(self):
        old = manage.permission_settings(None)
        old.update(sync=True, media=True)
        for i in range(3):
            draft = manage.preset_values(i, old)
            self.assertEqual(manage.matched_preset(draft), i)
            self.assertEqual(draft["media"], i == 0)
            self.assertEqual(draft["files"], [None, "readonly", "upload"][i])
            self.assertEqual(draft["desktop_steer"], i == 2)
            self.assertFalse(draft["prefix"])
            self.assertEqual(draft["interrupt"], i == 2)
            self.assertEqual(draft["create"], [None, "readonly", "workspace"][i])
        self.assertFalse(old["reply"])
        manage.toggle_menu_item("0", old, draft)
        self.assertIsNone(manage.matched_preset(draft))
        self.assertEqual(manage.home_values(draft, False)[3], "自定义")
        before = draft.copy()
        self.assertTrue(manage.cycle_home("sessions", old, draft))
        self.assertEqual(before, draft)
        self.assertEqual(draft["create"], "workspace")
        self.assertIsNone(draft["resume"])
        self.assertTrue(manage.rotates_binding(old, draft))

    def test_keyboard_navigation_and_color(self):
        old = manage.permission_settings(None)
        old.update(sync=True, reply=True)
        new = old.copy()
        with (
            patch.object(os, "isatty", return_value=True),
            patch.object(sys, "stdout", encoding="utf-8"),
            patch.object(sys.stdin, "fileno", return_value=0),
            patch.object(
                manage.shutil, "get_terminal_size", return_value=os.terminal_size((80, 24))
            ),
            patch.object(manage.termios, "tcgetattr", return_value=[]),
            patch.object(manage.termios, "tcsetattr") as restore,
            patch.object(manage.tty, "setcbreak"),
            patch.object(manage, "menu_key", side_effect=["right", "down", " ", "left", "q"]),
            patch.dict(os.environ, TERM="xterm-256color"),
        ):
            action, focus = manage.menu_action(self.cfg, "test", str(self.cwd), old, new, "1")
        self.assertEqual((action, focus), ("q", "1"))
        self.assertTrue(new["steer"])
        self.assertFalse(old["steer"])
        restore.assert_called_once()
        for color in (True, False):
            text = "\n".join(
                manage.menu_frame(self.cfg, "test", "/demo", old, new, "5", "", 80, color)
            )
            self.assertIn("❯ [5]", text)
            self.assertIn("1 项未保存", text)
            self.assertEqual("\033[32m" in text, color)
            self.assertEqual("\033[33m" in text, color)

    def test_menu_and_separate_node_consent(self):
        path = manage.quota_file(self.cfg)
        self.assertFalse(path.exists())
        text = self.cli("1", "?", "v", "", "q")
        self.assertIn("1 项未保存", text)
        self.assertIn("权限与审批", text)
        self.assertFalse(path.exists())
        self.cli("v", "y", "q")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with patch.object(manage, "node_label", return_value="b" * 12):
            self.assertFalse(manage.quota_file(self.cfg).exists())
        self.cli("v", "y", "q")
        self.assertFalse(path.exists())
        self.cli("14", "s", "SAVE", "q")
        with patch.object(manage, "file_command") as command:
            self.cli("g", "", "q")
            command.assert_called_once()
        self.assertIsNone(self.row()["access"])

    def test_quota_whitelist_and_compatibility(self):
        from unittest.mock import Mock

        agent = Mock()
        account = dict(type="chatgpt", email="alice@example.org", planType="pro", token="secret")
        limits = dict(
            primary=dict(usedPercent=100, windowDurationMins=300, resetsAt=123),
            secondary=dict(usedPercent=-1),
            credits=dict(balance="100"),
        )
        agent.call.side_effect = [
            dict(account=account),
            dict(rateLimitsByLimitId={"codex": limits}),
        ]
        result = manage.codex_quota(agent)
        self.assertEqual(
            result,
            dict(
                kind="chatgpt",
                initial="a",
                plan="pro",
                primary=dict(remaining=0, minutes=300, reset=123),
            ),
        )
        agent.call.side_effect = [
            dict(account=None),
            dict(account=dict(type="apiKey")),
            dict(account=account),
            OSError(),
        ]
        self.assertEqual(manage.codex_quota(agent), {"kind": "signedOut"})
        self.assertEqual(manage.codex_quota(agent), {"kind": "apiKey"})
        self.assertNotIn("primary", manage.codex_quota(agent))
        worker = manage.BridgeWorkers(self.cfg, advertise=True)
        info = dict(bridge_presence=True)
        with (
            patch.object(manage, "api", return_value=(200, info)),
            patch.object(manage, "bridge_presence", side_effect=lambda *_: dict(daemon=True)),
            patch.object(manage, "QuotaReader") as reader,
        ):
            self.assertNotIn("quota", worker.presence(1, True))
            self.cli("v", "y", "q")
            self.assertNotIn("quota", worker.presence(20, True))
            reader.assert_not_called()
            info["supports_quota"] = True
            reader.return_value.poll.return_value = result
            self.assertEqual(worker.presence(350, {})["quota"], result)
            self.cli("v", "y", "q")
            self.assertNotIn("quota", worker.presence(370, True))

    def test_tty_cancel_reset_and_dependency_guards(self):
        with patch.object(sys.stdout, "isatty", return_value=False):
            with self.assertRaisesRegex(common.AgentNoteError, "交互终端"):
                self.cli("1", "s", "SAVE", "q")
        self.cli("1234567899", "q")
        self.cli("1", "s", "no", "q")
        self.cli("146", "r", "s", "q")
        self.assertIsNone(self.row())
        self.policy.assert_not_called()
        text = self.cli("9", "1 5 6 9", "s", "SAVE", "q")
        self.assertIn("请先用 1", text)
        self.assertIn("请先用 4", text)
        self.assertFalse(self.row()["reply"])
        self.assertIsNone(self.row()["access"])
        with self.assertRaisesRegex(common.AgentNoteError, "追问"):
            self.cli("SAVE", command=("create", "readonly"))

    def test_explicit_grants_retain_unrelated_data_and_key(self):
        self.cli("1245678", "s", "INHERIT", "q")
        before = self.row()
        self.assertIsNone(before["access"])
        key = before["project_key"]
        self.assertNotIn(key, self.output.getvalue())
        common.remember_turn(before, str(uuid4()), str(uuid4()), str(uuid4()), replyable=True)
        bound = common.bindings(self.cfg)
        self.assertEqual(len(bound), 1)
        text = self.cli("3，9", "s", "SAVE", "d", "k", "no", "q")
        self.assertNotIn(key, text)
        self.assertIn("桥接未运行", text)
        self.assertIn("hooks install", text)
        self.assertEqual(self.cli("k", "SHOW", "q").count(key), 1)
        row = self.row()
        self.assertEqual(row["access"], "readonly")
        self.assertRegex(row["create_epoch"], "^[0-9a-f]{32}$")
        self.assertEqual(common.bindings(self.cfg), bound)
        for field in ("scope", "project_key", "epoch", "history_epoch", "media_epoch"):
            self.assertEqual(row[field], before[field])
        self.cli("9", "s", "SAVE", "q")
        self.assertEqual(self.row(), row)
        self.cli("9", "s", "WRITE", "q")
        self.assertEqual(self.row()["access"], "workspace")
        self.assertNotEqual(self.row()["create_epoch"], row["create_epoch"])
        self.assertEqual(self.row()["project_key"], key)
        self.assertNotIn(key, self.cli(command=("list",)))
        self.policy.assert_called_once()
        self.stop_media.assert_not_called()
        self.stop_progress.assert_not_called()

    def test_old_schema_migration_and_grant_rotation(self):
        with common.mobile_db(create=True) as db:
            db.execute("DROP TABLE create_grants")
            db.execute("DROP TABLE create_advertised")
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,1,0)",
                (uuid4().hex, self.profile, str(self.cwd), "Demo"),
            )
        before = self.row()
        self.assertIsNone(before["create_epoch"])
        self.assertEqual(before, self.row())
        with self.assertRaisesRegex(common.AgentNoteError, "继承"):
            self.cli("WRITE", command=("create", "workspace"))
        self.cli("9", "s", "SAVE", "q")
        first = self.row()
        self.assertEqual(first["access"], "readonly")
        with patch.object(sys.stdin, "isatty", return_value=False):
            self.cli(command=("create", "off"))
        self.assertIsNone(self.row()["create_epoch"])
        self.cli("SAVE", command=("create", "readonly"))
        self.assertNotEqual(self.row()["create_epoch"], first["create_epoch"])
        self.assertEqual(before["scope"], self.row()["scope"])
        self.cli(command=("disable",))
        with common.mobile_db() as db:
            self.assertIsNone(db.execute("SELECT * FROM create_grants").fetchone())
            self.assertIsNotNone(
                db.execute(
                    "SELECT * FROM create_advertised WHERE profile=?", (self.profile,)
                ).fetchone()
            )

    def test_revoking_parent_permissions_invalidates_dependent_grants_and_bindings(self):
        self.cli("1234567899", "s", "WRITE", "q")
        before = self.row()
        self.assertEqual(before["access"], "workspace")
        common.remember_turn(before, str(uuid4()), str(uuid4()), str(uuid4()), replyable=True)
        self.cli("6", "s", "SAVE", "q")
        after = self.row()
        self.assertNotEqual(after["scope"], before["scope"])
        self.assertTrue(after["reply"] and after["steer"])
        self.assertIsNone(after["project_key"])
        self.assertIsNone(after["access"])
        self.assertFalse(common.bindings(self.cfg))
        self.cli("9", "s", "SAVE", "4", "s", "SAVE", "q")
        after = self.row()
        self.assertFalse(after["reply"] or after["steer"] or after["access"])
        self.assertTrue(
            all(after[key] for key in ("epoch", "history_epoch", "progress", "media_epoch"))
        )
        self.stop_media.reset_mock()
        self.stop_progress.reset_mock()
        self.cli("1", "s", "SAVE", "q")
        self.assertIsNone(self.row())
        self.stop_media.assert_called_once()
        self.stop_progress.assert_called_once()

    def test_resume_permission_is_explicit_node_scoped_and_cascades(self):
        self.cli("0", "146", "s", "INHERIT", "q")
        before = self.row()
        self.assertIsNone(before["resume_access"])
        common.remember_turn(before, str(uuid4()), str(uuid4()), str(uuid4()), replyable=True)
        text = self.cli("0", "s", "SAVE", "q")
        first = self.row()
        self.assertIn("恢复原会话", text)
        self.assertEqual(first["resume_access"], "readonly")
        self.assertIsNone(first["access"])
        self.assertEqual(first["resume_node"], manage.node_label())
        self.assertEqual(first["project_key"], before["project_key"])
        self.assertEqual(first["scope"], before["scope"])
        self.cli("0", "s", "SAVE", "q")
        self.assertEqual(first, self.row())
        self.cli("0", "s", "WRITE", "q")
        second = self.row()
        self.assertEqual(second["resume_access"], "workspace")
        self.assertNotEqual(first["resume_epoch"], second["resume_epoch"])
        self.assertEqual(len(common.bindings(self.cfg)), 1)
        self.cli("0", "s", "SAVE", "q")
        self.assertIsNone(self.row()["resume_epoch"])
        self.assertEqual(len(common.bindings(self.cfg)), 1)
        self.cli("0", "s", "SAVE", "6", "s", "SAVE", "q")
        self.assertIsNone(self.row()["resume_epoch"])
        self.assertFalse(common.bindings(self.cfg))
        self.cli("00", "s", "SAVE", "q")
        self.assertIsNone(self.row()["resume_access"])
        self.cli("0", "s", "SAVE", "4", "s", "SAVE", "q")
        self.assertIsNone(self.row()["resume_access"])
        self.assertFalse(self.row()["reply"])

    def test_approval_requires_explicit_extra_consent_and_never_changes_other_grants(self):
        with common.mobile_db(create=True) as db:
            db.execute("DROP TABLE approval_grants")
        self.cli("1", "A", "4", "a", "s", "SAVE", "q")
        self.assertIsNone(self.row()["approval_epoch"])
        before = self.row()
        text = self.cli("6", "A", "S", "INHERIT", "no", "q")
        self.assertIn("沙箱外", text)
        self.assertIn("补丁原文", text)
        self.assertEqual(self.row(), before)
        self.cli("6", "S", "INHERIT", "q")
        before = self.row()
        self.assertIsNone(before["approval_epoch"])
        text = self.cli("A", "s", "SAVE", "APPROVE", "q")
        self.assertIn("hooks approvals", text)
        first = self.row()
        self.assertRegex(first["approval_epoch"], "^[0-9a-f]{32}$")
        self.assertEqual(before["project_key"], first["project_key"])
        self.assertEqual(before["scope"], first["scope"])
        self.assertIn("手机审批已授权", self.cli(command=("list",)))
        self.cli("8", "s", "SAVE", "q")
        self.assertEqual(self.row()["approval_epoch"], first["approval_epoch"])
        self.cli("A", "s", "SAVE", "q")
        self.assertIsNone(self.row()["approval_epoch"])
        self.cli("A", "s", "SAVE", "APPROVE", "q")
        self.assertNotEqual(self.row()["approval_epoch"], first["approval_epoch"])
        self.cli("6", "s", "SAVE", "q")
        self.assertIsNone(self.row()["approval_epoch"])
        self.cli("6", "a", "s", "INHERIT", "APPROVE", "q")
        self.assertTrue(self.row()["approval_epoch"])
        self.cli("4", "s", "SAVE", "q")
        self.assertIsNone(self.row()["approval_epoch"])
        self.cli("46", "a", "s", "INHERIT", "APPROVE", "q")
        self.cli("p", "2", "g", "4", "s", "SAVE", "q")
        self.assertIsNone(self.row()["approval_epoch"])

    def test_permanent_prefix_needs_saved_approval_and_separate_confirmation(self):
        text = self.cli("146", "A", "F", "s", "INHERIT", "APPROVE", "q")
        self.assertIn("请先开启并保存 A", text)
        with common.mobile_db() as db:
            db.execute("DROP TABLE prefix_grants")  # Upgrade a single-use grant.
        before = self.row()
        self.assertTrue(before["approval_epoch"])
        self.assertIsNone(before["prefix_epoch"])
        text = self.cli("8", "f", "s", "SAVE", "APPROVE", "q")
        self.assertIn("可能影响其他项目", text)
        self.assertIn("不会删除 Codex 已保存的用户级规则", text)
        self.assertEqual(before, self.row())
        self.cli("F", "s", "SAVE", "PREFIX", "q")
        first = self.row()
        self.assertRegex(first["prefix_epoch"], "^[0-9a-f]{32}$")
        self.assertIn("手机可批准永久命令前缀", self.cli(command=("list",)))
        self.cli("8", "s", "SAVE", "q")
        self.assertEqual(first["prefix_epoch"], self.row()["prefix_epoch"])
        text = self.cli("f", "s", "SAVE", "q")
        self.assertIn("不会删除 Codex 已保存的用户级规则", text)
        self.assertIsNone(self.row()["prefix_epoch"])
        self.cli("f", "s", "SAVE", "PREFIX", "q")
        self.assertNotEqual(first["prefix_epoch"], self.row()["prefix_epoch"])
        self.assertEqual(before["approval_epoch"], self.row()["approval_epoch"])
        self.assertEqual(before["scope"], self.row()["scope"])
        self.assertEqual(before["project_key"], self.row()["project_key"])

    def test_permanent_prefix_bound_to_live_approval_generation(self):
        self.cli("146", "A", "s", "INHERIT", "APPROVE", "F", "s", "SAVE", "PREFIX", "q")
        first = self.row()
        with common.mobile_db() as db:
            db.execute("UPDATE approval_grants SET approval_epoch=?", (uuid4().hex,))
        self.assertIsNone(self.row()["prefix_epoch"])
        self.cli("F", "s", "SAVE", "PREFIX", "q")
        self.assertNotEqual(self.row()["prefix_epoch"], first["prefix_epoch"])
        self.cli("A", "s", "SAVE", "q")
        self.assertIsNone(self.row()["prefix_epoch"])
        with common.mobile_db() as db:
            self.assertIsNone(db.execute("SELECT * FROM prefix_grants").fetchone())
        self.cli("A", "s", "SAVE", "APPROVE", "q")
        self.assertIsNone(self.row()["prefix_epoch"])
        self.cli("F", "s", "SAVE", "PREFIX", "6", "s", "SAVE", "q")
        self.assertIsNone(self.row()["prefix_epoch"])
        self.cli("6", "A", "s", "INHERIT", "APPROVE", "F", "s", "SAVE", "PREFIX", "q")
        self.cli("4", "s", "SAVE", "q")
        self.assertIsNone(self.row()["prefix_epoch"])

    def test_project_picker_presets_and_account_isolation(self):
        with common.mobile_db(create=True) as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,1,0)",
                (uuid4().hex, "other", str(self.cwd), "Foreign"),
            )
        other = self.home / "Demo"
        other.mkdir()
        with contextlib.chdir(other):
            self.cli("p", "2", "g", "4", "9", "s", "SAVE", "q")
        text = self.cli("p", "2", "g", "4", "9", "t", "s", "SAVE", "t", "2", "9", "s", "SAVE", "q")
        self.assertIn("请先保存", text)
        self.assertNotIn("Foreign", text)
        self.assertIsNone(self.row()["access"])
        self.assertTrue(self.row()["epoch"] and self.row()["progress"])
        self.assertEqual(self.row(other)["access"], "readonly")
        self.assertEqual(Path.cwd(), self.cwd)
        other.rename(self.home / "gone")
        other.symlink_to(self.cwd)
        with self.assertRaisesRegex(common.AgentNoteError, "目录"):
            self.cli("t", "2", "8", "s", "SAVE", "q")
        self.cli("t", "2", "1", "s", "SAVE", "q")
        self.assertIsNone(self.row(other))

    def test_stale_menu_cannot_overwrite_a_new_grant_or_display_a_revoked_key(self):
        self.cli("1469", "s", "INHERIT", "q")
        before = self.row()
        with common.mobile_db() as db:
            db.execute("UPDATE create_grants SET create_epoch=?", (uuid4().hex,))
        with self.assertRaisesRegex(common.AgentNoteError, "已更改"):
            with patch("builtins.input", return_value="SAVE"):
                manage.save_permissions(
                    self.cfg,
                    str(self.cwd),
                    self.cwd.name,
                    before,
                    dict(manage.permission_settings(before), media=True),
                )
        self.assertIsNone(self.row()["media_epoch"])

        def revoke(prompt):
            if "SHOW" not in prompt:
                return "k"
            with common.mobile_db() as db:
                db.execute("DELETE FROM projects")
            return "SHOW"

        with (
            patch("builtins.input", side_effect=revoke),
            self.assertRaisesRegex(common.AgentNoteError, "变化"),
        ):
            manage.manage_permissions()
        self.assertNotIn(before["project_key"], self.output.getvalue())

    def test_device_limit_and_atomic_rollback(self):
        with common.mobile_db(create=True) as db:
            for i in range(50):
                scope = uuid4().hex
                db.execute(
                    "INSERT INTO projects VALUES(?,?,?,?,1,0)",
                    (scope, self.profile, str(self.home / str(i)), str(i)),
                )
                manage.add_create_grant(db, self.profile, scope, "readonly")
        with self.assertRaisesRegex(common.AgentNoteError, "50"):
            self.cli("1234789", "s", "SAVE", "q")
        self.assertIsNone(self.row())
        with common.mobile_db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM create_grants").fetchone()[0], 50)
            self.assertIsNone(db.execute("SELECT * FROM history_grants").fetchone())
            self.assertIsNone(db.execute("SELECT * FROM prompt_grants").fetchone())

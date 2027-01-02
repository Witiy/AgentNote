"""Exercise the interactive preset editor using isolated project and terminal state."""

import io
import os
import re
import sys
import termios
import unicodedata
import unittest
from unittest.mock import patch

import test_mobile_manage as menus

manage = menus.manage
ANSI = re.compile(r"\033\[[0-9;]*m")


class Display(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return True


class PresetTerminal(unittest.TestCase):
    def setUp(self):
        self.fx = menus.ManageTests("test_runtime_status_checks_only_saved_permissions")
        self.addCleanup(self.fx.doCleanups)
        self.fx.setUp()
        codex = self.fx.home / ".codex"
        self.enterContext(patch.dict(os.environ, TERM="xterm-256color", CODEX_HOME=str(codex)))
        os.environ.pop("NO_COLOR", None)
        self.enterContext(patch.object(manage, "CODEX", codex))

    def test_preset_keys_and_independent_overrides_before_saving(self):
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        terminal = self.enterContext(os.fdopen(slave, "r", encoding="utf-8"))
        original = termios.tcgetattr(slave)
        display = Display()
        snapshots = []
        read_key = manage.menu_key
        keys = iter(
            [
                "P",
                "2",
                "\033[B",
                *"\rS",  # down to full
                *"HLS H",  # toggle L off and back on
                *"GSGS",  # choose read-only, then disable files
                *"RS",  # reset both kinds of permission
                "P",
                "3",
                "\033[A",
                *"\rSQ",  # up to daily
            ]
        )

        def key(fd):
            # Exercise real cbreak decoding without a terminal emulator or timing sleeps.
            self.assertEqual(fd, slave)
            self.assertFalse(termios.tcgetattr(fd)[3] & termios.ICANON)
            os.write(master, next(keys).encode())
            return read_key(fd)

        def review(cfg, cwd, name, row, draft):
            self.assertIsNone(row)
            snapshots.append(draft.copy())
            return False

        with (
            patch.object(sys, "stdin", terminal),
            patch.object(sys, "stdout", display),
            patch.object(os, "isatty", return_value=True),
            patch.object(
                manage.shutil, "get_terminal_size", return_value=os.terminal_size((68, 23))
            ),
            patch.object(manage, "MenuStatus") as monitor,
            patch.object(manage, "menu_key", side_effect=key),
            patch.object(manage, "save_permissions", side_effect=review),
            patch("builtins.input", side_effect=["1", "4"]),
        ):
            monitor.return_value.refresh.return_value = ("运行中", "已连接", "已注册", "可访问")
            manage.manage_permissions()

        self.assertEqual(termios.tcgetattr(slave), original)
        self.assertIsNone(next(keys, None))
        self.assertIsNone(self.fx.row())
        full, without_steer, readonly, disabled, reset, daily = snapshots
        self.assertTrue(full["desktop_steer"])
        self.assertEqual(full["files"], "upload")
        self.assertEqual(without_steer, dict(full, desktop_steer=False))
        self.assertEqual(readonly, dict(full, files="readonly"))
        self.assertEqual(disabled, dict(full, files=None))
        self.assertEqual(reset, manage.permission_settings(None))
        self.assertFalse(daily["desktop_steer"])
        self.assertEqual(daily["files"], "readonly")
        output = display.getvalue()
        self.assertIn("\033[1;36m", output)
        # Even a first-time setup with many changes must preview both scopes.
        preview = ANSI.sub("", output).split("应用预览")
        self.assertTrue(
            any(
                "电脑回合追加 → 开启" in block and "加密文件 → 只读与上传" in block
                for block in preview
            )
        )
        self.assertIn("自定义", output)
        self.assertNotIn(self.fx.cfg[1], output)
        self.assertNotIn("anf_", output)

    def test_narrow_terminal_does_not_wrap_preset_or_advanced_rows(self):
        width = 68
        base = manage.permission_settings(None)
        full = manage.preset_values(2, base)
        for old, draft in ((base, base), (base, full), (full, manage.preset_values(0, full))):
            for focus in ("preset", "files", 0, 1, 2, "l"):
                with self.subTest(focus=focus, files=draft["files"]):
                    args = (
                        self.fx.cfg,
                        "项目" * 30,
                        str(self.fx.cwd),
                        old,
                        draft,
                        focus,
                        "",
                        width,
                        True,
                    )
                    if focus == "l":
                        lines = manage.menu_frame(*args)
                    else:
                        lines = manage.grouped_frame(*args, False)
                    self.assertLessEqual(len(lines), 22)
                    for line in lines:
                        plain = ANSI.sub("", line)
                        cells = sum(
                            2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in plain
                        )
                        self.assertLess(cells, width, plain)

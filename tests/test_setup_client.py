"""Only a temporary private checkout and fake Codex registration, never a real account."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import setup_client as wizard  # noqa: E402


class FirstInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="AgentNote installation ")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / "private copy"
        self.env = self.root / ".venv"
        self.config = self.home / ".config/agentnote/client.json"
        self.enterContext(
            patch.dict(os.environ, HOME=tmp.name, PATH=tmp.name + os.pathsep + os.environ["PATH"])
        )
        for name in wizard.release.PAYLOAD:
            file = self.root / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, file)
        meta = wizard.release.describe(self.root)
        (self.root / wizard.release.MANIFEST).write_text(json.dumps(meta))
        self.codex = self.home / "codex"
        self.codex.write_text("#!/bin/sh\nprintf '[]\\n'\n")
        self.codex.chmod(0o700)
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))

    def test_readonly_check_abort_and_no_ownership_takeover(self):
        self.assertEqual(wizard.check(self.root), self.config)
        with patch("builtins.input", return_value=""), self.assertRaisesRegex(RuntimeError, "取消"):
            wizard.install(self.root, self.config)
        self.assertFalse(self.env.exists() or self.config.exists())
        self.env.mkdir(mode=0o700)
        with self.assertRaisesRegex(RuntimeError, "已有其他"):
            wizard.check(self.root)
        self.env.rmdir()
        self.env.symlink_to(self.home)
        with self.assertRaisesRegex(RuntimeError, "权限"):
            wizard.check(self.root)

    def test_preflight_blocks_conflict_untrusted_files_and_missing_codex(self):
        self.codex.write_text('#!/bin/sh\nprintf \'[{"name":"agentnote"}]\\n\'\n')
        with self.assertRaisesRegex(RuntimeError, "其他 agentnote"):
            wizard.check(self.root)
        (self.root / "client/manage.py").write_text("# local edits")
        with self.assertRaisesRegex(ValueError, "清单"):
            wizard.check(self.root)
        with (
            patch.object(shutil, "which", return_value=None),
            self.assertRaisesRegex(RuntimeError, "codex"),
        ):
            wizard.check(self.root)
        self.assertFalse(self.env.exists())

    def test_resume_after_register_failure_reuses_config_and_never_installs_hooks(self):
        config = wizard.check(self.root)
        with (
            patch("builtins.input", return_value="1"),
            patch.object(
                subprocess,
                "run",
                side_effect=[None, None, None, subprocess.CalledProcessError(1, "register")],
            ) as run,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            wizard.install(self.root, config)
        self.assertEqual(run.call_args_list[2].args[0][-1], "pair")
        self.assertEqual(run.call_args_list[3].args[0][-1], "register")
        config.parent.mkdir(mode=0o700, parents=True)
        config.write_text("broken")
        config.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "client.json"):
            wizard.check(self.root)
        token = "an_agent_" + "x" * 43
        saved = json.dumps(dict(source="Lab", url="https://example.org", token=token))
        config.write_text(saved)
        self.assertEqual(wizard.check(self.root), config)
        with (
            patch("builtins.input", return_value="INSTALL"),
            patch.object(subprocess, "run") as run,
        ):
            wizard.install(self.root, config)
        commands = [c.args[0] for c in run.call_args_list]
        self.assertEqual(len(commands), 4)
        self.assertEqual(commands[-2][-1], "register")
        self.assertEqual(commands[-1][-2:], ["client", "init"])
        self.assertEqual(commands[-1][0], self.env / "bin/python")
        self.assertNotIn(token, str(commands) + self.out.getvalue())
        self.assertEqual(config.read_text(), saved)
        self.assertFalse((self.env / wizard.MARKER).exists())

    def test_configure_route_and_existing_manager_guard(self):
        config = wizard.check(self.root)
        with patch("builtins.input", return_value="2"), patch.object(subprocess, "run") as run:
            wizard.install(self.root, config)
        self.assertEqual(run.call_args_list[2].args[0][-1], "configure")
        manager = wizard.manager.Manager("client")
        manager.root.mkdir(mode=0o700, parents=True)
        manager.state.write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "已有安装记录"):
            wizard.check(self.root)

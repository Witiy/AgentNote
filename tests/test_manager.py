"""Test the public update channel and transaction journal without GitHub or a live system."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))

import manager  # noqa: E402
import release  # noqa: E402
import ship  # noqa: E402


class Releases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.src = self.temp / "repo"
        for name in (release.MANIFEST, *release.PAYLOAD):
            file = self.src / name
            file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, file)
        self.meta = release.verify(self.src)
        self.sha = "c" * 40

    def test_private_files_never_shipped(self):
        for name in ("client.json", "config.toml", "server/settings.json", "web/unsafe.txt"):
            (self.src / name).write_text("private")
        number, data = ship.package(self.src)
        self.assertEqual(number, self.meta["version"])
        with tarfile.open(fileobj=io.BytesIO(data)) as package:
            self.assertEqual(set(package.getnames()), {release.MANIFEST, *release.PAYLOAD})
            self.assertTrue(all(m.isfile() and m.mode == 0o600 for m in package))
        for role in ("client", "server"):
            cmd = ship.remote(role, False)
            self.assertIn("--dry-run", cmd)
            subprocess.run(["sh", "-n", "-c", cmd], check=True)

    def test_local_edits_and_symlinks_are_rejected(self):
        entry = self.src / "web/app.js"
        entry.write_text("edited")
        with self.assertRaisesRegex(ValueError, "清单"):
            ship.package(self.src)
        entry.unlink()
        entry.symlink_to(ROOT / "web/app.js")
        with self.assertRaisesRegex(ValueError, "文件"):
            release.verify(self.src)

    def archive(self, corrupt):
        buff = io.BytesIO()
        with zipfile.ZipFile(buff, "w") as package:
            prefix = f"AgentNote-{self.sha}/"
            for name in (release.MANIFEST, *release.PAYLOAD):
                data = (self.src / name).read_bytes()
                package.writestr(prefix + name, data + b"!" if corrupt == name else data)
            package.writestr(prefix + "../../outside", "unused")
        return buff.getvalue()

    def test_pinned_download(self):
        ref = json.dumps({"object": {"sha": self.sha, "type": "commit"}}).encode()
        target = self.temp / "clean"
        target.mkdir()
        with patch.object(
            release, "request", side_effect=[ref, json.dumps(self.meta), self.archive(None)]
        ) as get:
            sha, expected = release.latest()
            release.download(target, sha, expected)
        self.assertEqual(release.verify(target), self.meta)
        for call in get.call_args_list[1:]:
            self.assertIn(self.sha, call.args[1])
        self.assertFalse((self.temp / "outside").exists())

    def test_remote_mismatch_and_format(self):
        with patch.object(release, "request", return_value=self.archive("web/app.js")):
            with self.assertRaisesRegex(ValueError, "清单"):
                release.download(self.temp, self.sha, self.meta)
        for item in ["0.3", "0.3.0-dev", "0.3.04", "1.2.3/../dir"]:
            with self.assertRaises(ValueError):
                release.version(item)
        self.assertGreater(release.version("0.10.0"), release.version("0.9.1"))
        with self.assertRaises(ValueError):
            release.validate(json.dumps({**self.meta, "format": 2}))


class Transactions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="installation with spaces ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.m = manager.Manager("server")
        self.m.command = root / "bin/agentnote"
        self.m.root = root / "private"
        self.m.module = Mock(APP=ROOT)
        self.m.module.apply.side_effect = lambda source, backup: (backup / "ready").touch()
        output = contextlib.redirect_stdout(io.StringIO())
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def test_dry_run_then_migration_and_rollback(self):
        self.m.change(ROOT, "migrate", dry_run=True)
        self.assertFalse(self.m.root.exists())
        self.m.module.apply.assert_not_called()
        self.m.change(ROOT, "migrate", yes=True)
        self.assertEqual(self.m.root.stat().st_mode & 0o777, 0o700)
        self.assertTrue(os.access(self.m.command, os.X_OK))
        subprocess.run([self.m.command, "--help"], capture_output=True, check=True)
        state = self.m.current()
        self.assertFalse(self.m.pending.exists())
        self.m.change(ROOT, "migrate", yes=True)
        self.m.module.apply.assert_called_once()
        self.m.rollback(yes=True)
        self.m.module.rollback.assert_called_once_with(self.m.root / "backups" / state["backup"])
        self.assertEqual(self.m.current(), {})
        with self.assertRaisesRegex(RuntimeError, "没有可用"):
            self.m.rollback(yes=True)

    def test_recovery_after_interruption(self):
        def broken(source, backup):
            (backup / "ready").touch()
            (backup / "failed-restore").touch()
            raise RuntimeError("recovery failed")

        self.m.module.apply.side_effect = broken
        with self.assertRaisesRegex(RuntimeError, "recovery failed"):
            self.m.change(ROOT, "migrate", yes=True)
        with self.assertRaisesRegex(RuntimeError, "中断"):
            self.m.change(ROOT, "migrate", yes=True)
        self.m.rollback(yes=True)
        self.assertFalse(self.m.pending.exists())
        self.m.module.rollback.assert_called_once()

    def test_no_rollback_on_failed_backup(self):
        self.m.module.apply.side_effect = RuntimeError("backup failed")
        with self.assertRaisesRegex(RuntimeError, "backup failed"):
            self.m.change(ROOT, "migrate", yes=True)
        self.assertFalse(self.m.pending.exists())
        self.assertFalse(self.m.state.exists())

    def test_fresh_init_and_no_op_online(self):
        self.m.change(ROOT, "init")
        self.m.module.apply.assert_not_called()
        with (
            patch.object(release, "latest", return_value=("a" * 40, release.verify(ROOT))),
            patch.object(release, "download") as get,
        ):
            self.m.online(False, False)
            get.assert_not_called()
        self.assertNotIn("backup", self.m.current())

    def test_concurrency_and_existing_executable(self):
        with manager.lock(self.m.root):
            with self.assertRaisesRegex(RuntimeError, "已有维护"):
                self.m.change(ROOT, "migrate", yes=True)
        self.m.command.parent.mkdir(mode=0o700)
        self.m.command.write_text("different program")
        with self.assertRaisesRegex(RuntimeError, "命令路径"):
            self.m.change(ROOT, "migrate", yes=True)
        self.m.module.apply.assert_not_called()
        self.assertEqual(self.m.command.read_text(), "different program")

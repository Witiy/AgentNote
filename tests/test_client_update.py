"""Migrate temporary client installations. No real Codex config, credentials or network."""

import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import client_update as updater
import manager

SOURCE = Path(__file__).resolve().parents[1]
discover = updater.installation


class ClientUpdateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="agentnote client ")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=temp.name))
        self.backup = self.home / "backup"
        self.backup.mkdir(mode=0o700)
        self.root = self.home / ".local/share/agentnote-school"
        self.root.mkdir(parents=True, mode=0o700)
        self.python = self.root / "venv/bin/python"
        # Keep the test runner's installed MCP dependencies for the subprocess.
        (self.root / "venv").symlink_to(Path(sys.executable).parents[1])
        self.old = {}
        for key in updater.SCHOOL:
            content = ("# synthetic " + key).encode()
            (self.root / key).write_bytes(content)
            (self.root / key).chmod(0o600)
            self.old[key] = updater.digest(content)
        self.enterContext(patch.object(updater, "SCHOOL", self.old))
        self.profile = self.home / ".config/agentnote-school/client.json"
        self.profile.parent.mkdir(parents=True, mode=0o700)
        self.token = "an_agent_" + secrets.token_urlsafe(32)
        self.profile.write_text(
            json.dumps(dict(url="https://example.org", token=self.token, source="Demo"))
        )
        self.profile.chmod(0o600)
        self.codex = self.home / ".codex"
        self.codex.mkdir(mode=0o700)
        entries = {}
        for event in ("Stop", "PermissionRequest"):
            cmd = shlex.join(
                [str(self.python), "-I", "-S", "-B", str(self.root / "agentnote_hook.py"), event]
            )
            entries[event] = [
                {"hooks": [{"type": "command", "command": v}]} for v in ("ntfyx", cmd)
            ]
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": entries}))
        (self.codex / "config.toml").write_text("[hooks.state]\n")
        self.configs = {p: p.read_bytes() for p in [self.profile, *self.codex.iterdir()]}
        self.target = updater.Installation(self.root, self.python, True)
        self.get_installation = self.enterContext(
            patch.object(updater, "installation", return_value=self.target)
        )

    def unchanged(self):
        for path, before in self.configs.items():
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)

    def restored(self):
        self.unchanged()
        for name in (*updater.FILES, updater.MARK):
            self.assertEqual(updater.digest(updater.read(self.root / name)[0]), self.old.get(name))

    def test_school_migration_real_mcp_and_rollback(self):
        updater.apply(SOURCE, self.backup)
        self.unchanged()
        self.assertTrue((self.backup / "ready").exists())
        self.assertNotIn(self.token, (self.backup / updater.STATE).read_text())
        for name in updater.FILES:
            self.assertEqual(
                (self.root / name).read_bytes(), (SOURCE / "client" / name).read_bytes()
            )
        hook = subprocess.run(
            [self.python, "-I", "-S", "-B", self.root / "agentnote_hook.py", "Stop"],
            input=b'{"hook_event_name":"Stop","stop_hook_active":true}',
            capture_output=True,
            timeout=8,
        )
        self.assertEqual((hook.returncode, hook.stdout, hook.stderr), (0, b"{}\n", b""))
        updater.rollback(self.backup)
        self.restored()

    def test_first_start_after_old_updater_installed_new_tools(self):
        # 0.7.1 only replaces the maintenance command and files during update.
        mgr = manager.Manager("client")
        meta = manager.release.describe(SOURCE)
        with patch.object(updater, "probe"):
            updater.apply(SOURCE, self.backup)
        with manager.lock(mgr.root):
            mgr.launcher(SOURCE, meta)
            manager.store(mgr.state, {**meta, "role": "client"})
        shortcut = mgr.command.with_name("anc")
        self.assertFalse(shortcut.exists())
        with (
            patch.dict(os.environ, PATH=str(mgr.command.parent)),
            patch.object(os, "execv") as launch,
        ):
            mgr.client_entry("start")
            prefix = [self.python, "-IB", self.root / "manage.py"]
            launch.assert_called_once_with(self.python, [*prefix, "start"])
            self.assertEqual(shortcut.stat().st_mode & 0o777, 0o700)
            self.assertNotIn(self.token, shortcut.read_text())
            result = subprocess.run([shortcut, "--help"], capture_output=True, check=True)
            self.assertIn(b" start ", result.stdout)
            mgr.client_entry("bridge", stop=True)
            launch.assert_called_with(self.python, [*prefix, "bridge", "--stop"])
            for feature in ("progress", "media"):
                mgr.client_entry("mobile", mobile=(feature, "on"))
                launch.assert_called_with(self.python, [*prefix, "mobile", feature, "on"])
            mgr.client_entry("mobile", mobile=("manage",))
            launch.assert_called_with(self.python, [*prefix, "mobile", "manage"])
            mgr.client_entry("mobile", mobile=("create", "readonly"))
            launch.assert_called_with(self.python, [*prefix, "mobile", "create", "readonly"])
            for operation in ("approvals", "approvals-rollback"):
                mgr.client_entry("hooks", hook=operation)
                launch.assert_called_with(self.python, [*prefix, "hooks", operation])
            for option in ("--start", "--check", "--install-service", "--remove-service"):
                mgr.client_entry("bridge", bridge=option)
                launch.assert_called_with(self.python, [*prefix, "bridge", option])
            manager.store(mgr.state, {**meta, "role": "client", "version": "0.9.0"})
            with self.assertRaisesRegex(RuntimeError, "升级"):
                mgr.client_entry("hooks", hook="approvals")
            with self.assertRaisesRegex(RuntimeError, "升级"):
                mgr.client_entry("bridge", bridge="--start")
            manager.store(mgr.state, {**meta, "role": "client", "version": "0.8.2"})
            with self.assertRaisesRegex(RuntimeError, "升级"):
                mgr.client_entry("mobile", mobile=("manage",))
            manager.store(mgr.state, {**meta, "role": "client"})
            mgr.pending.touch()
            with self.assertRaisesRegex(RuntimeError, "中断"):
                mgr.client_entry("start")
            mgr.pending.unlink()
            (self.root / "manage.py").write_text("modified")
            with self.assertRaisesRegex(RuntimeError, "不一致"):
                mgr.client_entry("start")
            manager.store(mgr.state, {**meta, "role": "client", "version": "0.7.1"})
            with self.assertRaisesRegex(RuntimeError, "升级"):
                mgr.client_entry("start")
            self.assertEqual(launch.call_count, 12)
        self.unchanged()

    def test_quick_upgrade_and_restart_or_restore(self):
        updater.apply(SOURCE, self.backup)
        mgr = manager.Manager("client")
        mgr.change(SOURCE, "init")
        current = mgr.current()
        source = self.home / "new"
        for name in manager.release.PAYLOAD:
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(SOURCE / name, source / name)
        (source / "VERSION").write_text("1.1.0")
        (source / "client/manage.py").write_text(
            (source / "client/manage.py").read_text() + "\n# revision\n"
        )
        (source / manager.release.MANIFEST).write_text(json.dumps(manager.release.describe(source)))
        real_run = subprocess.run
        calls = []

        def run(args, **kw):
            if "bridge" in args:
                calls.append(args[-1])
                return subprocess.CompletedProcess(args, 0, stdout="AGENTNOTE_BRIDGE=restart\n")
            return real_run(args, **kw)

        with patch.object(subprocess, "run", side_effect=run):
            mgr.change(source, "update", quick=True, dry_run=True)
            self.assertFalse(calls)
            with patch.object(updater, "apply", side_effect=RuntimeError("demo failure")):
                with self.assertRaisesRegex(RuntimeError, "demo failure"):
                    mgr.change(source, "update", quick=True, yes=True)
            self.assertEqual(calls, ["--maintenance-stop", "--start"])
            self.assertEqual(mgr.current(), current)
            mgr.change(source, "update", quick=True, yes=True)
            mgr.change(source, "update", quick=True, yes=True)
            self.assertEqual(calls, ["--maintenance-stop", "--start"] * 2)
            self.assertEqual(mgr.current()["version"], "1.1.0")
            mgr.rollback(yes=True)
            self.assertEqual(mgr.current(), current)
        self.unchanged()

    def test_anc_update_only_uses_confirmed_online_path(self):
        for args in ([], ["--dry-run"]):
            with (
                patch.object(os, "getuid", return_value=1000),
                patch.object(sys, "argv", ["manager.py", "client", "start", "update", *args]),
                patch.object(manager.Manager, "online") as online,
            ):
                old = os.umask(0o077)
                try:
                    manager.main()
                finally:
                    os.umask(old)
                online.assert_called_once_with(False, bool(args), quick=True)

    def test_background_commands_use_the_installed_client(self):
        for flag in ("--start", "--check", "--install-service", "--remove-service"):
            with (
                patch.object(os, "getuid", return_value=1000),
                patch.object(sys, "argv", ["manager.py", "client", "bridge", flag]),
                patch.object(manager.Manager, "client_entry") as entry,
            ):
                manager.main()
                entry.assert_called_once_with("bridge", bridge=flag)

    def test_approval_hooks_cli_reaches_installed_client(self):
        for operation in ("approvals", "approvals-rollback"):
            with (
                patch.object(os, "getuid", return_value=1000),
                patch.object(sys, "argv", ["manager.py", "client", "hooks", operation]),
                patch.object(manager.Manager, "client_entry") as entry,
            ):
                manager.main()
                entry.assert_called_once_with("hooks", hook=operation)

    def test_existing_anc_and_mobile_reach_the_same_menu(self):
        for argv in (["start", "manage"], ["mobile", "manage"], ["mobile", "create", "off"]):
            with (
                patch.object(os, "getuid", return_value=1000),
                patch.object(sys, "argv", ["manager.py", "client", *argv]),
                patch.object(manager.Manager, "client_entry") as entry,
            ):
                manager.main()
                entry.assert_called_once_with("mobile", mobile=argv[1:])

    def test_shortcut_never_replaces_or_shadows_an_existing_command(self):
        mgr = manager.Manager("client")
        mgr.command.parent.mkdir(mode=0o700)
        shortcut = mgr.command.with_name("anc")
        shortcut.write_bytes(b"unrelated")
        mgr.shortcut()
        self.assertEqual(shortcut.read_bytes(), b"unrelated")
        shortcut.unlink()
        shortcut.symlink_to(self.home / "missing")
        mgr.shortcut()
        self.assertTrue(shortcut.is_symlink())
        other = self.home / "anc"
        other.write_bytes(b"unrelated")
        other.chmod(0o700)
        shortcut.unlink()
        with patch.dict(os.environ, PATH=str(self.home)):
            mgr.shortcut()
        self.assertFalse(shortcut.exists())
        self.assertEqual(other.read_bytes(), b"unrelated")

    def test_school_configure_rotation_and_version_gate(self):
        with patch.object(updater, "probe"):
            updater.apply(SOURCE, self.backup)
        # Run the installed modules in a fresh interpreter, including the -S hook environment.
        code = """
import secrets, sys
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import manage, agentnote_hook
valid = ("0.2", "0.3.0", "0.3.42", "0.4.0", "0.4.17", "0.5.0", "0.5.1", "0.6.0", "0.6.1",
         "0.7.0", "0.7.1", "0.7.2", "0.7.3", "0.8.0", "0.8.42", "0.9.0", "0.9.42", "0.10.0", "0.10.13", "0.11.0", "0.11.1", "0.12.0", "0.13.0", "0.13.5", "0.14.0", "0.14.5", "0.15.0", "0.15.5")
invalid = ("0.3", "0.3.01", "0.3.1a", "0.3.2-dev", "0.16.0", "0.010.1", "0.10.01", "0.9.01", "0.9.0-rc", "0.8.01",
           "0.8.0-rc", "0.8.", "0.7.01", "0.6.01", "0.5.01", "0.4.01", 3, None)
for version in invalid + valid:
    previous = manage.configuration()
    token = "an_agent_" + secrets.token_urlsafe(32)
    responses = [(200, {"version": version}), (404, {})]
    with (patch("builtins.input", side_effect=["YES", "https://example.org", "Rotated"]),
          patch.object(manage.getpass, "getpass", return_value=token),
          patch.object(manage, "api", side_effect=responses)):
        try:
            manage.configure()
        except manage.AgentNoteError:
            assert version not in valid
            assert manage.configuration() == previous
        else:
            assert version in valid
            assert agentnote_hook.configuration()[1] == token
"""
        subprocess.run(
            [self.python, "-ISB", "-c", code, self.root],
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertFalse((self.home / ".config/agentnote/client.json").exists())
        self.assertNotIn(self.token, self.profile.read_text())
        self.assertEqual(self.profile.stat().st_mode & 0o777, 0o600)
        rotated = self.profile.read_bytes()
        updater.rollback(self.backup)
        self.assertEqual(self.profile.read_bytes(), rotated)

    def test_restore_after_interruption(self):
        with patch.object(updater, "probe", side_effect=[None, KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                updater.apply(SOURCE, self.backup)
        self.restored()
        self.assertFalse((self.backup / "failed-restore").exists())

    def test_unknown_registration_is_never_replaced(self):
        args = ["-I", str(self.root / "agentnote_mcp.py")]
        transport = {"command": str(self.python), "args": args}
        listing = [{"name": "ntfyx"}, {"name": "agentnote", "transport": transport}]
        with (
            patch.object(updater.subprocess, "run") as run,
            patch.object(updater.os, "getuid", return_value=1000),
            patch.object(updater.Installation, "validate"),
        ):
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps(listing)
            self.assertEqual(discover(), self.target)
            args.append("extra")
            run.return_value.stdout = json.dumps(listing)
            with self.assertRaises(RuntimeError):
                discover()
        self.restored()

    def test_failed_restore_leaves_recovery_marker(self):
        with (
            patch.object(updater, "probe", side_effect=[None, RuntimeError()]),
            patch.object(updater, "restore", side_effect=OSError()),
            self.assertRaises(OSError),
        ):
            updater.apply(SOURCE, self.backup)
        self.assertTrue((self.backup / "failed-restore").is_file())
        updater.rollback(self.backup)
        self.restored()

    def test_manual_edits_block_overwrite_and_restore(self):
        with patch.object(updater, "probe"):
            updater.apply(SOURCE, self.backup)
            file = self.root / "manage.py"
            file.write_text("# local edit")
            with self.assertRaises(RuntimeError):
                updater.check(SOURCE)
            with self.assertRaises(RuntimeError):
                updater.rollback(self.backup)
            self.assertEqual(file.read_text(), "# local edit")
            self.unchanged()

    def test_public_bootstrap_and_known_install(self):
        root = self.home / "AgentNote/client"
        root.mkdir(parents=True, mode=0o700)
        for name in updater.FILES:
            shutil.copyfile(SOURCE / "client" / name, root / name)
        self.get_installation.return_value = updater.Installation(root, self.python, False)
        with patch.object(updater, "probe"):
            updater.check(root.parent)
            self.assertFalse((root / updater.MARK).exists())
            updater.adopt(root.parent)
            hashes = json.loads((root / updater.MARK).read_bytes())
            self.assertEqual(set(hashes), set(updater.FILES))
            updater.check(SOURCE)
            self.unchanged()

    def test_dry_run_refuses_custom_files(self):
        path = self.root / "agentnote_mcp.py"
        path.write_text("# modified")
        with self.assertRaises(RuntimeError):
            updater.check(SOURCE)
        path.unlink()
        path.symlink_to(self.profile)
        with self.assertRaises(OSError):
            updater.check(SOURCE)
        self.unchanged()

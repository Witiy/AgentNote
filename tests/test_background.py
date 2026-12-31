"""Exercise unattended Bridge launch without using a real account or systemd manager."""

import contextlib
import io
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "client"))
import manage  # noqa: E402


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bridge user ")))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), XDG_CONFIG_HOME=""))
        self.enterContext(patch.object(manage, "CODEX", self.home / ".codex"))
        self.enterContext(patch.object(manage, "_wake_after", 0))
        self.out = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        path = manage.config_file()
        path.parent.mkdir(mode=0o700, parents=True)
        self.token = "an_agent_" + secrets.token_urlsafe(32)
        manage.atomic(
            path,
            manage.encode(dict(url="http://127.0.0.1:1", token=self.token, source="Demo")),
        )

    def command(self, option):
        with patch.object(sys, "argv", ["manage.py", "bridge", option]):
            old = os.umask(0o077)
            try:
                manage.main()
            finally:
                os.umask(old)

    def test_maintenance_leaves_stopped_foreground_and_active_bridges_alone(self):
        with patch.object(manage, "user_systemctl") as service:
            self.command("--maintenance-stop")
            self.assertIn("AGENTNOTE_BRIDGE=idle", self.out.getvalue())
            with patch.object(manage, "bridge_state", return_value={}):
                with self.assertRaisesRegex(manage.AgentNoteError, "前台"):
                    self.command("--maintenance-stop")
            ticket = "b" * 32
            state = {"ticket": ticket}
            with (
                patch.object(manage, "bridge_state", return_value=state),
                patch.object(manage, "pending_tasks", return_value=[{}]),
            ):
                with self.assertRaisesRegex(manage.AgentNoteError, "手机任务"):
                    self.command("--maintenance-stop")
            marker = manage.config_file().with_name("bridge.stop")
            self.assertFalse(marker.exists())
            with patch.object(
                manage, "bridge_state", side_effect=lambda: None if marker.exists() else state
            ):
                self.command("--maintenance-stop")
            self.assertEqual(marker.read_text(), ticket)
            self.assertIn("AGENTNOTE_BRIDGE=restart", self.out.getvalue())
            service.assert_not_called()

    def test_no_interactive_process_or_project_grants(self):
        label = manage.node_label()
        self.assertRegex(label, "^[0-9a-f]{12}$")
        with (
            patch.object(manage, "check_start") as check,
            patch.object(manage, "ensure_bridge") as start,
            patch.object(os, "execvp") as codex,
            patch.object(manage, "user_systemctl") as systemctl,
        ):
            self.command("--start")
            self.command("--status")
            check.assert_called_once()
            start.assert_called_once()
            codex.assert_not_called()
            systemctl.assert_not_called()
        self.assertIn(label, self.out.getvalue())
        self.assertNotIn(self.token, self.out.getvalue())
        self.assertFalse(manage.config_file().with_name("mobile.sqlite3").exists())
        self.assertFalse(manage.service_path().exists())
        with patch.object(manage, "CODEX", self.home / ".another"):
            self.assertNotEqual(label, manage.node_label())

    def test_shared_home_lock_failure_precedes_daemon_start(self):
        with (
            patch.object(manage, "check_start") as check,
            patch.object(manage, "ensure_bridge") as start,
            patch.object(manage, "bridge_state", side_effect=manage.AgentNoteError("其他节点")),
        ):
            with self.assertRaisesRegex(manage.AgentNoteError, "其他节点"):
                self.command("--start")
            check.assert_not_called()
            start.assert_not_called()
        with (
            patch.object(manage, "check_start", side_effect=manage.AgentNoteError("未连接")),
            patch.object(manage, "ensure_bridge") as start,
        ):
            with self.assertRaisesRegex(manage.AgentNoteError, "未连接"):
                self.command("--start")
            start.assert_not_called()

    def test_concurrent_workers_start_one_daemon_and_verify_socket(self):
        ready = threading.Event()

        def probe():
            if not ready.is_set():
                raise manage.DaemonOffline()

        with (
            patch.object(manage, "probe_daemon", side_effect=probe) as handshake,
            patch.object(subprocess, "run", side_effect=lambda *a, **kw: ready.set()) as run,
            ThreadPoolExecutor(max_workers=6) as workers,
        ):
            list(workers.map(lambda _: manage.wake_daemon(), range(6)))
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["codex", "app-server", "daemon", "start"])
            self.assertEqual(run.call_args.kwargs["cwd"], self.home)
            self.assertEqual(run.call_args.kwargs["env"]["CODEX_HOME"], str(manage.CODEX))
            self.assertGreaterEqual(handshake.call_count, 7)

    def test_no_launch_for_unsafe_socket_and_retry_backoff(self):
        with (
            patch.object(manage, "probe_daemon") as probe,
            patch.object(subprocess, "run") as run,
            patch.object(manage.time, "monotonic", return_value=100) as clock,
            patch.object(manage.time, "sleep"),
        ):
            probe.side_effect = manage.AgentNoteError("权限错误")
            with self.assertRaisesRegex(manage.AgentNoteError, "权限错误"):
                manage.wake_daemon()
            run.assert_not_called()
            probe.side_effect = manage.DaemonOffline()
            with self.assertRaisesRegex(manage.AgentNoteError, "未能启动"):
                manage.wake_daemon()
            with self.assertRaisesRegex(manage.AgentNoteError, "稍后重试"):
                manage.wake_daemon()
            run.assert_called_once()
            clock.return_value = 131
            run.side_effect = subprocess.TimeoutExpired("codex", 30)
            with self.assertRaisesRegex(manage.AgentNoteError, "启动 Codex"):
                manage.wake_daemon()
            self.assertEqual(run.call_count, 2)
            probe.side_effect = None
            manage.wake_daemon()  # A live daemon is usable even during backoff.
            self.assertEqual(run.call_count, 2)

    def service_setup(self):
        def systemctl(*args):
            return b"DropInPaths=\nFragmentPath=" + os.fsencode(manage.service_path()) + b"\n"

        self.enterContext(patch("shutil.which", return_value="/opt/codex/bin/codex"))
        self.enterContext(patch.object(manage, "check_start"))
        self.enterContext(patch.object(manage, "wait_bridge"))
        return self.enterContext(patch.object(manage, "user_systemctl", side_effect=systemctl))

    def test_user_service_roundtrip_and_foreign_node_noop(self):
        ctl = self.service_setup()
        self.command("--install-service")
        path = manage.service_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text()
        self.assertIn("Restart=on-failure", text)
        self.assertIn("bridge --service-node " + manage.node_label(), text)
        self.assertIn(f'Environment="CODEX_HOME={manage.CODEX}"', text)
        self.assertNotIn(self.token, text)
        self.assertNotIn("sudo", text)
        ctl.assert_any_call("enable", "--now", manage.SERVICE)
        with (
            patch.object(manage, "check_start") as check,
            patch.object(manage, "bridge") as run,
        ):
            manage.run_service("other")
            check.assert_not_called()
            run.assert_not_called()
            manage.run_service(manage.node_label())
            run.assert_called_once_with(background=True)
        self.command("--stop")
        ctl.assert_any_call("stop", manage.SERVICE)
        with patch.object(subprocess, "Popen") as standalone:
            self.command("--start")
            standalone.assert_not_called()
        ctl.assert_any_call("start", manage.SERVICE)
        with patch.object(manage, "bridge_host", return_value="b" * 64):
            with self.assertRaisesRegex(manage.AgentNoteError, "其他节点"):
                self.command("--remove-service")
            self.assertTrue(path.exists())
        self.command("--remove-service")
        ctl.assert_any_call("disable", "--now", manage.SERVICE)
        self.assertFalse(path.exists())
        self.assertEqual(manage.configuration()[1], self.token)

    def test_failed_install_cleanup_and_refuse_modified_service(self):
        ctl = self.service_setup()
        with (
            patch.object(manage, "wait_bridge", side_effect=manage.AgentNoteError("超时")),
            self.assertRaisesRegex(manage.AgentNoteError, "超时"),
        ):
            self.command("--install-service")
        self.assertFalse(manage.service_path().exists())
        ctl.assert_any_call("disable", "--now", manage.SERVICE)
        self.command("--install-service")
        path = manage.service_path()
        path.write_bytes(path.read_bytes() + b"# modified\n")
        ctl.reset_mock()
        for arg in ("--install-service", "--remove-service"):
            with self.assertRaisesRegex(manage.AgentNoteError, "修改"):
                self.command(arg)
        ctl.assert_not_called()
        self.assertTrue(path.exists())

    def test_custom_unit_drop_ins_and_unsafe_paths_rejected(self):
        ctl = self.service_setup()
        ctl.side_effect = None
        ctl.return_value = b"FragmentPath=/other.service\nDropInPaths=/other.conf\n"
        with self.assertRaisesRegex(manage.AgentNoteError, "用户服务路径"):
            self.command("--install-service")
        self.assertFalse(manage.service_path().exists())
        with patch.object(manage, "CODEX", self.home / "bad\nExecStart=bad"):
            with self.assertRaisesRegex(manage.AgentNoteError, "特殊字符"):
                manage.service_unit()

    def test_no_systemd_no_implicit_enable(self):
        with (
            patch.object(manage, "check_start") as check,
            patch.object(subprocess, "run", side_effect=FileNotFoundError),
            self.assertRaisesRegex(manage.AgentNoteError, "bridge --start"),
        ):
            self.command("--install-service")
        check.assert_not_called()
        self.assertFalse(manage.service_path().exists())

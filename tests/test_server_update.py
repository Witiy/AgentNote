"""Exercise live WAL snapshots and application switching entirely in a temp tree."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "deploy"))
import render  # noqa: E402
import server_update as server  # noqa: E402

VERSION = (ROOT / "VERSION").read_text().strip()


class ServerUpdates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.backup = root / "backup"
        self.backup.mkdir(mode=0o700)
        patch = mock.patch.multiple(
            server,
            APP=root / "app",
            DATA=root / "data",
            ETC=root / "etc",
            HISTORY=root / "restore.json",
            OWNER=os.geteuid(),
            _run=self.run_command,
            _get=self.request,
        )
        patch.start()
        self.addCleanup(patch.stop)
        self.commands = []
        self.active = True
        self.expected = 403
        self.bad = set()
        self.legacy()
        server.DATA.mkdir(mode=0o700)
        self.db = sqlite3.connect(server.DATA / "messages.sqlite3")
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA journal_mode=WAL")
        for table in ("messages", "subs", "an_preferences", "an_delivery"):
            self.db.execute(f"CREATE TABLE {table}(body TEXT)")
            self.db.execute(f"INSERT INTO {table} VALUES ('unchanged')")
        self.db.commit()
        for key in ("settings.json", "vapid.pem"):
            server._write(server.DATA / key, b"private")

    def legacy(self):
        app = server.APP
        (app / "python/bin").mkdir(parents=True)
        (app / "python/bin/python3").touch()
        (app / "server").mkdir()
        shutil.copytree(ROOT / "web", app / "web")
        for name in ("admin.py", "push.py", "prefs.py", "requirements.txt"):
            shutil.copyfile(ROOT / "server" / name, app / "server" / name)
        (app / "server/app.py").write_text('_an_senders = frozenset(("192.0.2.5", "192.0.2.6"))\n')
        server._unit_dir().mkdir(parents=True)
        service, gateway, caddy, env = server._config()
        service.write_text(
            "ExecStart=/opt/agentnote/python/bin/python3 --host 127.0.0.1 --no-proxy-headers"
        )
        gateway.write_text(
            "ExecStart=/opt/agentnote/caddy run --config /opt/agentnote/Caddyfile.ip"
        )
        caddy.write_text(
            "header_up X-AgentNote-Peer {http.request.remote.host}\n"
            "https://{$AGENTNOTE_IP}:8443 {\n" + "remote_ip 192.0.2.5/32 192.0.2.6/32\n" * 2
        )
        env.write_text("AGENTNOTE_IP=203.0.113.4\n")
        self.record()

    def record(self):
        files = {k: v for k, v in server._current().items() if v and k != "server/requirements.txt"}
        files["Caddyfile.ip"] = (server.APP / "Caddyfile.ip").read_bytes()
        server.HISTORY.write_text(json.dumps({"phase": "ready", "after": server._hashes(files)}))

    def run_command(self, command, output=subprocess.DEVNULL):
        if command[0] == "systemctl":
            self.assertEqual(
                set(command[2:]), set(server.UNITS) if command[1] != "daemon-reload" else set()
            )
            self.commands.append(command[1])
            if command[1] in ("start", "stop"):
                self.active = command[1] == "start"
            return
        self.assertEqual(command[:4], ["runuser", "-u", "agentnote", "--"])
        result = subprocess.run(
            [sys.executable, *command[5:]], stdout=output, stderr=subprocess.PIPE
        )
        if result.returncode:
            raise RuntimeError("helper failed")

    def request(self, host, port, path):
        self.assertTrue(self.active)
        version = server.installed_version()
        if path == "/healthz":
            return 200, b'{"ok":true}'
        if path == "/api/version":
            return 200, json.dumps({"version": version}).encode()
        if path in ("/api/inbox", "/api/preferences"):
            return (200 if version in self.bad else 401), b""
        if path.startswith("/api/questions/"):
            return self.expected, b""
        return 200, (server.APP / "web" / (path[1:] or "index.html")).read_bytes()

    def test_upgrade_snapshot_and_recover(self):
        old = server._current()
        original = {p: p.read_bytes() for p in server._config()}
        self.assertIn("0.2", server.status())
        server.check(ROOT)
        self.assertEqual(old, server._current())
        self.assertEqual(self.commands, [])
        server.apply(ROOT, self.backup)
        self.assertTrue((self.backup / "ready").exists())
        self.assertIn(VERSION, server.status())
        self.assertEqual(self.commands, ["stop", "daemon-reload", "start"])
        config = server._drop().read_text()
        self.assertIn("AGENTNOTE_PROXY=1", config)
        self.assertIn("AGENTNOTE_SENDERS=192.0.2.5/32,192.0.2.6/32", config)
        self.assertIn("0 个", server.check(ROOT))
        for key in ("settings.json", "vapid.pem", "messages.sqlite3"):
            self.assertEqual((self.backup / key).stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(self.backup / "messages.sqlite3")) as copy:
            self.assertEqual(copy.execute("SELECT * FROM messages").fetchall(), [("unchanged",)])
        self.db.execute("INSERT INTO messages VALUES ('new')")
        self.db.commit()
        server.rollback(self.backup)
        self.assertEqual(server._current(), old)
        self.assertEqual(original, {p: p.read_bytes() for p in server._config()})
        self.assertEqual(
            self.db.execute("SELECT * FROM messages").fetchall(), [("unchanged",), ("new",)]
        )
        for table in ("subs", "an_preferences", "an_delivery"):
            self.assertEqual(self.db.execute(f"SELECT * FROM {table}").fetchall(), [("unchanged",)])
        for key in ("settings.json", "vapid.pem"):
            self.assertEqual((server.DATA / key).read_bytes(), b"private")

    def test_standard_install(self):
        shutil.rmtree(server.APP / "python")
        shutil.copytree(ROOT / "server", server.APP / "server", dirs_exist_ok=True)
        service, gateway, caddy, env = server._config()
        caddy.parent.mkdir()
        for unit in (service, gateway):
            shutil.copyfile(ROOT / "deploy" / unit.name, unit)
        caddy.write_text(render.caddyfile("notes.example.org", 443))
        env.write_text(render.environment("*"))
        self.expected = 401
        old = server._current()
        with self.assertRaisesRegex(RuntimeError, "额外修改"):
            server.check(ROOT)
        with mock.patch.object(server, "STOCK_V02", server._stock_digest(old)):
            server.apply(ROOT, self.backup)
        self.assertIn(VERSION, server.status())
        self.assertFalse(server._drop().exists())
        self.assertEqual(self.commands, ["stop", "start"])
        server.rollback(self.backup)
        self.assertEqual(old, server._current())

    def test_reject_inconsistent_sender_policy_and_drift(self):
        (server.APP / "server/app.py").write_text('_an_senders = frozenset(("192.0.2.22",))\n')
        with self.assertRaisesRegex(RuntimeError, "旧安装记录"):
            server.check(ROOT)
        self.record()
        with self.assertRaisesRegex(RuntimeError, "白名单"):
            server.apply(ROOT, self.backup)
        self.assertEqual(self.commands, [])

    def test_bad_snapshot_does_not_stop(self):
        self.db.execute("DROP TABLE subs")
        self.db.commit()
        with self.assertRaises(RuntimeError):
            server.apply(ROOT, self.backup)
        self.assertEqual(self.commands, [])
        self.assertFalse((self.backup / "ready").exists())

    def test_drift_during_snapshot_keeps_service_running(self):
        with mock.patch.object(
            server,
            "_snapshot",
            side_effect=lambda _: (server.APP / "web/app.js").write_text("edited"),
        ):
            with self.assertRaisesRegex(RuntimeError, "备份期间"):
                server.apply(ROOT, self.backup)
        self.assertEqual(self.commands, [])
        self.assertTrue(self.active)

    def test_bad_unauthorized_probe_rolls_back(self):
        old = server._current()
        self.bad.add(VERSION)
        with self.assertRaisesRegex(RuntimeError, "已恢复"):
            server.apply(ROOT, self.backup)
        self.assertTrue(self.active)
        self.assertEqual(old, server._current())

    def test_rollback_prevents_drift(self):
        server.apply(ROOT, self.backup)
        (server.APP / "web/app.js").write_text("edited")
        with self.assertRaisesRegex(RuntimeError, "额外修改"):
            server.rollback(self.backup)
        self.assertEqual(self.commands.count("stop"), 1)

    def test_health_checks_wait_for_rate_limit(self):
        with (
            mock.patch.object(server, "_get", side_effect=[(429, b""), (401, b"")]),
            mock.patch.object(server.time, "sleep") as wait,
        ):
            self.assertEqual(server._unauthorized("notes.example.org", 443, "/api/inbox"), 401)
            wait.assert_called_once_with(10)

    def test_bad_dependencies_do_not_stop(self):
        with mock.patch.object(server, "_service_python", side_effect=RuntimeError()):
            with self.assertRaisesRegex(RuntimeError, "依赖"):
                server.apply(ROOT, self.backup)
        self.assertEqual(self.commands, [])

    def test_interrupted_switch_can_rollback(self):
        old = server._current()
        server.apply(ROOT, self.backup)
        self.active = False
        (server.APP / "VERSION").unlink()
        server.rollback(self.backup)
        self.assertEqual(server._current(), old)
        self.assertTrue(self.active)

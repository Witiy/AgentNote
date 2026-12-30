"""Verify both Codex socket layouts without touching a running daemon."""

import hashlib
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from websockets.sync.server import unix_serve

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import manage  # noqa: E402

UID = os.getuid()
TMP = Path("/tmp").resolve(strict=True)
RUNTIME = TMP / f"codex-daemon-{UID}"


def node(mode, owner=UID):
    return SimpleNamespace(st_mode=mode, st_uid=owner)


class LinkedDaemonIntegration(unittest.TestCase):
    def test_connect_through_codex_link(self):
        # Keep the entire fixture private, including the simulated system temp root.
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp", prefix="a")))
        self.enterContext(patch.object(manage, "SYSTEM_TMP", tmp))
        self.enterContext(patch.object(manage, "CODEX", tmp / "home"))
        folder = manage.CODEX / "app-server-control"
        folder.mkdir(parents=True, mode=0o700)
        sock = folder / "app-server-control.sock"
        runtime = tmp.resolve() / f"codex-daemon-{UID}"
        runtime.mkdir(mode=0o700)
        name = hashlib.sha256(os.fsencode(sock.resolve())).hexdigest()
        target = runtime / name
        sock.symlink_to(target)
        with self.assertRaises(manage.AgentNoteError):
            manage.daemon_socket()
        try:
            server = unix_serve(lambda conn: conn.send(conn.recv()), path=str(target))
        except PermissionError:
            self.skipTest("AF_UNIX listeners unavailable in this environment")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        target.chmod(0o600)
        with manage.daemon() as conn:
            conn.send("hello")
            self.assertEqual(conn.recv(timeout=5), "hello")
        self.assertTrue(sock.is_symlink())
        target.chmod(0o660)
        with self.assertRaises(manage.AgentNoteError):
            manage.daemon_socket()


class DaemonSocketTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(strict=True)
        self.control = root / "app-server-control"
        self.control.mkdir(mode=0o700)
        self.socket = self.control / "app-server-control.sock"
        self.target = RUNTIME / hashlib.sha256(os.fsencode(self.socket)).hexdigest()
        self.nodes = {
            self.control: node(stat.S_IFDIR | 0o700),
            self.socket: node(stat.S_IFLNK | 0o777),
            TMP: node(stat.S_IFDIR | 0o1777, 0),
            RUNTIME: node(stat.S_IFDIR | 0o700),
            self.target: node(stat.S_IFSOCK | 0o600),
        }
        self.enterContext(patch.object(manage, "CODEX", self.control.parent))
        self.enterContext(patch.object(Path, "lstat", lambda path: self.nodes[path]))
        self.readlink = self.enterContext(
            patch.object(os, "readlink", return_value=str(self.target))
        )

    def test_direct_socket(self):
        self.nodes[self.socket] = node(stat.S_IFSOCK | 0o755)
        self.assertEqual(manage.daemon_socket(), self.socket)
        self.readlink.assert_not_called()

    def test_owned_link_to_private_socket(self):
        self.assertEqual(manage.daemon_socket(), self.target)

    def test_connect_uses_verified_target(self):
        with patch("websockets.sync.client.unix_connect") as dial, manage.daemon():
            dial.assert_called_once()
            self.assertEqual(dial.call_args.kwargs["path"], str(self.target))
            self.assertEqual(dial.call_args.kwargs["max_size"], 8 * 1024 * 1024)
        with patch("websockets.sync.client.unix_connect") as dial, manage.daemon(history=True):
            self.assertEqual(dial.call_args.kwargs["max_size"], 32 * 1024 * 1024)

    def test_broken_link(self):
        def missing_target(path):
            if path == self.target:
                raise FileNotFoundError
            return self.nodes[path]

        with patch.object(Path, "lstat", missing_target), self.assertRaises(manage.AgentNoteError):
            manage.daemon_socket()

    def test_reject_different_effective_user(self):
        with patch.object(os, "geteuid", return_value=UID + 1):
            with self.assertRaises(manage.AgentNoteError):
                manage.daemon_socket()

    def test_reject_unexpected_destinations(self):
        for destination in (
            self.target.relative_to("/"),
            RUNTIME / ".." / RUNTIME.name / self.target.name,
            TMP / f"codex-daemon-{UID + 1}" / self.target.name,
            Path("/other") / self.target.name,
            RUNTIME / ("a" * 64),
            RUNTIME / ("a" * 63),
            RUNTIME / ("A" * 64),
            RUNTIME / ("z" * 64),
        ):
            with self.subTest(destination=destination), self.assertRaises(manage.AgentNoteError):
                self.readlink.return_value = str(destination)
                manage.daemon_socket()

    def test_reject_untrusted_nodes(self):
        for path, info in (
            (self.control, node(stat.S_IFDIR | 0o770)),
            (self.control, node(stat.S_IFLNK | 0o777)),
            (self.control, node(stat.S_IFDIR | 0o700, UID + 1)),
            (self.socket, node(stat.S_IFLNK | 0o777, UID + 1)),
            (self.socket, node(stat.S_IFSOCK | 0o620)),
            (self.socket, node(stat.S_IFREG | 0o600)),
            (RUNTIME, node(stat.S_IFLNK | 0o777)),
            (RUNTIME, node(stat.S_IFDIR | 0o700, UID + 1)),
            (RUNTIME, node(stat.S_IFDIR | 0o770)),
            (RUNTIME, node(stat.S_IFDIR | 0o750)),
            (self.target, node(stat.S_IFLNK | 0o777)),
            (self.target, node(stat.S_IFREG | 0o600)),
            (self.target, node(stat.S_IFSOCK | 0o600, UID + 1)),
            (self.target, node(stat.S_IFSOCK | 0o620)),
            (self.target, node(stat.S_IFSOCK | 0o602)),
            (self.target, node(stat.S_IFSOCK | 0o640)),
        ):
            with self.subTest(path=path, info=info), patch.dict(self.nodes, {path: info}):
                with self.assertRaises(manage.AgentNoteError):
                    manage.daemon_socket()

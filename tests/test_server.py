"""Exercise the API in an isolated, disposable inbox. No external delivery."""

import base64
import importlib
import os
import re
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

SERVER = Path(__file__).resolve().parents[1] / "server"
PREFS = "/api/preferences"
IP = "198.51.100.34"


def subscription():
    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    public = (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    )
    return {
        "endpoint": "https://web.push.apple.com/example",
        "keys": {"auth": b64(os.urandom(16)), "p256dh": b64(public)},
    }


def message(category, **extra):
    return {
        "id": str(uuid4()),
        "kind": "ask" if category == "ask" else "notify",
        "category": category,
        "source": "demo",
        "title": "Report",
        "body": "example",
        **extra,
    }


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        env = patch.dict(
            os.environ,
            AGENTNOTE_HOME=str(Path(temp.name) / "data"),
            AGENTNOTE_SENDERS="198.51.100.0/24",
            AGENTNOTE_PROXY="1",
        )
        env.start()
        cls.addClassCleanup(env.stop)
        out = subprocess.check_output(
            [
                sys.executable,
                "-IB",
                str(SERVER / "admin.py"),
                "init",
                "--email",
                "demo@example.org",
            ],
            text=True,
        )
        tokens = dict(re.findall(r"(agent|phone) = (\S+)", out))
        cls.agent = {"Authorization": "Bearer " + tokens["agent"], "X-AgentNote-Peer": IP}
        cls.phone = {"Authorization": "Bearer " + tokens["phone"], "X-AgentNote-Peer": "192.0.2.8"}
        sys.path.insert(0, str(SERVER))
        cls.addClassCleanup(sys.path.remove, str(SERVER))
        old_mask = os.umask(0o077)
        cls.addClassCleanup(os.umask, old_mask)
        cls.server = importlib.import_module("app")

    def setUp(self):
        app = self.server
        app.access.buckets.clear()
        client = TestClient(app.app, client=("127.0.0.1", 1234))
        self.c = self.enterContext(client)
        with app.connect(True) as db:
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM subs")
            db.execute(
                "UPDATE an_preferences SET value=?", (app.prefs.initial().model_dump_json(),)
            )
        self.transport = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        self.transport.return_value = requests.Response()
        self.transport.return_value.status_code = 201

    def send(self, item):
        r = self.c.post("/api/messages", headers=self.agent, json=item)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def settings(self):
        cfg = self.c.get(PREFS, headers=self.phone).json()
        cfg.pop("server_time")
        return cfg

    def save(self, cfg):
        return self.c.post(PREFS, headers=self.phone, json=cfg)

    def inbox(self):
        return self.c.get("/api/inbox", headers=self.phone).json()["items"]

    def test_roles_and_proxy_boundary(self):
        self.assertEqual(self.c.get("/healthz").json(), {"ok": True})
        version = (SERVER.parent / "VERSION").read_text(encoding="ascii").strip()
        self.assertEqual(self.c.get("/api/version").json(), {"version": version})
        self.assertEqual(self.c.get("/api/inbox", headers=self.phone).json()["version"], version)
        self.assertEqual(self.c.get(PREFS).status_code, 403)
        self.assertEqual(self.c.get(PREFS, headers=self.agent).status_code, 401)
        for headers, status in [
            (self.phone, 403),
            ({**self.phone, "X-AgentNote-Peer": IP}, 401),
            ({**self.agent, "X-AgentNote-Peer": "192.0.2.8", "X-Forwarded-For": IP}, 403),
        ]:
            self.assertEqual(
                self.c.post("/api/messages", headers=headers, json=message("ask")).status_code,
                status,
            )
        with TestClient(self.server.app, client=("192.0.2.1", 1234)) as external:
            self.assertEqual(external.get("/api/inbox", headers=self.phone).status_code, 403)

    def test_limits(self):
        for path, credential, expected in (
            ("/api/messages", self.agent["Authorization"], 422),
            ("/api/messages", "Bearer an_pair_example", 401),
            (PREFS, "Bearer an_invite_example", 401),
        ):
            self.assertEqual(
                self.c.post(
                    path,
                    headers={
                        **self.agent,
                        "Authorization": credential,
                        "Content-Type": "application/json",
                    },
                    content=b"",
                ).status_code,
                expected,
            )
        self.assertEqual(
            self.c.post("/api/messages", headers=self.agent, json={"x": "a" * 32769}).status_code,
            413,
        )
        self.assertEqual(self.c.post(PREFS, headers=self.phone, content=b"hello").status_code, 415)
        codes = [self.c.get(PREFS, headers={"X-AgentNote-Peer": IP}).status_code for _ in range(16)]
        self.assertEqual(codes, [401] * 15 + [429])

    def test_versions_and_validation(self):
        cfg = self.settings()
        for attrs in [
            {"enabled": 1},
            {"levels": {"ask": "push"}},
            {"quiet_end": "25:00"},
            {"quiet_enabled": True, "quiet_start": "08:00"},
            {"snooze_until": self.server.now() + 172900},
        ]:
            self.assertEqual(self.save({**cfg, **attrs}).status_code, 422)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.save, [cfg, cfg]))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])

    def test_push_and_policy(self):
        sub = subscription()
        self.assertEqual(
            self.c.post("/api/subscribe", headers=self.phone, json=sub).status_code, 200
        )
        self.assertEqual(
            self.c.post(
                "/api/subscribe",
                headers=self.phone,
                json={**sub, "endpoint": "https://web.push.apple.com.invalid/demo"},
            ).status_code,
            422,
        )
        for category, expected in self.settings()["levels"].items():
            data = message(category)
            result = self.send(data)
            self.assertEqual(result["delivery"], expected)
            self.assertEqual(self.send(data), result)
        self.assertEqual(self.transport.call_count, 3)
        _, kwargs = self.transport.call_args
        self.assertFalse(kwargs["allow_redirects"])
        self.assertNotIn(b"AgentNote", kwargs["data"])
        self.assertEqual(len(self.inbox()), 5)
        self.assertEqual(self.send(message("permission"))["delivery"], "push")
        self.assertEqual(self.send(message("ask"))["status"], "pending")
        self.assertEqual(self.transport.call_count, 5)
        self.save(dict(self.settings(), enabled=False))
        self.assertEqual(self.send(message("permission"))["delivery"], "silent")
        self.assertEqual(self.send(message("progress"))["delivery"], "off")
        self.assertEqual(self.transport.call_count, 5)

    def test_disabled_question_and_old_reply(self):
        mid = self.send(message("ask"))["id"]
        cfg = self.settings()
        cfg["levels"]["ask"] = "off"
        self.assertEqual(self.save(cfg).status_code, 200)
        self.assertEqual(self.send(message("ask"))["status"], "suppressed")
        self.assertEqual(len(self.inbox()), 1)
        url = "/api/questions/" + mid

        def reply(text):
            return self.c.post(url + "/reply", headers=self.phone, json={"answer": text})

        self.assertEqual(reply("first").status_code, 200)
        self.assertEqual(reply("second").status_code, 409)
        self.assertEqual(self.c.get(url, headers=self.agent).json()["answer"], "first")

    def test_dedup_window_and_retry(self):
        start = self.server.now()
        with patch.object(self.server, "now", return_value=start):
            self.send(message("stop"))
            retry = message("stop")
            for _ in range(2):
                self.assertEqual(self.send(retry)["delivery"], "duplicate")
            self.assertEqual(self.inbox()[0]["count"], 2)
        with patch.object(self.server, "now", return_value=start + 60):
            self.assertEqual(self.send(message("stop"))["delivery"], "silent")
            self.assertEqual(len(self.inbox()), 2)

    def test_quiet_hours_and_pause(self):
        rule = self.server.prefs.initial()
        rule.quiet_enabled = True
        for hour, expected in [
            ("22:59", "push"),
            ("23:00", "silent"),
            ("00:00", "silent"),
            ("07:59", "silent"),
            ("08:00", "push"),
        ]:
            moment = int(datetime.fromisoformat("2026-03-01T" + hour + ":00+08:00").timestamp())
            self.assertEqual(rule.delivery("ask", moment), expected)
        rule.quiet_enabled = False
        rule.snooze_until = 1000
        self.assertEqual(rule.delivery("error", 999), "silent")
        self.assertEqual(rule.delivery("error", 1000), "push")

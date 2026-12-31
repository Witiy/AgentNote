"""Boot the current server on a synthetic v0.2 inbox without running init or contacting Apple."""

import base64
import hashlib
import importlib
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import requests
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
SENDER = "198.51.100.10"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def point(key):
    return encode(
        key.public_key().public_bytes(ser.Encoding.X962, ser.PublicFormat.UncompressedPoint)
    )


def legacy_state(home):
    # Keep these fixtures independent of the current schema, models and init code.
    vapid = ec.generate_private_key(ec.SECP256R1())
    pem = vapid.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
    settings = dict(
        phone=digest("test-phone"),
        agent=digest("test-agent"),
        email="test@example.org",
        vapid_key=point(vapid),
    )
    (home / "vapid.pem").write_bytes(pem)
    (home / "settings.json").write_text(json.dumps(settings))
    sub = dict(
        endpoint="https://web.push.apple.com/fixture",
        keys=dict(
            p256dh=point(ec.generate_private_key(ec.SECP256R1())), auth=encode(os.urandom(16))
        ),
    )
    prefs = dict(
        revision=17,
        enabled=True,
        snooze_until=0,
        dedup=False,
        quiet_enabled=False,
        quiet_start="22:00",
        quiet_end="07:00",
        levels=dict(
            stop="off",
            permission="push",
            ask="silent",
            notify="silent",
            progress="off",
            error="push",
        ),
    )
    now = int(time.time())
    with closing(sqlite3.connect(home / "messages.sqlite3")) as db, db:
        db.executescript("""
            CREATE TABLE messages(id TEXT PRIMARY KEY, source TEXT NOT NULL, kind TEXT NOT NULL,
               title TEXT NOT NULL, body TEXT NOT NULL, options TEXT NOT NULL,
               created_at INTEGER NOT NULL, expires_at INTEGER, answer TEXT, request_hash TEXT NOT NULL);
            CREATE TABLE subs(endpoint TEXT PRIMARY KEY, payload TEXT NOT NULL);
            CREATE TABLE an_preferences(slot INTEGER PRIMARY KEY CHECK (slot=1), value TEXT NOT NULL);
            CREATE TABLE an_delivery(mid TEXT PRIMARY KEY, category TEXT NOT NULL, mode TEXT NOT NULL,
               sig TEXT, first_at INTEGER NOT NULL, times INTEGER NOT NULL DEFAULT 1);
        """)
        db.execute("INSERT INTO subs VALUES(?,?)", (sub["endpoint"], json.dumps(sub)))
        db.execute("INSERT INTO an_preferences VALUES(1,?)", (json.dumps(prefs),))
        for answer in ("PDF", None):
            # v0.2 ask did not send category. Field order matters for retries.
            request = dict(
                id=str(uuid4()),
                kind="ask",
                source="Codex",
                title="报告",
                body="格式？",
                options=["PDF", "CSV"],
                ttl_seconds=3600,
            )
            fingerprint = digest(json.dumps(request, ensure_ascii=False, separators=(",", ":")))
            db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    request["id"],
                    "Codex",
                    "ask",
                    "报告",
                    "格式？",
                    json.dumps(request["options"]),
                    now,
                    now + 3600,
                    answer,
                    fingerprint,
                ),
            )
            db.execute(
                "INSERT INTO an_delivery VALUES(?, 'ask', 'silent', NULL, ?, 1)",
                (request["id"], now),
            )
    return request, settings, sub, prefs


class LegacyApiTest(unittest.TestCase):
    def test_existing_inbox_after_upgrade(self):
        self.addCleanup(os.umask, os.umask(0o077))
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pending, settings, sub, prefs = legacy_state(home)
        secrets = {p: p.read_bytes() for p in (home / "settings.json", home / "vapid.pem")}
        self.enterContext(
            patch.dict(
                os.environ, AGENTNOTE_HOME=str(home), AGENTNOTE_PROXY="1", AGENTNOTE_SENDERS=SENDER
            )
        )
        # Reload only server modules that capture paths and credentials on import.
        self.enterContext(patch.object(sys, "path", [str(ROOT / "server"), *sys.path]))
        for name in ("app", "access", "admin", "database", "models", "prefs", "push"):
            previous = sys.modules.pop(name, None)
            if previous is not None:
                self.addCleanup(sys.modules.__setitem__, name, previous)
            self.addCleanup(sys.modules.pop, name, None)
        app = importlib.import_module("app")
        phone = {"Authorization": "Bearer test-phone", "X-AgentNote-Peer": "192.0.2.7"}
        agent = {"Authorization": "Bearer test-agent", "X-AgentNote-Peer": SENDER}
        transport = self.enterContext(patch.object(requests.Session, "request", autospec=True))
        transport.return_value = requests.Response()
        transport.return_value.status_code = 201
        with TestClient(app.app, client=("127.0.0.1", 1234)) as client:
            inbox = client.get("/api/inbox", headers=phone).json()
            self.assertEqual(inbox["vapid_key"], settings["vapid_key"])
            self.assertEqual([x["answer"] for x in inbox["items"]], [None, "PDF"])
            marked = client.post("/api/preferences", headers=phone, json={"action": "read_all"})
            self.assertEqual(marked.json()["count"], 2)
            self.assertTrue(
                all(i["read"] for i in client.get("/api/inbox", headers=phone).json()["items"])
            )
            saved = client.get("/api/preferences", headers=phone).json()
            saved.pop("server_time")
            self.assertEqual(saved, prefs)
            retry = client.post("/api/messages", headers=agent, json=pending).json()
            self.assertEqual(retry["status"], "pending")
            url = "/api/questions/" + pending["id"]
            reply = client.post(url + "/reply", headers=phone, json={"answer": "CSV"})
            self.assertEqual(reply.status_code, 200)
            self.assertEqual(client.get(url, headers=agent).json()["answer"], "CSV")
            stop = dict(
                id=str(uuid4()),
                kind="notify",
                category="stop",
                source="Codex",
                title="Codex",
                body="Done",
                options=[],
                ttl_seconds=3600,
            )
            self.assertEqual(
                client.post("/api/messages", headers=agent, json=stop).json()["delivery"], "off"
            )
            transport.assert_not_called()
            push = client.post("/api/test-push", headers=phone, json={"endpoint": sub["endpoint"]})
            self.assertEqual(push.status_code, 200)
            transport.assert_called_once()
            self.assertEqual(len(client.get("/api/inbox", headers=phone).json()["items"]), 2)
        self.assertEqual({p: p.read_bytes() for p in secrets}, secrets)

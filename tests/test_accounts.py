"""Check isolation using the actual HTTP dependencies and a private, disposable inbox."""

import importlib
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from test_server import message, subscription

SERVER = Path(__file__).resolve().parents[1] / "server"
ADMIN = SERVER / "admin.py"
PHONE = "/api/preferences"
AGENT = "/api/messages"


def key(token):
    return {"Authorization": "Bearer " + token}


class AccountFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.home = Path(temp.name) / "private"
        cls.enterClassContext(
            patch.dict(
                os.environ,
                AGENTNOTE_HOME=str(cls.home),
                AGENTNOTE_PROXY="0",
                AGENTNOTE_SENDERS="127.0.0.1",
            )
        )
        cls.enterClassContext(patch.object(sys, "path", [str(SERVER), *sys.path]))
        for name in ("app", "access", "admin", "database", "models", "prefs", "push"):
            old = sys.modules.pop(name, None)
            if old is not None:
                cls.addClassCleanup(sys.modules.__setitem__, name, old)
            cls.addClassCleanup(sys.modules.pop, name, None)
        cls.addClassCleanup(os.umask, os.umask(0o077))
        output = subprocess.check_output(
            [sys.executable, "-IB", str(ADMIN), "init", "--email", "test@example.org"], text=True
        )
        tokens = dict(re.findall(r"(agent|phone) = (\S+)", output))
        cls.owner = key(tokens["phone"])
        cls.original = key(tokens["agent"])
        cls.package = importlib.import_module("app")

    def setUp(self):
        self.package.access.buckets.clear()
        self.c = self.enterContext(TestClient(self.package.app, client=("127.0.0.1", 1025)))
        self.push = self.enterContext(patch.object(self.package.push, "deliver", return_value=201))
        with self.package.connect(True) as db:
            db.execute("DELETE FROM messages")
            db.execute("DELETE FROM subs")
            db.execute("DELETE FROM an_codes")

    def post(self, url, headers, data, status=200):
        result = self.c.post(url, headers=headers, json=data)
        self.assertEqual(result.status_code, status)
        return result.json()

    def info(self, headers):
        result = self.c.get(PHONE + "?account=1", headers=headers)
        self.assertEqual(result.status_code, 200)
        return result.json()

    def issue(self, user, **info):
        return self.post(PHONE, user, info)["code"]

    def guest(self, name="Guest"):
        code = self.issue(self.owner, action="invite", name=name)
        return key(self.post(PHONE, key(code), dict(action="exchange"))["token"])

    def pair(self, user, role="agent"):
        code = self.issue(user, action="pair", role=role, name="Lab")
        return key(
            self.post(AGENT if role == "agent" else PHONE, key(code), dict(action="exchange"))[
                "token"
            ]
        )

    def inbox(self, user):
        return self.c.get("/api/inbox", headers=user).json()["items"]


class Accounts(AccountFixture):
    def test_one_time_role_scope_network_and_expiry(self):
        code = self.issue(self.owner, action="invite", name="A")
        self.assertEqual(self.c.get("/api/inbox", headers=key(code)).status_code, 401)
        self.post(PHONE, key(code), dict(action="exchange", extra=True), 401)
        self.post(AGENT, key(code), dict(action="exchange"), 401)
        with ThreadPoolExecutor(2) as pool:
            responses = list(
                pool.map(
                    lambda _: self.c.post(PHONE, headers=key(code), json=dict(action="exchange")),
                    range(2),
                )
            )
        self.assertEqual(sorted(r.status_code for r in responses), [200, 401])
        first = key(next(r.json()["token"] for r in responses if r.status_code == 200))
        code = self.issue(first, action="pair", name="new", role="agent")
        self.post(PHONE, key(code), dict(action="exchange"), 401)
        with TestClient(self.package.app, client=("192.0.2.20", 1025)) as outsider:
            self.assertEqual(
                outsider.post(AGENT, headers=key(code), json=dict(action="exchange")).status_code,
                403,
            )
        with patch("access.now", return_value=self.package.now() + 601):
            self.post(AGENT, key(code), dict(action="exchange"), 401)

    def test_distinct_inbox_delivery_settings_and_retries(self):
        alice = self.guest("Alice")
        bob = self.guest("Bob")
        a, b = self.pair(alice), self.pair(bob)
        cfg = self.c.get(PHONE, headers=alice).json()
        cfg.pop("server_time")
        cfg["levels"]["stop"] = "off"
        self.post(PHONE, alice, cfg)
        msg = message("stop")
        self.assertEqual(self.post(AGENT, a, msg)["delivery"], "off")
        self.assertEqual(self.post(AGENT, b, msg)["delivery"], "silent")
        self.assertEqual(self.post(AGENT, self.original, msg)["delivery"], "silent")
        self.assertEqual(self.inbox(alice), [])
        self.assertEqual(self.post(AGENT, b, message("stop"))["delivery"], "duplicate")
        self.assertEqual(self.inbox(bob)[0]["count"], 2)
        self.assertEqual(self.inbox(self.owner)[0]["count"], 1)
        ask = message("ask", body="only Alice")
        mid = self.post(AGENT, a, ask)["id"]
        url = "/api/questions/" + mid
        self.assertEqual(self.c.get(url, headers=b).status_code, 404)
        self.post(url + "/reply", bob, {"answer": "wrong"}, 404)
        self.post(url + "/reply", alice, {"answer": "mine"})
        self.assertEqual(self.c.get(url, headers=a).json()["answer"], "mine")
        self.post(AGENT, b, {**ask, "body": "only Bob"})
        self.assertEqual(self.inbox(bob)[0]["body"], "only Bob")
        self.assertEqual(self.inbox(alice)[0]["body"], "only Alice")
        with closing(sqlite3.connect(self.home / "messages.sqlite3")) as legacy:
            self.assertEqual(
                legacy.execute("SELECT COUNT(*) FROM messages WHERE id=?", (mid,)).fetchone()[0], 0
            )

    def test_device_and_user_lifecycle(self):
        alice, bob = self.guest("A"), self.guest("B")
        a = self.pair(alice)
        other = self.pair(alice, "phone")
        for forbidden in (alice, other):
            self.post(PHONE, forbidden, dict(action="invite", name="no"), 403)
        self.post(PHONE, other, dict(action="pair", name="x", role="phone"), 403)
        info = self.info(alice)
        self.assertFalse(info["admin"])
        self.assertNotIn("users", info)
        agent = next(d for d in info["devices"] if d["role"] == "agent")["id"]
        self.post(PHONE, bob, dict(action="revoke", id=agent), 404)
        self.post(PHONE, alice, dict(action="rename", id=agent, name="Work"))
        self.assertIn("Work", [r["name"] for r in self.info(alice)["devices"]])
        self.post(PHONE, alice, dict(action="revoke", id=agent))
        self.post(AGENT, a, message("ask"), 401)
        self.post(PHONE, alice, dict(action="revoke", id=info["current_device"]), 409)
        code = self.issue(alice, action="pair", name="Mac", role="agent")
        action = dict(action="user", id=info["uid"], enabled=False)
        self.post(PHONE, bob, action, 403)
        self.post(PHONE, self.owner, action)
        for phone in (alice, other):
            self.assertEqual(self.c.get(PHONE, headers=phone).status_code, 401)
        self.post(PHONE, self.owner, {**action, "enabled": True})
        self.assertEqual(self.info(alice)["uid"], info["uid"])
        self.post(AGENT, key(code), dict(action="exchange"), 401)

    def test_device_focus_only_removes_low_priority_push_for_one_subscription(self):
        phone = self.guest()
        agent = self.pair(phone)
        tablet = self.pair(phone, "phone")
        first, second = subscription(), subscription()
        second["endpoint"] += "/tablet"
        self.post("/api/subscribe", phone, first)
        self.post("/api/subscribe", tablet, second)
        pref = dict(action="device_push", endpoint=second["endpoint"])
        self.post(PHONE, phone, pref, 404)
        self.post(PHONE, self.owner, dict(pref, focus=True), 404)
        self.assertFalse(self.post(PHONE, tablet, pref)["focus"])
        self.assertTrue(self.post(PHONE, tablet, dict(pref, focus=True))["focus"])
        settings = self.c.get(PHONE, headers=phone).json()
        settings.pop("server_time")
        settings["levels"].update(stop="push", permission="off")
        self.post(PHONE, phone, settings)
        self.post(AGENT, agent, message("stop"))
        self.assertEqual(self.push.call_count, 1)
        self.assertIn(first["endpoint"], str(self.push.call_args))
        self.post(AGENT, agent, message("permission"))
        self.assertEqual(self.push.call_count, 1)
        self.post(AGENT, agent, message("ask"))
        self.assertEqual(self.push.call_count, 3)
        self.assertEqual(len(self.inbox(tablet)), 2)
        self.post("/api/unsubscribe", tablet, {"endpoint": second["endpoint"]})
        self.post(PHONE, tablet, pref, 404)
        self.post("/api/subscribe", tablet, second)
        self.assertFalse(self.post(PHONE, tablet, pref)["focus"])

    def test_subscription_ownership_fanout_and_revocation(self):
        alice, bob = self.guest("A"), self.guest("B")
        a, b = self.pair(alice), self.pair(bob)
        second = self.pair(alice, "phone")
        sub = subscription()
        sub["endpoint"] += str(uuid4())
        body = {"endpoint": sub["endpoint"]}
        self.post("/api/subscribe", second, sub)
        self.post("/api/subscribe", second, sub)
        for other in (alice, bob, self.owner):
            self.post("/api/subscribe", other, sub, 404)
            self.post("/api/test-push", other, body, 404)
            self.post("/api/unsubscribe", other, body, 404)
        self.post(AGENT, b, message("ask"))
        self.post(AGENT, self.original, message("ask"))
        self.push.assert_not_called()
        self.post(AGENT, a, message("ask"))
        self.assertEqual(self.push.call_count, 1)
        self.post(PHONE, alice, dict(action="revoke", id=self.info(second)["current_device"]))
        self.post(AGENT, a, message("ask"))
        self.assertEqual(self.push.call_count, 1)
        with self.package.connect() as db:
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM an_endpoints WHERE endpoint=?", (sub["endpoint"],)
                ).fetchone()
            )
            self.assertFalse(
                db.execute(
                    "SELECT 1 FROM guest_subs WHERE endpoint=?", (sub["endpoint"],)
                ).fetchone()
            )

    def test_lost_guest_phone_recovery(self):
        guest = self.guest("Recovery")
        user_id = self.info(guest)["uid"]
        code = self.issue(guest, action="pair", name="Client", role="agent")
        other = self.pair(guest, "phone")
        command = [sys.executable, "-IB", str(ADMIN)]
        self.assertIn(user_id, subprocess.check_output([*command, "users"], text=True))
        result = subprocess.check_output(
            [*command, "rotate-phone", "--user-id", user_id], text=True
        )
        recovered = key(re.search(r"phone = (\S+)", result)[1])
        self.assertEqual(self.info(recovered)["uid"], user_id)
        self.assertEqual(self.info(other)["uid"], user_id)
        self.assertEqual(self.c.get(PHONE, headers=guest).status_code, 401)
        self.post(AGENT, key(code), dict(action="exchange"), 401)

    def test_cleanup_respects_guest_retention(self):
        from database import cleanup

        alice = self.guest("A")
        user_id = self.info(alice)["uid"]
        t = self.package.now() - 2 * 86400
        with self.package.connect(True) as db:
            for table in ("messages", "guest_messages"):
                cols = "uid," if table == "guest_messages" else ""
                args = (user_id,) if cols else ()
                db.execute(
                    f"""INSERT INTO {table}({cols}id,source,kind,title,body,options,
                    created_at,request_hash) VALUES({"?," if cols else ""}?,?,?,?,?,?,?,?)""",
                    (*args, "sample", "Lab", "notify", "report", "body", "[]", t, "sim"),
                )
            db.execute("INSERT OR REPLACE INTO an_mobile VALUES(?,?)", (user_id, '{"retention":1}'))
        cleanup()
        self.assertEqual(self.inbox(alice), [])
        with self.package.connect() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM messages WHERE id='sample'").fetchone()[0], 1
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM guest_messages WHERE uid=?", (user_id,)
                ).fetchone()[0],
                0,
            )

    def test_disable_or_revoke_cancels_queued_replies_only_for_that_identity(self):
        alice = self.guest("A")
        second = self.pair(alice, "phone")
        agent = self.pair(alice)
        uid = self.info(alice)["uid"]
        phone_id = self.info(second)["current_device"]

        def enqueue(phone, session):
            note = message("stop", project="Lab", session=session, full_text="done", can_reply=True)
            mid = self.post(AGENT, agent, note)["id"]
            task = str(uuid4())
            self.post(
                "/api/questions/" + mid + "/reply",
                phone,
                dict(action="continue", id=task, text="follow up"),
            )
            return task

        first = enqueue(second, "session-one-12345678")
        other = enqueue(alice, "session-two-12345678")
        self.post(PHONE, alice, dict(action="revoke", id=phone_id))
        with self.package.connect() as db:
            states = dict(db.execute("SELECT id,status FROM an_jobs WHERE uid=?", (uid,)))
        self.assertEqual(states[first], "failed")
        self.assertEqual(states[other], "queued")
        for enabled in (False, True):
            self.post(PHONE, self.owner, dict(action="user", id=uid, enabled=enabled))
        self.assertIsNone(
            self.post(
                AGENT,
                agent,
                dict(action="claim", sessions=["session-one-12345678", "session-two-12345678"]),
            )["job"]
        )

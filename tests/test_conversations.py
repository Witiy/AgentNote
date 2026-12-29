"""Exercise the mobile workflow including retries, stale clients and untrusted identifiers."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

from test_accounts import AGENT, PHONE, AccountFixture
from test_server import message, subscription

SESSION = "a" * 32
INBOX = "/api/inbox"


def uid():
    return str(uuid4())


def answer(**attrs):
    return message(
        "stop",
        **dict(
            {"project": "Study", "session": SESSION, "full_text": "Long answer", "can_reply": True},
            **attrs,
        ),
    )


def respond(mid):
    return f"/api/questions/{mid}/reply"


class Conversations(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.other = self.pair(self.phone)

    def prefs(self):
        return self.c.get(PHONE + "?mobile=1", headers=self.phone).json()

    def note(self, mid):
        return self.c.get(INBOX + "?id=" + mid, headers=self.phone).json()

    def ask(self, mid, **kw):
        payload = dict(action="continue", id=uid(), text="What about the other group?", **kw)
        self.post(respond(mid), self.phone, payload)
        return payload

    def claim(self, token=None, **kw):
        return self.post(
            AGENT, token or self.agent, dict(action="claim", sessions=[SESSION], **kw)
        )["job"]

    def test_atomic_claim_and_result_scope(self):
        orig = answer()
        mid = self.post(AGENT, self.agent, orig)["id"]
        self.assertNotIn("full_text", self.inbox(self.phone)[0])
        self.assertEqual(self.note(mid)["full_text"], orig["full_text"])
        self.assertEqual(self.c.get(INBOX + "?id=" + mid, headers=self.owner).status_code, 404)
        job = self.ask(mid)
        self.post(respond(mid), self.phone, job)
        self.post(respond(mid), self.phone, dict(job, text="else"), 409)
        self.post(respond(mid), self.phone, dict(job, id=uid()), 409)
        self.assertIsNone(self.claim(self.other))
        self.assertIsNone(self.claim(self.original))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.claim(), range(2)))
        self.assertEqual(results.count(None), 1)
        item = next(r for r in results if r)
        self.assertEqual(item["id"], job["id"])
        self.assertEqual(item["parent_id"], mid)
        receipt = dict(action="receipt", status="running", id=job["id"], steerable=True)
        self.post(AGENT, self.other, receipt, 404)
        self.post(AGENT, self.agent, receipt)
        self.assertTrue(self.note(mid)["followup"]["steerable"])
        steer = dict(action="steer", running_id=job["id"], id=uid(), text="Use a table.")
        self.post(respond(mid), self.phone, dict(steer, running_id=uid()), 409)
        self.post(respond(mid), self.phone, steer)
        self.assertIsNone(self.claim())
        self.assertEqual(self.claim(running_id=job["id"])["mode"], "steer")
        self.post(AGENT, self.agent, dict(action="receipt", id=steer["id"], status="completed"))
        msg = answer(job_id=job["id"], full_text="Next answer")
        self.post(AGENT, self.other, msg, 404)
        self.post(AGENT, self.agent, dict(msg, session="b" * 32), 409)
        self.post(AGENT, self.agent, msg)
        self.post(AGENT, self.agent, msg)
        result = self.note(mid)["followup"]
        self.assertEqual(result["result_id"], msg["id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["steers"][0]["status"], "completed")
        latest = self.note(msg["id"])
        self.assertEqual(latest["parent_id"], mid)
        self.assertTrue(latest["can_reply"])
        self.assertEqual(len(self.inbox(self.phone)), 2)
        self.post(AGENT, self.agent, receipt, 409)
        self.ask(msg["id"])
        self.assertEqual(self.claim()["parent_id"], msg["id"])

    def test_same_name_and_late_notification(self):
        a, b = answer(), answer(session="b" * 32)
        for item in (a, b):
            self.post(AGENT, self.agent, item)
        self.assertEqual(len(self.inbox(self.phone)), 2)
        self.ask(a["id"])
        newest = answer()
        self.post(AGENT, self.agent, newest)
        self.assertIsNone(self.claim())
        self.assertEqual(self.note(a["id"])["followup"]["status"], "failed")
        self.assertTrue(self.note(b["id"])["can_reply"])
        self.assertFalse(self.note(a["id"])["can_reply"])
        self.assertTrue(self.note(newest["id"])["can_reply"])
        self.post(PHONE, self.phone, dict(action="mark", id=newest["id"], archived=True, read=True))
        rows = self.c.get(INBOX + "?archived=1", headers=self.phone).json()["items"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["read"])
        self.assertEqual(len(self.inbox(self.phone)), 2)
        path = INBOX + "?session=" + SESSION + "&device=" + rows[0]["device"]
        self.assertEqual(
            [r["id"] for r in self.c.get(path, headers=self.phone).json()["items"]],
            [newest["id"], a["id"]],
        )

    def test_chunks_are_not_shared_between_agents(self):
        item = answer(chunks=2, full_text=None)
        mid = item["id"]
        part = dict(action="chunk", id=mid, project="Study", index=0, text="中" * 6000)
        self.post(AGENT, self.agent, part)
        self.post(AGENT, self.agent, part)
        self.post(AGENT, self.agent, dict(part, text="bad"), 409)
        self.post(AGENT, self.other, dict(part, index=1))
        self.post(AGENT, self.agent, item, 409)
        self.post(AGENT, self.agent, dict(part, index=1, text="尾" * 6000))
        self.post(AGENT, self.agent, item)
        self.assertEqual(self.note(mid)["full_text"], part["text"] + "尾" * 6000)
        self.post(AGENT, self.agent, item)
        self.post(AGENT, self.other, item, 409)
        self.assertEqual(len(self.inbox(self.phone)), 1)

    def test_mobile_overrides_and_receipts(self):
        self.post("/api/subscribe", self.phone, subscription())
        old = self.prefs()
        rule = dict(project="Study", levels=dict(stop="push"))
        save = dict(old, action="mobile", preview="summary", rules=[rule], retention=30)
        saved = self.post(PHONE, self.phone, save)
        self.post(PHONE, self.phone, save, 409)
        item = answer()
        self.assertEqual(self.post(AGENT, self.agent, item)["delivery"], "push")
        self.assertIn(item["body"], self.push.call_args.args[-1])
        self.assertNotIn(item["full_text"], self.push.call_args.args[-1])
        self.ask(item["id"])
        self.post(PHONE, self.phone, dict(saved, action="mobile", sync=False))
        self.assertIsNone(self.claim())
        self.assertEqual(
            self.post(AGENT, self.agent, dict(action="policy", project="Study")),
            dict(sync=False, reply=False),
        )
        hidden = answer()
        self.post(AGENT, self.agent, hidden)
        self.assertIsNone(self.note(hidden["id"])["full_text"])
        self.assertNotIn(hidden["body"], self.note(hidden["id"])["body"])
        self.assertFalse(self.note(hidden["id"])["can_reply"])
        ask = message("ask")
        self.post(AGENT, self.agent, ask)
        self.post(respond(ask["id"]), self.phone, dict(answer="yes"))
        self.assertIsNone(self.note(ask["id"])["received_at"])
        url = "/api/questions/" + ask["id"]
        self.assertEqual(self.c.get(url, headers=self.other).status_code, 404)
        self.assertEqual(self.c.get(url, headers=self.agent).json()["answer"], "yes")
        self.assertIsInstance(self.note(ask["id"])["received_at"], int)

    def test_expiry_and_cleanup(self):
        first = answer()
        self.post(AGENT, self.agent, first)
        self.ask(first["id"])
        now = self.package.now()
        with patch.object(self.package, "now", return_value=now + 901):
            self.assertIsNone(self.claim())
            self.assertEqual(self.note(first["id"])["followup"]["status"], "expired")
        cfg = self.prefs()
        self.post(PHONE, self.phone, dict(cfg, action="mobile", retention=1))
        other = answer()
        self.post(AGENT, self.original, other)
        with patch.object(self.package.database, "now", return_value=now + 86410):
            self.package.database.cleanup()
        self.assertEqual(self.inbox(self.phone), [])
        self.assertEqual(len(self.inbox(self.owner)), 1)
        with self.package.connect() as db:
            for table in ("an_notes", "an_jobs"):
                self.assertFalse(
                    db.execute(f"SELECT 1 FROM {table} WHERE mid=?", (first["id"],)).fetchone()
                )

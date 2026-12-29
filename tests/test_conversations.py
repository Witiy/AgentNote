"""Exercise the mobile workflow including retries, stale clients and untrusted identifiers."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch
from uuid import uuid4

from test_accounts import AGENT, PHONE, AccountFixture
from test_server import message, subscription

SESSION = "a" * 32
INBOX = "/api/inbox"
KEY_ID = "a1" * 12
PROOF = "b2" * 32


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

    def valid(self, jid, project="Study"):
        query = dict(action="policy", project=project, job_id=jid)
        return self.post(AGENT, self.agent, query)["job_valid"]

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
        self.assertEqual(item["permission_mode"], "readonly")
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

    def test_readonly_is_default_and_cannot_be_elevated_from_phone(self):
        item = answer()
        mid = self.post(AGENT, self.agent, item)["id"]
        self.assertEqual(self.note(mid)["permission_mode"], "readonly")
        self.assertIsNone(self.note(mid)["key_id"])
        self.assertEqual(self.inbox(self.phone)[0]["permission_mode"], "readonly")
        self.post(AGENT, self.agent, dict(item, permission_mode="readonly"))
        self.post(AGENT, self.agent, dict(item, key_id=KEY_ID), 422)
        self.post(AGENT, self.agent, dict(item, permission_mode="inherit", key_id=KEY_ID), 409)
        fake = dict(action="continue", id=uid(), text="Write.", proof=PROOF)
        self.post(respond(mid), self.phone, fake, 422)
        self.post(respond(mid), self.phone, dict(fake, permission_mode="inherit"), 409)
        self.assertIsNone(self.claim())
        job = self.ask(mid)
        self.post(respond(mid), self.phone, dict(job, permission_mode="inherit", proof=PROOF), 409)
        claimed = self.claim()
        self.assertEqual(claimed["permission_mode"], "readonly")
        self.assertIsNone(claimed["proof"])
        self.assertFalse(self.valid(claimed["id"]))

    def test_inherit_requires_explicit_mode_on_continue_and_steer(self):
        policy = self.post(AGENT, self.agent, dict(action="policy", project="Study"))
        self.assertIs(policy["supports_inherit"], True)
        self.assertNotIn("job_valid", policy)
        item = answer(permission_mode="inherit", key_id=KEY_ID)
        mid = self.post(AGENT, self.agent, item)["id"]
        self.post(AGENT, self.agent, item)
        self.post(AGENT, self.agent, dict(item, key_id="e" * 24), 409)
        self.post(AGENT, self.agent, answer(id=mid), 409)
        self.assertEqual(self.inbox(self.phone)[0]["permission_mode"], "inherit")
        self.assertEqual(self.inbox(self.phone)[0]["key_id"], KEY_ID)
        self.assertEqual(self.note(mid)["permission_mode"], "inherit")
        self.assertEqual(self.note(mid)["key_id"], KEY_ID)
        # Even the same message id in another account is independent.
        self.post(AGENT, self.original, answer(id=mid))
        self.assertEqual(self.inbox(self.owner)[0]["permission_mode"], "readonly")
        old = dict(action="continue", id=uid(), text="Please summarize.")
        self.post(respond(mid), self.phone, old, 409)
        self.post(respond(mid), self.phone, dict(old, permission_mode="readonly"), 409)
        for mode in (None, True, "custom"):
            self.post(respond(mid), self.phone, dict(old, permission_mode=mode), 422)
        inherit = dict(old, permission_mode="inherit")
        self.post(respond(mid), self.phone, inherit, 422)
        for proof in (None, 3, "a" * 65, "b" * 63, "G" * 64, PROOF.upper()):
            self.post(respond(mid), self.phone, dict(inherit, proof=proof), 422)
        self.assertIsNone(self.claim())
        confirmed = dict(inherit, proof=PROOF)
        self.post(respond(mid), self.agent, confirmed, 401)
        self.post(respond(mid), self.phone, confirmed)
        self.post(AGENT, self.phone, dict(action="claim", sessions=[SESSION]), 401)
        self.post(respond(mid), self.phone, confirmed)
        self.post(respond(mid), self.phone, dict(confirmed, proof="a" * 64), 409)
        self.post(respond(mid), self.phone, old, 409)
        self.assertIsNone(self.claim(self.other))
        self.assertFalse(self.valid(old["id"]))
        claimed = self.claim()
        self.assertEqual((claimed["id"], claimed["permission_mode"]), (old["id"], "inherit"))
        self.assertEqual(claimed["proof"], PROOF)
        self.assertIsNone(claimed["running_id"])
        self.assertTrue(self.valid(old["id"]))
        self.assertFalse(self.valid(old["id"], "Other project"))
        check = dict(action="policy", project="Study", job_id=old["id"])
        self.post(AGENT, self.other, check, 404)
        self.post(AGENT, self.agent, dict(check, job_id="invalid"), 422)
        running = dict(action="receipt", status="running", id=old["id"], steerable=True)
        self.post(AGENT, self.agent, running)
        self.assertFalse(self.valid(old["id"]))
        steer = dict(action="steer", running_id=old["id"], id=uid(), text="Only one sentence.")
        self.post(respond(mid), self.phone, steer, 409)
        self.post(respond(mid), self.phone, dict(steer, permission_mode="inherit"), 422)
        self.post(respond(mid), self.phone, dict(steer, permission_mode="inherit", proof="c" * 64))
        self.post(respond(mid), self.phone, steer, 409)
        extra = self.claim(running_id=old["id"])
        self.assertEqual(extra["permission_mode"], "inherit")
        self.assertEqual(extra["proof"], "c" * 64)
        self.assertEqual(extra["running_id"], old["id"])
        self.assertTrue(self.valid(extra["id"]))
        for visible in (self.note(mid), self.inbox(self.phone)[0]):
            self.assertNotIn("proof", visible)
            self.assertNotIn("proof", visible["followup"])
            self.assertNotIn("proof", visible["followup"]["steers"][0])
        result = answer(job_id=old["id"], permission_mode="inherit", key_id=KEY_ID)
        self.post(AGENT, self.agent, answer(job_id=old["id"]), 409)
        self.post(AGENT, self.agent, dict(result, key_id="a" * 24), 409)
        self.post(AGENT, self.agent, result)
        self.assertEqual(self.note(result["id"])["permission_mode"], "inherit")
        self.assertFalse(self.valid(extra["id"]))

    def test_final_check_rejects_revocation_supersession_expiry_and_disabled_replies(self):
        def receive(phone):
            item = answer(permission_mode="inherit", key_id=KEY_ID)
            mid = self.post(AGENT, self.agent, item)["id"]
            job = dict(
                action="continue", id=uid(), text="Hi", permission_mode="inherit", proof=PROOF
            )
            self.post(respond(mid), phone, job)
            self.assertEqual(self.claim()["id"], job["id"])
            self.assertTrue(self.valid(job["id"]))
            return job["id"]

        extra = self.pair(self.phone, role="phone")
        phone_id = self.info(extra)["current_device"]
        first = receive(extra)
        self.post(PHONE, self.phone, dict(action="revoke", id=phone_id))
        self.assertFalse(self.valid(first))
        second = receive(self.phone)
        third = receive(self.phone)
        self.assertFalse(self.valid(second))
        with patch.object(self.package, "now", return_value=self.package.now() + 301):
            self.assertFalse(self.valid(third))
        fourth = receive(self.phone)
        self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", reply=False))
        self.assertFalse(self.valid(fourth))

    def test_inherit_requires_a_bound_replyable_stop(self):
        self.post(AGENT, self.agent, answer(permission_mode="inherit"), 422)
        item = answer(permission_mode="inherit", key_id=KEY_ID)
        for change in (
            dict(category="notify"),
            dict(session=None),
            dict(project=None),
            dict(full_text=None),
            dict(can_reply=False),
            dict(can_reply=None),
            dict(permission_mode=None),
            dict(permission_mode="write"),
            dict(key_id=None),
            dict(key_id="1" * 23),
            dict(key_id="0" * 25),
            dict(key_id=KEY_ID.upper()),
            dict(key_id="x" * 24),
            dict(proof=PROOF),
        ):
            with self.subTest(change=change):
                self.post(AGENT, self.agent, dict(item, **change), 422)
        self.assertEqual(self.inbox(self.phone), [])

    def test_legacy_job_cannot_activate_inheritance_after_downgrade(self):
        item = answer(permission_mode="inherit", key_id=KEY_ID)
        mid = self.post(AGENT, self.agent, item)["id"]
        prior = dict(action="continue", id=uid(), text="Original.")
        # A downgraded v0.4 server did not record a phone permission acknowledgement.
        with self.package.connect(True) as db:
            t = self.package.now()
            db.execute(
                """INSERT INTO an_jobs(uid,id,device,mid,session,project,mode,text,
                created_at,status,updated,phone)
                SELECT uid,?,device,mid,session,project,'reply',?,?,'queued',?,'owner'
                FROM an_notes WHERE mid=?""",
                (prior["id"], prior["text"], t, t, mid),
            )
        self.post(
            respond(mid), self.phone, dict(prior, permission_mode="inherit", proof=PROOF), 409
        )
        self.assertIsNone(self.claim())
        self.assertEqual(self.note(mid)["followup"]["status"], "failed")

    def test_upgrade_existing_conversation_tables_twice(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE an_notes(uid,mid,device,session,seq);
                CREATE TABLE an_jobs(uid,mid,device,status,mode,created_at);
                INSERT INTO an_notes VALUES('owner','note','agent','thread',1);
                INSERT INTO an_jobs VALUES('owner','note','agent','queued','reply',1);
            """)
            self.package.setup(db)
            self.package.setup(db)
            for table in ("an_notes", "an_jobs"):
                row = db.execute(f"SELECT mid,permission_mode FROM {table}").fetchone()
                self.assertEqual(row, ("note", "readonly"))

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
            dict(sync=False, reply=False, supports_inherit=True),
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

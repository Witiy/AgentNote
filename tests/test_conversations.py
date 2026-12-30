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

    def catalog(self, phone=None):
        return self.c.get(INBOX, headers=phone or self.phone, params={"catalog": 1}).json()[
            "catalog"
        ]

    def chat(self, item, status=200, phone=None, **kwargs):
        params = {key: item[key] for key in ("device", "project", "session")}
        params.update(chat=1, **kwargs)
        result = self.c.get(INBOX, headers=phone or self.phone, params=params)
        self.assertEqual(result.status_code, status, result.text[:160])
        return result.json()

    def test_catalog_is_scoped_by_account_device_project_and_session(self):
        first = answer(body="## Topic", full_text="Only in this conversation")
        second = answer(project="中文 & / ?")
        third = answer(session="b" * 32)
        fourth = answer()
        for msg in (first, second, third):
            self.post(AGENT, self.agent, msg)
        self.post(AGENT, self.other, fourth)
        self.post(AGENT, self.agent, message("notify", project="Study"))
        self.post(AGENT, self.original, answer(id=first["id"], source="Mac", body="Private"))
        self.assertNotIn("catalog", self.c.get(INBOX, headers=self.phone).json())
        self.assertEqual(self.c.get(INBOX + "?catalog=1", headers=self.agent).status_code, 401)
        groups = self.catalog()
        self.assertEqual(
            [g["id"] for g in groups], [m["id"] for m in (fourth, third, second, first)]
        )
        self.assertNotEqual(groups[0]["device"], groups[3]["device"])
        self.assertEqual({g["device_name"] for g in groups}, {"Lab"})
        for group in groups:
            self.assertNotIn("full_text", group)
            self.assertNotIn("followup", group)
            self.assertNotIn("key_id", group)
            self.assertEqual((group["count"], group["unread"]), (1, 1))
            chat = self.chat(group)
            self.assertFalse(chat["has_more"])
            self.assertEqual([m["id"] for m in chat["items"]], [group["id"]])
        self.assertEqual(groups[-1]["title"], "Topic")
        self.assertEqual(self.chat(groups[-1])["items"][0]["full_text"], first["full_text"])
        self.assertEqual(self.chat(groups[0], phone=self.owner)["items"], [])
        self.chat(groups[0], before=first["id"], status=404)
        self.chat(groups[0], before="invalid", status=422)
        self.assertEqual(self.c.get(INBOX + "?chat=1", headers=self.phone).status_code, 422)
        self.assertEqual(
            self.c.get(INBOX + "?before=" + uid(), headers=self.phone).status_code, 422
        )
        (original,) = self.catalog(self.owner)
        self.assertEqual((original["device_name"], original["body"]), ("Mac", "Private"))
        self.post(PHONE, self.phone, dict(action="rename", id=groups[0]["device"], name="Node"))
        self.assertEqual(self.catalog()[0]["device_name"], "Node")
        self.post(PHONE, self.phone, dict(action="revoke", id=groups[0]["device"]))
        self.assertEqual(self.catalog()[0]["device_name"], "Lab")
        self.assertFalse(self.chat(groups[0])["items"][0]["can_reply"])

    def test_catalog_retention_archive_and_progress(self):
        item = answer(body="First title", permission_mode="inherit", key_id=KEY_ID)
        clock = self.package.now()
        with patch.object(self.package, "now", return_value=clock - 100):
            self.post(AGENT, self.agent, item)
        other = answer(session="c" * 32)
        self.post(AGENT, self.agent, other)
        self.assertEqual(self.catalog()[0]["id"], other["id"])
        with patch.object(self.package, "now", return_value=clock + 5):
            job = self.ask(item["id"], permission_mode="inherit", proof=PROOF)
            recent = self.catalog()[0]
            self.assertEqual(recent["created_at"], clock + 5)
            self.assertEqual(recent["body"], job["text"])
            self.assertEqual(recent["state"], "queued")
            self.assertEqual(recent["unread"], 0)
            self.assertEqual(recent["permission_mode"], "inherit")
            self.assertNotIn("proof", recent)
            self.claim()
            self.post(
                AGENT,
                self.agent,
                dict(action="receipt", status="running", id=job["id"], steerable=True),
            )
            steer = dict(
                action="steer",
                running_id=job["id"],
                id=uid(),
                text="Only a table.",
                permission_mode="inherit",
                proof=PROOF,
            )
            self.post(respond(item["id"]), self.phone, steer)
            self.assertEqual(self.catalog()[0]["body"], steer["text"])
            event = message("permission", session=SESSION, project="Study")
            self.post(AGENT, self.agent, event)
            newest = self.catalog()[0]
            self.assertEqual(
                (newest["id"], newest["count"], newest["state"]), (event["id"], 1, "running")
            )
            self.assertEqual(newest["permission_mode"], "inherit")
            result = answer(job_id=job["id"], permission_mode="inherit", key_id=KEY_ID)
            self.post(AGENT, self.agent, result)
        group = self.catalog()[0]
        self.assertEqual(
            (group["id"], group["title"], group["count"]), (result["id"], "First title", 2)
        )
        self.assertIsNone(group["state"])
        self.assertEqual(group["unread"], 2)
        self.post(PHONE, self.phone, dict(action="mark", id=result["id"], archived=True))
        self.assertEqual(self.catalog()[0]["unread"], 1)
        for mid in (item["id"], event["id"]):
            self.post(PHONE, self.phone, dict(action="mark", id=mid, archived=True))
        self.assertEqual([g["id"] for g in self.catalog()], [other["id"]])
        new, notice, old = self.chat(group)["items"]
        self.assertEqual(new["parent_id"], old["id"])
        self.assertEqual(notice["category"], "permission")
        self.assertEqual(old["followup"]["text"], job["text"])
        self.assertEqual(old["followup"]["steers"][0]["text"], steer["text"])
        self.assertNotIn("proof", old["followup"])
        self.assertNotIn("proof", old["followup"]["steers"][0])
        self.post(PHONE, self.phone, dict(action="mark", id=result["id"], archived=False))
        with patch.object(self.package, "now", return_value=clock + 7 * 86400 + 6):
            self.assertEqual(self.catalog(), [])
            self.assertEqual(self.chat(group)["items"], [])
            self.chat(group, status=404, before=new["id"])

    def test_catalog_beyond_inbox_limit_and_stable_history_pages(self):
        first = answer()
        self.post(AGENT, self.original, first)
        second = answer(session="d" * 32)
        self.post(AGENT, self.original, second)
        # Seed 210 answers at the same timestamp without changing the write rate limit.
        ids = [uid() for _ in range(210)]
        with self.package.connect(True) as db:
            for mid in ids:
                db.execute(
                    """INSERT INTO messages SELECT ?,source,kind,title,body,options,created_at,
                    expires_at,answer,request_hash FROM messages WHERE id=?""",
                    (mid, second["id"]),
                )
                db.execute(
                    """INSERT INTO an_delivery(mid,category,mode,first_at)
                    SELECT ?,'stop','silent',created_at FROM messages WHERE id=?""",
                    (mid, mid),
                )
                db.execute(
                    """INSERT INTO an_notes(uid,mid,device,project,session,full_text,can_reply)
                    VALUES('owner',?,'owner','Study',?,?,1)""",
                    (mid, second["session"], mid),
                )
            db.execute("UPDATE an_notes SET full_text=? WHERE mid=?", ("文" * 120000, ids[-1]))
        self.assertEqual(len(self.inbox(self.owner)), 200)
        large, earlier = self.catalog(self.owner)
        self.assertEqual(earlier["id"], first["id"])
        self.assertEqual((large["count"], large["unread"]), (211, 211))
        page = self.chat(large, phone=self.owner)
        self.assertEqual(len(page["items"]), 1)
        self.assertTrue(page["items"][0]["can_reply"])
        self.assertEqual(len(page["items"][0]["full_text"]), 120000)
        self.assertTrue(page["has_more"])
        # A concurrent insert must not move the next page's anchor.
        with self.package.connect(True) as db:
            db.execute("UPDATE messages SET created_at=created_at-120")
        self.post(AGENT, self.original, answer(session=second["session"]))
        seen = [ids[-1]]
        while page["has_more"]:
            page = self.chat(large, phone=self.owner, before=seen[-1])
            self.assertLessEqual(len(page["items"]), 20)
            self.assertTrue(page["items"])
            self.assertFalse(any(row["can_reply"] for row in page["items"]))
            seen.extend(row["id"] for row in page["items"])
            self.assertLessEqual(len(seen), 211)
        self.assertEqual(seen, [*reversed(ids), second["id"]])

    def test_organize_changes_one_setting_within_the_verified_scope(self):
        first = answer(body="## Opening")
        mid = self.post(AGENT, self.agent, first)["id"]
        self.post(AGENT, self.agent, answer(session="b" * 32))
        self.post(AGENT, self.agent, answer(project="Other"))
        self.post(AGENT, self.other, answer())
        change = dict(action="organize", id=mid)
        self.post(PHONE, self.owner, dict(change, pinned=True), 404)
        self.post(PHONE, self.agent, dict(change, pinned=True), 401)
        for fields in (
            {},
            dict(pinned=True, title="a"),
            dict(title=None),
            dict(title="a\nb"),
            dict(title="x" * 49),
            dict(pinned=1),
            dict(project="Other"),
        ):
            self.post(PHONE, self.phone, dict(change, **fields), 422)
        for fields in (dict(pinned=True), dict(title="  新名字  "), dict(project_pinned=True)):
            self.post(PHONE, self.phone, dict(change, **fields))
        self.post(AGENT, self.original, answer(id=mid))
        self.assertFalse(self.catalog(self.owner)[0]["pinned"])
        newest = self.post(AGENT, self.agent, answer())["id"]
        group, other, separate, sibling = self.catalog()
        self.assertEqual(
            (group["id"], group["title"], group["custom_title"]), (newest, "新名字", "新名字")
        )
        self.assertTrue(group["pinned"])
        self.assertTrue(group["project_pinned"])
        self.assertEqual(group, self.chat(group)["conversation"])
        for row in (other, separate, sibling):
            self.assertFalse(row["pinned"])
            self.assertEqual(row["custom_title"], "")
            self.assertEqual(row["project_pinned"], row == sibling)
        self.post(PHONE, self.phone, dict(change, title=""))
        reset = self.catalog()[0]
        self.assertEqual(reset["title"], "Opening")
        self.assertTrue(reset["pinned"])

    def test_owner_uses_source_for_labels_prompt_pauses_and_history(self):
        first = answer(source="Desktop", project="Shared")
        second = answer(source="Laptop", project="Shared")
        for item in (first, second):
            self.post(AGENT, self.original, item)
        data = dict(action="organize", id=first["id"])
        self.post(PHONE, self.owner, dict(data, prompt_sync=False))
        self.post(PHONE, self.owner, dict(data, title="Desktop only"))
        laptop, desktop = self.catalog(self.owner)
        self.assertEqual((desktop["title"], laptop["custom_title"]), ("Desktop only", ""))
        self.chat(desktop, phone=self.owner, status=409)
        for row in (desktop, laptop):
            result = self.chat(row, phone=self.owner, source=row["source"])
            self.assertEqual([m["id"] for m in result["items"]], [row["id"]])
            policy = dict(action="policy", project="Shared", source=row["source"])
            self.assertEqual(self.post(AGENT, self.original, policy)["prompt_sync"], row == laptop)
        self.post(PHONE, self.owner, dict(data, prompt_sync=True))

    def test_desktop_prompt_stays_in_chat_and_obeys_both_gates(self):
        sub = subscription()
        sub["endpoint"] += "/test-prompts"
        self.post("/api/subscribe", self.phone, sub)
        rule = dict(project="Study", levels=dict(stop="push"))
        self.post(
            PHONE, self.phone, dict(self.prefs(), action="mobile", preview="summary", rules=[rule])
        )
        policy = dict(action="policy", project="Study", source="demo")
        flags = self.post(AGENT, self.agent, policy)
        self.assertTrue(flags["supports_prompts"])
        self.assertTrue(flags["prompt_sync"])
        secret = "只显示在对话中的电脑输入"
        item = answer(prompt_allowed=True, desktop_prompt=secret, prompt_truncated=True)
        for invalid in (
            dict(prompt_allowed=False),
            dict(full_text=None, can_reply=False),
            dict(desktop_prompt=" "),
            dict(desktop_prompt="x" * 4001),
            dict(job_id=uid()),
            dict(desktop_prompt=None),
        ):
            self.post(AGENT, self.agent, dict(item, **invalid), 422)
        mid = self.post(AGENT, self.agent, item)["id"]
        self.post(AGENT, self.agent, item)
        self.post(AGENT, self.agent, dict(item, desktop_prompt="changed"), 409)
        (group,) = self.catalog()
        self.assertTrue(group["prompt_allowed"])
        self.assertTrue(self.push.called)
        for result in (self.push.call_args, self.note(mid), group, self.inbox(self.phone)):
            self.assertNotIn(secret, str(result))
        detail = self.chat(group)["items"][0]
        self.assertEqual(detail["desktop_prompt"], secret)
        self.assertTrue(detail["prompt_truncated"])
        change = dict(action="organize", id=mid, prompt_sync=False)
        self.post(PHONE, self.phone, change)
        self.assertFalse(self.post(AGENT, self.agent, policy)["prompt_sync"])
        self.assertTrue(self.post(AGENT, self.other, policy)["prompt_sync"])
        self.assertTrue(self.post(AGENT, self.agent, dict(policy, project="Other"))["prompt_sync"])
        # A response already in transit cannot bypass a newer pause, even on retry.
        late = dict(item, id=uid())
        self.post(AGENT, self.agent, late)
        self.assertFalse(self.catalog()[0]["prompt_sync"])
        self.post(PHONE, self.phone, dict(change, prompt_sync=True))
        self.post(AGENT, self.agent, late)
        recent, original = self.chat(group)["items"]
        self.assertIsNone(recent["desktop_prompt"])
        self.assertFalse(recent["prompt_truncated"])
        self.assertEqual(original["desktop_prompt"], secret)
        self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", sync=False))
        self.assertFalse(self.post(AGENT, self.agent, policy)["prompt_sync"])
        self.post(AGENT, self.agent, dict(item, id=uid()))
        self.assertIsNone(self.chat(group)["items"][0]["desktop_prompt"])

    def test_desktop_activity_order_approval_timeout_and_completion(self):
        clock = self.package.now()
        run = dict(
            action="activity",
            id=uid(),
            session=SESSION,
            source="demo",
            project="Study",
            state="running",
            prompt_allowed=True,
            started_at=clock,
        )
        self.post(AGENT, self.agent, run)
        self.assertEqual(self.catalog(), [])
        with patch.object(self.package, "now", return_value=clock):
            mid = self.post(AGENT, self.agent, answer())["id"]
            self.assertEqual(self.catalog()[0]["task"], "completed")
            self.post(AGENT, self.other, run)
            self.assertFalse(self.catalog()[0]["prompt_allowed"])
            self.post(AGENT, self.agent, dict(run, desktop_prompt="No"), 422)
            self.post(AGENT, self.agent, run)
            group = self.catalog()[0]
            self.assertEqual(group["task"], "running")
            self.assertEqual(group["count"], 1)
            self.assertTrue(group["prompt_allowed"])
            self.assertFalse(self.note(mid)["can_reply"])
            query = dict(action="continue", id=uid(), text="Too early")
            self.post(respond(mid), self.phone, query, 409)
            event = message("permission", session=SESSION, project="Study")
            self.post(AGENT, self.agent, event)
            self.post(AGENT, self.agent, run)
            self.assertEqual(self.catalog()[0]["task"], "approval")
            self.post(respond(mid), self.phone, query, 409)
        with patch.object(self.package, "now", return_value=clock + 601):
            self.assertEqual(self.catalog()[0]["task"], "unknown")
        with patch.object(self.package, "now", return_value=clock + 2):
            self.post(AGENT, self.agent, answer(id=run["id"], prompt_allowed=False))
            self.post(AGENT, self.agent, run)
            result = self.chat(group)
            self.assertEqual(result["conversation"]["task"], "completed")
            self.assertFalse(result["conversation"]["prompt_allowed"])
            self.assertTrue(result["items"][0]["can_reply"])
            current = dict(run, id=uid(), started_at=clock + 2)
            self.post(AGENT, self.agent, current)
            self.post(AGENT, self.agent, dict(current, state="interrupted"))
            self.post(AGENT, self.agent, current)
            self.post(AGENT, self.agent, dict(run, id=uid()))
            self.assertEqual(self.catalog()[0]["task"], "failed")

    def test_mobile_job_activity_and_cleanup(self):
        clock = self.package.now()
        self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", retention=1))
        mid = self.post(AGENT, self.agent, answer())["id"]
        change = dict(action="organize", id=mid)
        self.post(PHONE, self.phone, dict(change, title="Short lived"))
        self.post(PHONE, self.phone, dict(change, prompt_sync=False))
        run = dict(
            action="activity",
            id=uid(),
            session=SESSION,
            source="demo",
            project="Study",
            state="running",
            prompt_allowed=True,
        )
        job = self.ask(mid)
        self.assertEqual(self.catalog()[0]["task"], "queued")
        self.claim()
        self.post(AGENT, self.agent, run)
        self.assertEqual(self.catalog()[0]["task"], "received")
        self.post(AGENT, self.agent, dict(action="receipt", id=job["id"], status="running"))
        self.assertEqual(self.catalog()[0]["task"], "running")
        with patch.object(self.package, "now", return_value=clock + 5):
            self.post(
                AGENT,
                self.agent,
                dict(action="receipt", id=job["id"], status="failed", error="Stopped"),
            )
            self.assertEqual(self.catalog()[0]["task"], "failed")
            self.post(AGENT, self.agent, dict(run, id=uid()))
            self.assertEqual(self.catalog()[0]["task"], "running")
        with patch.object(self.package.database, "now", return_value=clock + 86410):
            self.package.database.cleanup()
        self.post(AGENT, self.agent, answer())
        (new,) = self.catalog()
        self.assertEqual(new["custom_title"], "")
        self.assertFalse(new["prompt_sync"])
        self.assertFalse(new["prompt_allowed"])
        self.assertEqual(new["task"], "completed")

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
            self.assertEqual(
                db.execute("SELECT desktop_prompt,prompt_truncated FROM an_notes").fetchone(),
                (None, 0),
            )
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

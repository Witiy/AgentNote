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

    def desktop(self, **kw):
        return dict(
            dict(
                action="activity",
                id=uid(),
                project="Study",
                source="demo",
                session=SESSION,
                state="running",
                prompt_allowed=True,
                desktop_prompt="未完成回合的输入",
                prompt_truncated=False,
            ),
            **kw,
        )

    def test_live_first_turn_private_preview_and_atomic_completion(self):
        event = self.desktop(prompt_truncated=True)
        mid = event["id"]
        text = event["desktop_prompt"]
        policy = dict(action="policy", source="demo", project="Study")
        flags = self.post(AGENT, self.agent, policy)
        self.assertTrue(flags["supports_live_prompts"])
        self.assertTrue(flags["live_prompt_sync"])
        for change in (
            dict(prompt_allowed=False),
            dict(state="interrupted"),
            dict(desktop_prompt=" "),
            dict(desktop_prompt="x" * 4001),
            dict(desktop_prompt=None),
        ):
            self.post(AGENT, self.agent, dict(event, **change), 422)
        self.post(AGENT, self.agent, event)
        self.post(AGENT, self.agent, dict(event, desktop_prompt="重试不应覆盖"))
        (row,) = self.catalog()
        self.assertTrue(row["temporary"])
        self.assertEqual((row["id"], row["count"], row["task"]), (mid, 0, "running"))
        self.assertNotIn(text, str(row))
        self.assertFalse(self.push.called)
        self.assertFalse(self.inbox(self.phone))
        self.assertEqual(self.c.get(INBOX + "?id=" + mid, headers=self.phone).status_code, 404)
        self.post(respond(mid), self.phone, dict(action="continue", id=uid(), text="Wait"), 404)
        self.assertIsNone(self.claim())
        result = self.chat(row)
        self.assertFalse(result["items"])
        self.assertEqual(
            result["pending_input"],
            dict(id=mid, text=text, truncated=True, created_at=row["created_at"]),
        )
        self.post(PHONE, self.phone, dict(action="organize", id=mid, title="首轮命名"))
        self.package.database.cleanup()
        self.assertEqual(self.catalog()[0]["title"], "首轮命名")
        self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
        self.assertEqual(self.catalog()[0]["task"], "approval")
        self.assertEqual(self.chat(row)["pending_input"]["text"], text)
        final = answer(id=mid, prompt_allowed=True, desktop_prompt=text)
        self.post(AGENT, self.agent, final)
        self.post(AGENT, self.agent, event)
        self.post(AGENT, self.agent, final)
        (done,) = self.catalog()
        self.assertFalse(done.get("temporary"))
        self.assertEqual((done["title"], done["count"], done["task"]), ("首轮命名", 1, "completed"))
        result = self.chat(done)
        self.assertIsNone(result["pending_input"])
        self.assertEqual(str(result).count(text), 1)
        self.assertNotIn(text, str(self.note(mid)))

    def test_pending_scope_paginated_history_and_interrupt(self):
        mid = self.post(AGENT, self.agent, answer())["id"]
        clock = self.package.now()
        active = self.desktop(started_at=clock + 1)
        with patch.object(self.package, "now", return_value=clock + 1):
            self.post(AGENT, self.agent, active)
            (row,) = self.catalog()
            self.assertNotIn(active["desktop_prompt"], str(self.catalog()))
            self.assertNotIn("pending_input", self.chat(row, before=mid))
            self.assertIsNone(self.chat(row, phone=self.owner)["pending_input"])
            self.assertIsNone(self.chat(row, project="Different")["pending_input"])
            self.assertIsNone(self.chat(row, session="c" * 32)["pending_input"])
            self.assertEqual(self.chat(row)["pending_input"]["id"], active["id"])
            self.assertFalse(self.chat(row)["items"][0]["can_reply"])
            self.post(AGENT, self.other, self.desktop(desktop_prompt="Other"))
            sibling = next(item for item in self.catalog() if item["device"] != row["device"])
            self.assertEqual(self.chat(sibling)["pending_input"]["text"], "Other")
            interrupted = dict(active, state="interrupted")
            del interrupted["desktop_prompt"], interrupted["prompt_truncated"]
            self.post(AGENT, self.agent, interrupted)
            self.post(AGENT, self.agent, active)
            self.assertIsNone(self.chat(row)["pending_input"])
            self.assertEqual(self.chat(row)["conversation"]["task"], "failed")
            self.post(AGENT, self.agent, self.desktop(started_at=clock, desktop_prompt="Stale"))
            self.assertIsNone(self.chat(row)["pending_input"])
            self.post(AGENT, self.agent, self.desktop(started_at=clock + 1))
            self.post(AGENT, self.agent, interrupted)
            self.assertEqual(self.chat(row)["conversation"]["task"], "running")
        with patch.object(self.package, "now", return_value=clock + 601):
            self.assertIsNone(self.chat(row)["pending_input"])
            self.assertEqual(self.chat(row)["conversation"]["task"], "unknown")
            self.assertEqual(len(self.catalog()), 1)
            with self.package.connect() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT desktop_prompt FROM an_activity WHERE mid=?", (sibling["id"],)
                    ).fetchone()[0]
                )

    def test_pending_legacy_sources_pause_and_veto_during_stop(self):
        first = self.desktop(source="Laptop")
        second = self.desktop(source="Desktop", desktop_prompt="Other")
        self.post(AGENT, self.original, first)
        self.post(AGENT, self.original, second)
        row = next(r for r in self.catalog(self.owner) if r["source"] == "Laptop")
        self.chat(row, phone=self.owner, status=409)

        def preview(source):
            return self.chat(row, phone=self.owner, source=source)["pending_input"]

        self.assertEqual(preview("Laptop")["text"], first["desktop_prompt"])
        self.assertIsNone(preview("None"))
        pause = dict(action="organize", id=first["id"], prompt_sync=False)
        self.post(PHONE, self.phone, pause, 404)
        self.post(PHONE, self.owner, pause)
        self.assertIsNone(preview("Laptop"))
        self.assertEqual(preview("Desktop")["text"], "Other")
        self.post(PHONE, self.owner, dict(pause, prompt_sync=True))
        self.post(AGENT, self.original, first)
        self.assertIsNone(preview("Laptop"))
        self.post(
            AGENT,
            self.original,
            answer(
                id=first["id"],
                source="Laptop",
                prompt_allowed=True,
                desktop_prompt=first["desktop_prompt"],
            ),
        )
        self.assertIsNone(
            self.chat(row, phone=self.owner, source="Laptop")["items"][0]["desktop_prompt"]
        )
        self.post(
            AGENT, self.original, answer(id=second["id"], source="Desktop", prompt_allowed=False)
        )
        self.assertIsNone(preview("Desktop"))

    def test_pending_first_turn_interrupt_out_of_order(self):
        event = self.desktop()
        stop = {k: v for k, v in event.items() if k not in ("desktop_prompt", "prompt_truncated")}
        stop["state"] = "interrupted"
        self.post(AGENT, self.agent, stop)
        self.post(AGENT, self.agent, event)
        self.assertFalse(self.catalog())
        next_turn = self.desktop()
        self.post(AGENT, self.agent, next_turn)
        self.post(AGENT, self.agent, dict(stop, id=next_turn["id"]))
        self.post(AGENT, self.agent, next_turn)
        (row,) = self.catalog()
        self.assertEqual(row["task"], "failed")
        self.assertIsNone(self.chat(row)["pending_input"])

    def test_pending_disabled_project_or_delivery_is_not_revived(self):
        policy = dict(action="policy", source="demo", project="Study")
        for rule in (dict(sync=False), dict(levels={"stop": "off"})):
            self.post(AGENT, self.agent, self.desktop())
            (row,) = self.catalog()
            self.assertIsNotNone(self.chat(row)["pending_input"])
            self.post(
                PHONE,
                self.phone,
                dict(self.prefs(), action="mobile", rules=[dict(project="Study", **rule)]),
            )
            self.assertFalse(self.post(AGENT, self.agent, policy)["live_prompt_sync"])
            self.assertIsNone(self.chat(row)["pending_input"])
            self.post(AGENT, self.agent, self.desktop(session="b" * 32))
            self.assertEqual(len(self.catalog()), 1)
            self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", rules=[]))
            self.assertIsNone(self.chat(row)["pending_input"])
            self.post(AGENT, self.agent, answer(id=row["id"], prompt_allowed=True))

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
            self.post(AGENT, self.agent, dict(run, prompt_allowed=False, desktop_prompt="No"), 422)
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

    def beat(self, *tasks, token=None, source="demo", probe=False, status=200):
        return self.post(
            AGENT,
            token or self.agent,
            dict(action="heartbeat", source=source, tasks=list(tasks), probe=probe),
            status,
        )

    def test_long_reply_heartbeat_recovery_and_final_timing(self):
        t = self.package.now()
        with patch.object(self.package, "now", return_value=t) as clock:
            mid = self.post(AGENT, self.agent, answer())["id"]
            jid = self.ask(mid)["id"]
            task = dict(id=jid, kind="reply", session=SESSION, project="Study")
            self.assertEqual(
                self.beat(task, probe=True), dict(active=[], received=[], result_ids={})
            )
            self.assertEqual(self.claim()["id"], jid)
            self.assertEqual(self.beat(task, probe=True)["received"], [jid])
            self.assertFalse(self.beat(task)["active"])
            self.assertIsNone(self.catalog()[0]["started_at"])
            clock.return_value = t + 4
            receipt = dict(action="receipt", status="running", id=jid, steerable=True)
            self.post(AGENT, self.agent, receipt)
            clock.return_value = t + 1200
            self.assertEqual(self.catalog()[0]["task"], "unknown")
            self.assertEqual(self.beat(task), dict(active=[jid]))
            self.post(AGENT, self.agent, receipt)
            (row,) = self.catalog()
            self.assertEqual(row["task"], "running")
            self.assertEqual(row["started_at"], t + 4)
            self.assertEqual(row["last_heartbeat"], t + 1200)
            self.assertIsNone(row["duration_seconds"])
            self.assertEqual(self.chat(row)["server_now"], t + 1200)
            self.assertTrue(self.note(mid)["followup"]["steerable"])
            clock.return_value = t + 1380
            self.assertEqual(self.beat(task, probe=True)["active"], [jid])
            self.assertEqual(self.catalog()[0]["task"], "disconnected")
            job = self.note(mid)["followup"]
            self.assertEqual((job["status"], job["task"]), ("running", "disconnected"))
            self.assertFalse(job["steerable"])
            self.assertIsNone(self.claim())
            self.post(
                respond(mid),
                self.phone,
                dict(action="steer", id=uid(), running_id=jid, text="too late"),
                409,
            )
            # Heartbeats extend the idle window but never the original start.
            clock.return_value = t + 86430
            self.assertEqual(self.beat(dict(task, state="approval"))["active"], [jid])
            active = self.catalog()[0]
            self.assertEqual((active["task"], active["approval_at"]), ("approval", t + 86430))
            clock.return_value = t + 86460
            self.beat(dict(task, state="running"))
            self.assertTrue(self.note(mid)["followup"]["steerable"])
            clock.return_value = t + 86470
            final = answer(job_id=jid)
            self.post(AGENT, self.agent, final)
            clock.return_value = t + 87000
            self.post(AGENT, self.agent, final)
            self.assertFalse(self.beat(task)["active"])
            self.assertEqual(
                self.beat(task, probe=True),
                dict(active=[], received=[], result_ids={jid: final["id"]}),
            )
            self.assertFalse(self.beat(task, probe=True, token=self.other)["result_ids"])
            (done,) = self.catalog()
            self.assertEqual(done["task"], "completed")
            latest, first = self.chat(done)["items"]
            for entry in (done, latest, first["followup"]):
                self.assertEqual(entry["started_at"], t + 4)
                self.assertEqual(entry["last_heartbeat"], t + 86460)
                self.assertEqual(entry["duration_seconds"], 86466)
            self.post(AGENT, self.agent, answer())
            self.assertFalse(self.beat(task, probe=True)["result_ids"])

    def test_desktop_heartbeat_preserves_approval_but_not_preview(self):
        t = self.package.now()
        with patch.object(self.package, "now", return_value=t) as clock:
            event = self.desktop(started_at=t)
            task = dict(id=event["id"], kind="desktop", session=SESSION, project="Study")
            self.post(AGENT, self.agent, event)
            clock.return_value = t + 15
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            clock.return_value = t + 590
            self.assertEqual(self.beat(task)["active"], [event["id"]])
            (row,) = self.catalog()
            self.assertEqual(self.chat(row)["pending_input"]["created_at"], t)
            clock.return_value = t + 605
            self.beat(dict(task, state="approval"))
            current = self.chat(row)
            self.assertIsNone(current["pending_input"])
            self.assertEqual(current["conversation"]["task"], "approval")
            self.assertEqual(current["conversation"]["approval_at"], t + 15)
            self.assertNotIn(event["desktop_prompt"], str(current))
            with self.package.connect() as db:
                self.assertIsNone(
                    db.execute(
                        "SELECT desktop_prompt FROM an_activity WHERE mid=?",
                        (event["id"],),
                    ).fetchone()[0]
                )
            self.beat(dict(task, state="running"))
            self.assertEqual(self.catalog()[0]["task"], "running")
            self.assertIsNone(self.catalog()[0]["approval_at"])
            clock.return_value = t + 800
            self.assertEqual(self.catalog()[0]["task"], "disconnected")
            self.beat(task)
            clock.return_value = t + 910
            self.post(AGENT, self.agent, answer(id=event["id"]))
            (done,) = self.catalog()
            self.assertEqual(done["task"], "completed")
            self.assertEqual(done["duration_seconds"], 910)
            self.assertEqual(self.chat(done)["items"][0]["last_heartbeat"], t + 800)
            self.assertFalse(self.beat(task)["active"])

    def test_metadata_only_tracking_scope_and_interrupt(self):
        t = self.package.now()
        with patch.object(self.package, "now", return_value=t) as clock:
            event = self.desktop(prompt_allowed=False, started_at=t)
            del event["desktop_prompt"], event["prompt_truncated"]
            mid = event["id"]
            task = dict(id=mid, kind="desktop", session=SESSION, project="Study")
            caps = self.post(
                AGENT, self.agent, dict(action="policy", source="demo", project="Study")
            )
            self.assertTrue(caps["supports_heartbeat"])
            self.post(AGENT, self.agent, event)
            self.beat(task, token=self.phone, status=401)
            self.beat(task, task, status=422)
            self.beat(dict(task, text="secret"), status=422)
            self.beat(dict(task, state="failed"), status=422)
            self.assertFalse(self.beat(task, token=self.other)["active"])
            self.assertFalse(self.beat(task, token=self.original)["active"])
            for change in (
                dict(project="Other"),
                dict(session="x" * 32),
                dict(id=uid()),
                dict(kind="reply"),
            ):
                self.assertFalse(self.beat(dict(task, **change))["active"])
            self.assertFalse(self.catalog())
            clock.return_value = t + 45
            self.beat(task)
            (row,) = self.catalog()
            self.assertTrue(row["temporary"])
            self.assertFalse(self.chat(row)["pending_input"])
            self.assertFalse(self.inbox(self.phone))
            clock.return_value = t + 650
            self.beat(task)
            with patch.object(self.package.database, "now", return_value=t + 650):
                self.package.database.cleanup()
            self.assertEqual(self.catalog()[0]["task"], "running")
            clock.return_value = t + 704
            self.post(AGENT, self.agent, dict(event, state="interrupted"))
            self.assertFalse(self.beat(task)["active"])
            (stopped,) = self.catalog()
            self.assertEqual((stopped["task"], stopped["duration_seconds"]), ("failed", 704))
            self.post(AGENT, self.original, event | {"started_at": t + 704})
            self.assertFalse(self.beat(task, token=self.original, source="other")["active"])
            self.assertEqual(self.beat(task, token=self.original)["active"], [mid])
            self.post(AGENT, self.original, answer(id=mid))

    def test_heartbeat_never_extends_parent_retention_or_creates_reply(self):
        t = self.package.now()
        self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", retention=1))
        with patch.object(self.package, "now", return_value=t - 86350) as clock:
            parent = self.post(AGENT, self.agent, answer())["id"]
            clock.return_value = t
            event = self.desktop(started_at=t)
            task = dict(id=event["id"], kind="desktop", session=SESSION, project="Study")
            self.post(AGENT, self.agent, event)
            self.beat(task)
            self.assertFalse(self.note(parent)["can_reply"])
            clock.return_value = t + 60
            self.beat(task)
            with patch.object(self.package.database, "now", return_value=t + 60):
                self.package.database.cleanup()
            (current,) = self.catalog()
            self.assertEqual((current["id"], current["task"]), (event["id"], "running"))
            self.assertFalse(self.chat(current)["items"])
            self.post(PHONE, self.phone, dict(action="organize", id=current["id"], title="测试"))
            self.assertEqual(self.catalog()[0]["title"], "测试")
            self.assertFalse(self.inbox(self.phone))
            self.assertIsNone(self.claim())
            clock.return_value = t + 86400
            self.assertFalse(self.beat(task)["active"])
            self.assertFalse(self.catalog())

    def test_distinct_sessions_claim_and_probe_permissions(self):
        others = "b" * 32
        jobs = []
        for session in (SESSION, others):
            mid = self.post(AGENT, self.agent, answer(session=session))["id"]
            jobs.append(
                dict(kind="reply", id=self.ask(mid)["id"], session=session, project="Study")
            )
        request = dict(action="claim", sessions=[SESSION, others])
        with ThreadPoolExecutor(2) as pool:
            received = list(
                pool.map(lambda _: self.post(AGENT, self.agent, request)["job"]["id"], range(2))
            )
        self.assertCountEqual(received, [j["id"] for j in jobs])
        for jid in received:
            self.post(AGENT, self.agent, dict(action="receipt", id=jid, status="running"))
        self.assertFalse(self.post(AGENT, self.agent, request)["job"])
        self.assertCountEqual(self.beat(*jobs)["active"], received)
        self.assertFalse(self.beat(*jobs, token=self.other, probe=True)["active"])
        self.assertFalse(self.beat(dict(jobs[0], session=others))["active"])
        self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
        states = {r["session"]: r["task"] for r in self.catalog()}
        self.assertEqual(states, {SESSION: "approval", others: "running"})
        self.post(PHONE, self.phone, dict(self.prefs(), action="mobile", reply=False))
        self.assertFalse(self.beat(*jobs, probe=True)["active"])
        self.assertFalse(self.beat(*jobs)["active"])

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
                self.assertEqual(
                    db.execute(f"SELECT started_at,last_heartbeat FROM {table}").fetchone(),
                    (None, None),
                )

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

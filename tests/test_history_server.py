"""Exercise the authenticated, on-demand history channel with real SQLite requests."""

import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond, uid
from test_server import message


class HistoryServer(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.project = dict(project="Study", source="Lab")
        self.assertIsNone(self.claim())
        self.scope = dict(self.project, device=self.catalog()["history_projects"][0]["device"])
        self.thread = dict(self.scope, session=SESSION)
        self.clock = self.package.now()
        self.turn = dict(id=uid(), created_at=self.clock - 90 * 86400, full_text="历史文本")

    def claim(self, token=None, source="Lab", grants=None):
        if grants is None:
            grants = [dict(project="Study", prompts=True)]
        return self.post(
            AGENT, token or self.agent, dict(action="history_claim", source=source, projects=grants)
        )["job"]

    def get(self, user=None, code=200, **params):
        result = self.c.get(INBOX, headers=user or self.phone, params=params)
        self.assertEqual(result.status_code, code, result.text[:200])
        return result.json()

    def catalog(self, user=None):
        return self.get(user, catalog=1)

    def chat(self, before=None, **kw):
        params = dict(self.thread, chat=1)
        if before:
            params["before"] = before
        return self.get(**params, **kw)

    def request(self, discover=False, status=200, **kw):
        data = dict(
            self.scope if discover else self.thread,
            action="history_request",
            kind="discover" if discover else "sync",
        )
        data.update(kw)
        return self.post(PHONE, self.phone, data, status).get("id")

    def new(self, discover=False, **kw):
        jid = self.request(discover, **kw)
        job = self.claim()
        self.assertEqual(job["id"], jid)
        self.assertEqual(job["prompts"], kw.get("prompts", False))
        self.assertIs(job.get("titles", False), kw.get("titles", False))
        return jid

    def batch(self, jid, token=None, status=200, **kw):
        return self.post(
            AGENT, token or self.agent, dict(action="history_batch", id=jid, **kw), status
        )

    def finish(self, jid, token=None, status=200):
        return self.post(
            AGENT,
            token or self.agent,
            dict(action="history_finish", id=jid, status="completed"),
            status,
        )

    def state(self, jid, user=None, status=200):
        return self.post(PHONE, user or self.phone, dict(action="history_status", id=jid), status)

    def discover(self):
        jid = self.new(True)
        candidate = dict(id=uid(), session=SESSION, title="never reveal", updated=self.clock)
        self.batch(jid, entries=[candidate, candidate])
        self.finish(jid)
        result = self.state(jid)
        self.assertEqual(result["count"], 1)
        self.assertNotIn(candidate["title"], str(result))
        self.assertEqual(result["entries"][0]["session"], SESSION)
        return jid

    def erase(self, mode="all", status=200, **kw):
        data = dict(self.thread, action="erase", mode=mode)
        data.update(kw)
        return self.post(PHONE, self.phone, data, status)

    def storage(self):
        return self.post(PHONE, self.phone, dict(action="storage"))

    def timed_out(self, *, inherit=False, fail=True):
        fields = {"permission_mode": "inherit", "key_id": "ab" * 12} if inherit else {}
        msg = answer(**fields)
        self.post(AGENT, self.agent, msg)
        proof = {"permission_mode": "inherit", "proof": "cd" * 32} if inherit else {}
        request = dict(action="continue", id=uid(), text="Original question", **proof)
        self.post(respond(msg["id"]), self.phone, request)
        jid = request["id"]
        self.assertEqual(
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]["id"], jid
        )
        self.post(AGENT, self.agent, dict(action="receipt", id=jid, status="running"))
        if fail:
            self.post(
                AGENT,
                self.agent,
                dict(
                    action="receipt",
                    id=jid,
                    status="failed",
                    error="等待超过 10 分钟，请在原终端查看，任务可能仍在执行。",
                ),
            )
        return msg["id"], jid

    def test_recovery_legacy_timeout_uses_existing_grant_without_replay(self):
        parent, rid = self.timed_out(inherit=True)
        self.assertTrue(self.chat()["items"][0]["followup"]["recoverable"])
        self.post(AGENT, self.agent, answer(job_id=rid), 409)
        self.post(AGENT, self.agent, dict(action="receipt", id=rid, status="running"), 409)
        jid = self.request(kind="recover", recover_id=rid)
        self.request(kind="recover", recover_id=rid, status=409)
        self.assertIsNone(self.claim(self.pair(self.phone)))
        job = self.claim()
        self.assertEqual(
            (job["recover_id"], job["recover_parent"], job["permission_mode"], job["key_id"]),
            (rid, parent, "inherit", "ab" * 12),
        )
        self.assertNotIn("text", job)
        self.assertNotIn("proof", job)
        self.finish(jid, status=409)
        mid = uid()
        turn = dict(id=mid, recover_id=rid, created_at=self.clock, chunks=2)
        part = dict(action="history_part", id=jid, mid=mid, index=0, text="answer" * 980)
        self.post(AGENT, self.agent, part)
        self.batch(jid, status=409, turns=[turn])
        self.post(AGENT, self.agent, dict(part, index=1, text="second"))
        self.assertEqual(self.batch(jid, turns=[turn]), dict(ok=True, recovered_id=mid))
        self.assertEqual(self.state(jid)["recovered_id"], mid)
        self.batch(jid, status=404, turns=[turn])
        self.request(kind="recover", recover_id=rid, status=409)
        current, old = self.chat()["items"]
        self.assertEqual(old["followup"]["status"], "completed")
        self.assertIsNone(old["followup"]["error"])
        self.assertIsNone(old["followup"]["duration_seconds"])
        self.assertEqual(old["followup"]["result_id"], mid)
        self.assertEqual(current["parent_id"], parent)
        self.assertEqual(current["full_text"], part["text"] + "second")
        self.assertTrue(current["can_reply"])
        self.assertEqual(current["key_id"], "ab" * 12)
        self.assertEqual(current["delivery"], "silent")
        self.assertEqual(self.chat()["conversation"]["task"], "completed")
        claim = dict(action="claim", sessions=[SESSION])
        self.assertIsNone(self.post(AGENT, self.agent, claim)["job"])
        new = dict(
            action="continue",
            id=uid(),
            text="Next question",
            permission_mode="inherit",
            proof="ef" * 32,
        )
        self.post(respond(mid), self.phone, new)
        self.assertEqual(self.post(AGENT, self.agent, claim)["job"]["id"], new["id"])

    def test_desktop_continued_before_history_preserves_current_target_and_paging(self):
        with patch.object(self.package, "now", return_value=self.clock):
            parent, rid = self.timed_out()
            # A failed import followed by a new desktop Stop in the exact same second.
            first = self.new()
            self.post(
                AGENT,
                self.agent,
                dict(action="history_finish", id=first, status="failed", error="read"),
            )
            newer = answer()
            self.post(AGENT, self.agent, newer)
            self.request(kind="recover", recover_id=rid, status=409)
            turn = dict(
                id=uid(), created_at=self.clock, full_text="Recovered old result", past_reply_id=rid
            )
            for _ in range(2):
                jid = self.request()
                self.assertEqual(self.claim()["past_replies"], [rid])
                self.batch(jid, turns=[turn])
                self.finish(jid)
            new, old, original = self.chat()["items"]
            self.assertEqual(
                [item["id"] for item in (new, old, original)], [newer["id"], turn["id"], parent]
            )
            self.assertEqual(original["followup"]["history_result_id"], turn["id"])
            self.assertFalse(original["followup"]["recoverable"])
            self.assertFalse(old["can_reply"])
            self.assertTrue(new["can_reply"])
            self.assertEqual(self.chat()["conversation"]["task"], "completed")
            with patch.object(self.package, "CHAT_PAGE", 1):
                self.assertEqual(self.chat(before=newer["id"])["items"][0]["id"], turn["id"])
                self.assertEqual(self.chat(before=turn["id"])["items"][0]["id"], parent)
            self.erase("history")
            self.assertIsNone(self.chat()["items"][-1]["followup"]["history_result_id"])
            self.assertTrue(self.chat()["items"][0]["can_reply"])

    def test_read_only_association_expires_and_is_superseded_once(self):
        parent, rid = self.timed_out()
        turn = dict(self.turn, created_at=self.clock, past_reply_id=rid)
        jid = self.new()
        self.batch(jid, turns=[turn])
        self.finish(jid)
        self.assertEqual(self.chat()["conversation"]["task"], "stored")
        stored, original = self.chat()["items"]
        self.assertFalse(stored["can_reply"])
        self.assertTrue(original["followup"]["recoverable"])
        self.assertEqual(original["followup"]["history_result_id"], turn["id"])
        with patch.object(self.package, "now", return_value=self.clock + 86410):
            self.assertEqual(self.chat()["conversation"]["task"], "failed")
            self.assertIsNone(self.chat()["items"][0]["followup"]["history_result_id"])
        jid = self.new(kind="recover", recover_id=rid)
        turn.pop("past_reply_id")
        self.batch(jid, status=409, turns=[dict(turn, recover_id=rid, id=uid())])
        self.batch(jid, turns=[dict(turn, recover_id=rid)])
        current, old = self.chat()["items"]
        self.assertEqual(current["parent_id"], parent)
        self.assertTrue(current["can_reply"])
        self.assertIsNone(old["followup"]["history_result_id"])
        self.assertEqual(self.chat()["conversation"]["history_count"], 0)
        self.assertEqual(self.chat()["conversation"]["task"], "completed")

    def test_recovery_denies_mismatch_race_and_arbitrary_history_promotion(self):
        parent, rid = self.timed_out()
        self.request(kind="recover", recover_id=rid, session="x" * 32, status=409)
        self.request(kind="recover", recover_id=rid, prompts=True, status=422)
        self.request(kind="recover", recover_id=rid, limit=10, status=422)
        self.request(recover_id=rid, status=422)
        self.request(kind="recover", status=422)
        jid = self.new()
        self.batch(jid, status=409, turns=[dict(self.turn, recover_id=rid)])
        self.batch(jid, status=409, turns=[dict(self.turn, past_reply_id=uid())])
        self.batch(
            jid, status=422, turns=[dict(self.turn, past_reply_id=rid, desktop_prompt="shadow")]
        )
        self.finish(jid)
        jid = self.new(kind="recover", recover_id=rid)
        turn = dict(self.turn, recover_id=rid)
        for wrong in (
            [self.turn],
            [turn, turn],
            [dict(turn, desktop_prompt="shadow")],
            [dict(turn, id=parent)],
            [dict(turn, recover_id=uid())],
        ):
            self.batch(jid, status=409, turns=wrong)
        self.post(AGENT, self.agent, answer())
        self.batch(jid, status=409, turns=[turn])
        self.assertTrue(self.chat()["items"][0]["can_reply"])
        self.assertEqual(self.chat()["items"][1]["followup"]["status"], "failed")

    def test_recovery_rechecks_before_claim_and_after_revocation(self):
        _, rid = self.timed_out()
        jid = self.new(kind="recover", recover_id=rid)
        self.claim(grants=[])
        self.assertEqual(self.state(jid)["status"], "failed")
        self.batch(jid, status=404, turns=[dict(self.turn, recover_id=rid)])
        self.assertIsNone(self.claim())
        jid = self.request(kind="recover", recover_id=rid)
        self.post(AGENT, self.agent, answer())
        self.assertIsNone(self.claim())
        self.assertEqual(self.state(jid)["status"], "failed")

    def test_recovery_refuses_running_and_retries_without_requeueing(self):
        _, rid = self.timed_out(fail=False)
        self.request(kind="recover", recover_id=rid, status=409)
        self.post(AGENT, self.agent, dict(action="receipt", id=rid, status="failed"))
        first = self.new(kind="recover", recover_id=rid)
        self.post(
            AGENT,
            self.agent,
            dict(action="history_finish", id=first, status="failed", error="not_ready"),
        )
        self.assertIn("仍在运行", self.state(first)["error"])
        self.assertIsNone(
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        )
        jid = self.new(kind="recover", recover_id=rid)
        self.batch(jid, turns=[dict(self.turn, recover_id=rid)])
        self.assertEqual(self.state(jid)["status"], "completed")

    def test_failure_messages_only_use_known_codes(self):
        self.discover()
        for reason, expected in (
            ("not_found", "找不到原对话"),
            ("changed", "标识或目录"),
            ("oversize", "32 MiB"),
            ("upload", "云端未确认"),
            ("private: /home/account/private", "电脑未能完成"),
            (None, "电脑未能完成"),
        ):
            jid = self.new()
            self.post(
                AGENT,
                self.agent,
                dict(action="history_finish", id=jid, status="failed", error=reason),
            )
            result = self.state(jid)
            self.assertEqual(result["status"], "failed")
            self.assertIn(expected, result["error"])
            self.assertNotIn("private", str(result))
            self.assertEqual(result.get("reselect", False), reason in ("not_found", "changed"))

    def test_discovery_labels_are_opt_in_and_short_lived(self):
        self.assertIs(self.catalog()["history_titles"], True)
        self.request(status=422, titles=True)
        self.request(True, status=422, titles=1)
        self.request(True, status=409, prompts=True)
        named = dict(
            id=uid(), session=SESSION, updated=2, title=" 计划\n\tA\x00 ", preview="secret"
        )
        other = dict(id=uid(), session="b" * 32, updated=1, title="\u202e ", preview="旧\t问题 ")
        account = self.info(self.phone)["uid"]
        for titles, prompts in ((False, False), (True, False), (True, True)):
            jid = self.new(True, titles=titles, prompts=prompts)
            self.batch(jid, status=422, entries=[dict(other, preview="x" * 49)])
            self.batch(jid, status=422, entries=[dict(named, title="x" * 49)])
            self.batch(
                jid, entries=[dict(named, title=None), named, other, dict(named, title=None)]
            )
            self.assertNotIn("entries", self.state(jid))
            self.finish(jid)
            self.state(jid, self.owner, 404)
            result = self.state(jid)
            self.assertEqual(result["count"], 2)
            first, second = result["entries"]
            self.assertEqual(first["title"], "计划 A" if titles else "对话 aaaaaa")
            self.assertNotIn("preview", first)
            self.assertEqual(second["title"], "对话 bbbbbb")
            self.assertEqual(second.get("preview"), "旧 问题" if prompts else None)
            with self.package.connect(uid=account) as db:
                rows = db.execute(
                    "SELECT title,preview FROM an_history_entries WHERE uid=? AND job=? ORDER BY updated DESC",
                    (account, jid),
                ).fetchall()
                self.assertEqual(tuple(rows[0]), ("计划 A" if titles else None, None))
                self.assertEqual(tuple(rows[1]), (None, "旧 问题" if prompts else None))
        self.assertFalse(self.catalog()["catalog"])
        sync = self.new()
        self.batch(sync, turns=[self.turn])
        self.finish(sync)
        self.assertNotIn("计划 A", str(self.catalog()))
        self.assertNotIn("旧 问题", str(self.catalog()))
        with self.package.connect(True, uid=account) as db:
            self.package.prune_history(db, account, self.clock + 3700)
            self.assertIsNone(
                db.execute("SELECT 1 FROM an_history_entries WHERE uid=?", (account,)).fetchone()
            )
        self.state(jid, status=404)

    def test_preview_requires_current_input_grant(self):
        msg = answer()
        self.post(AGENT, self.agent, msg)
        self.claim(grants=[dict(project="Study", prompts=False)])
        self.request(True, status=409, titles=True, prompts=True)
        self.claim()
        jid = self.new(True, titles=True, prompts=True)
        self.batch(jid, entries=[dict(id=uid(), session=SESSION, updated=1, preview="private")])
        self.finish(jid)
        self.assertIn("private", str(self.state(jid)))
        running = self.new(True, titles=True, prompts=True)
        self.post(PHONE, self.phone, dict(action="organize", id=msg["id"], prompt_sync=False))
        self.assertNotIn("private", str(self.state(jid)))
        self.assertEqual(self.state(running)["status"], "failed")
        self.request(True, status=409, titles=True, prompts=True)
        self.finish(self.new(True, titles=True))

    def test_discovery_migration_preserves_old_requests_and_inserts(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE an_history_jobs(uid,id,device,origin,status,stamp);
                CREATE TABLE an_history_entries(uid,job,id,session,updated);
                INSERT INTO an_history_jobs VALUES('u','j','d','o','queued',1);
                INSERT INTO an_history_entries VALUES('u','j','e','s',1);
            """)
            self.package.setup(db)
            self.package.setup(db)
            db.execute("INSERT INTO an_history_jobs(uid,id) VALUES('u','older')")
            db.execute("INSERT INTO an_history_entries(uid,job) VALUES('u','older')")
            self.assertEqual(
                db.execute("SELECT titles FROM an_history_jobs").fetchall(), [(0,), (0,)]
            )
            self.assertEqual(
                db.execute("SELECT title,preview FROM an_history_entries").fetchall(),
                [(None, None)] * 2,
            )

    def test_authorized_discovery_sync_clear_and_explicit_restore(self):
        self.request(status=404)
        self.discover()
        self.assertFalse(self.catalog()["catalog"])
        jid = self.new(prompts=True)
        self.batch(jid, turns=[dict(self.turn, desktop_prompt="旧问题")])
        self.finish(jid)
        self.assertEqual(self.state(jid)["status"], "completed")
        self.assertFalse(self.inbox(self.phone))
        (row,) = self.catalog()["catalog"]
        self.assertTrue(row["stub"])
        self.assertEqual(row["count"], 1)
        self.assertEqual(row["history_count"], 1)
        self.assertNotIn("旧问题", str(row))
        self.assertNotIn("历史文本", str(row))
        self.post(PHONE, self.phone, dict(action="organize", id=row["id"], title="Important"))
        self.post(PHONE, self.phone, dict(action="organize", id=row["id"], pinned=True))
        self.assertEqual(self.storage()["bytes"], len("旧问题历史文本".encode()))
        (item,) = self.chat()["items"]
        self.assertTrue(item["history"])
        self.assertFalse(item["can_reply"])
        self.assertTrue(item["read"])
        self.assertEqual(item["desktop_prompt"], "旧问题")
        self.get(code=404, id=self.turn["id"])
        self.post(
            respond(item["id"]), self.phone, dict(action="continue", id=uid(), text="test"), 404
        )
        self.erase("forget", 409)
        self.assertEqual(self.erase()["count"], 1)
        self.assertEqual(self.storage()["bytes"], 0)
        self.assertFalse(self.chat()["items"])
        (empty,) = self.catalog()["catalog"]
        self.assertEqual(empty["title"], "Important")
        self.assertTrue(empty["pinned"])
        self.assertEqual(empty["id"], row["id"])
        self.assertIsNone(self.claim())
        self.assertFalse(self.chat()["items"])
        jid = self.new()
        self.batch(jid, turns=[self.turn])
        self.finish(jid)
        self.assertIsNone(self.chat()["items"][0]["desktop_prompt"])
        self.assertEqual(self.erase("history")["count"], 1)
        self.erase("forget")
        self.assertFalse(self.catalog()["catalog"])
        self.assertFalse(self.push.called)

    def test_old_time_new_ttl_and_repeated_pagination(self):
        msg = answer()
        self.post(AGENT, self.agent, msg)
        turns = [dict(self.turn, id=uid(), full_text=f"old-{i}") for i in range(44)]

        def sync():
            jid = self.new(limit=0)
            self.batch(jid, turns=turns[:22])
            self.batch(jid, turns=turns[22:])
            self.finish(jid)

        sync()
        self.assertEqual(self.chat()["conversation"]["count"], 45)
        self.assertTrue(self.chat()["items"][0]["can_reply"])
        self.assertEqual(self.erase("selected", ids=[turns[0]["id"], turns[1]["id"]])["count"], 2)
        sync()
        page = self.chat()
        seen = []
        while True:
            seen.extend(item["id"] for item in page["items"])
            if not page["has_more"]:
                break
            page = self.chat(before=seen[-1])
        self.assertEqual(seen, [msg["id"], *(turn["id"] for turn in turns)])
        self.assertEqual(len(self.chat()["items"]), 20)
        revision = self.chat()["history_revision"]
        with patch.object(self.package, "now", return_value=self.clock + 86420):
            self.assertEqual([r["id"] for r in self.chat()["items"]], [msg["id"]])
            self.assertEqual(self.storage()["history_bytes"], 0)
            self.assertNotEqual(self.chat()["history_revision"], revision)
            self.chat(before=turns[0]["id"], code=404)

    def test_live_overlap_and_deletion_cannot_reactivate_reply(self):
        old = answer()
        latest = answer()
        for msg in (old, latest):
            self.post(AGENT, self.agent, msg)
        jid = self.new(prompts=True)
        self.batch(jid, turns=[dict(self.turn, id=old["id"], desktop_prompt="older")])
        self.finish(jid)
        page = self.chat()
        self.assertEqual(page["conversation"]["count"], 2)
        self.assertEqual(page["items"][1]["desktop_prompt"], "older")
        self.assertEqual(page["items"][1]["full_text"], old["full_text"])
        self.erase("history")
        self.assertIsNone(self.chat()["items"][1]["desktop_prompt"])
        self.erase("selected", 404, ids=[latest["id"], uid()])
        self.assertTrue(self.chat()["items"][0]["can_reply"])
        self.erase("selected", ids=[latest["id"]])
        self.assertFalse(self.chat()["items"][0]["can_reply"])
        result = self.post(AGENT, self.agent, latest)
        self.assertEqual(result["delivery"], "off")
        self.assertEqual(len(self.chat()["items"]), 1)
        self.erase()
        self.assertEqual(self.catalog()["catalog"][0]["count"], 0)
        self.assertFalse(self.inbox(self.phone))
        self.post(AGENT, self.agent, answer())
        self.assertTrue(self.chat()["items"][0]["can_reply"])

    def test_roles_bounds_pauses_and_terminal_writes(self):
        msg = answer()
        self.post(AGENT, self.agent, msg)
        self.request(status=422, limit=11)
        self.request(status=422, from_ts=10, to_ts=9)
        jid = self.new(from_ts=8, to_ts=16)
        self.erase("all", 409)
        self.request(status=409)
        self.batch(jid, status=409, turns=[self.turn])
        self.batch(jid, status=409, turns=[dict(self.turn, created_at=8, desktop_prompt="no")])
        self.batch(jid, status=422, turns=[dict(self.turn, created_at=8, can_reply=True)])
        self.batch(jid, status=409, turns=[dict(self.turn, created_at=16)])
        self.batch(jid, turns=[dict(self.turn, created_at=8)])
        self.finish(jid)
        self.batch(jid, status=404, turns=[self.turn])
        self.assertEqual(self.state(jid)["count"], 1)
        self.assertEqual(self.storage()["history_bytes"], len("历史文本".encode()))
        jid = self.new(prompts=True)
        self.post(PHONE, self.phone, dict(action="organize", id=msg["id"], prompt_sync=False))
        self.assertEqual(self.state(jid)["status"], "failed")
        self.batch(jid, status=404, turns=[self.turn])
        self.assertFalse(self.catalog()["history_projects"][0]["prompts"])
        self.request(status=409, prompts=True)
        only = self.new()
        self.finish(only)
        queued = self.request()
        self.assertIsNone(self.claim(grants=[]))
        self.assertEqual(self.state(queued)["status"], "failed")
        self.assertFalse(self.catalog()["history_projects"])

    def test_job_and_device_isolation(self):
        other = self.pair(self.phone)
        jid = self.request(True)
        self.assertIsNone(self.claim(other))
        self.assertEqual(self.claim()["id"], jid)
        self.batch(jid, other, 404, entries=[dict(id=uid(), session=SESSION, updated=1)])
        self.batch(jid, self.original, 404, entries=[dict(id=uid(), session=SESSION, updated=1)])
        self.state(jid, self.owner, 404)
        self.batch(jid, status=409, turns=[self.turn])
        self.finish(jid)
        self.post(AGENT, self.agent, answer())
        self.post(AGENT, other, answer())
        self.assertEqual(len(self.catalog()["catalog"]), 2)
        self.erase()
        self.assertEqual(len(self.inbox(self.phone)), 1)
        self.assertNotEqual(self.inbox(self.phone)[0]["device"], self.scope["device"])
        self.assertFalse(self.catalog(self.owner)["history_projects"])
        jid = self.new()
        self.post(PHONE, self.phone, dict(action="revoke", id=self.scope["device"]))
        self.assertEqual(self.state(jid)["status"], "failed")
        self.finish(jid, self.agent, 401)

    def test_long_parts_and_deadline(self):
        self.discover()
        jid = self.new()
        part = dict(
            action="history_part", id=jid, mid=self.turn["id"], index=0, text="long-" * 1000
        )
        self.post(AGENT, self.agent, part)
        self.post(AGENT, self.agent, dict(part, text="different"), 409)
        payload = dict(id=self.turn["id"], created_at=1000, chunks=2)
        self.batch(jid, status=409, turns=[payload])
        self.post(AGENT, self.agent, dict(part, index=1, text="end"))
        self.batch(jid, turns=[payload])
        self.finish(jid)
        self.assertEqual(self.chat()["items"][0]["full_text"], part["text"] + "end")
        queued = self.request()
        with patch.object(self.package, "now", return_value=self.clock + 930):
            self.assertEqual(self.state(queued)["status"], "expired")
            self.assertIsNone(self.claim())
        running = self.new()
        with patch.object(self.package, "now", return_value=self.clock + 330):
            self.assertEqual(self.state(running)["status"], "expired")
            self.finish(running, status=404)

    def test_separate_prompt_expiry_on_answers_only_refresh(self):
        self.discover()
        jid = self.new(prompts=True)
        self.batch(jid, turns=[dict(self.turn, desktop_prompt="do not extend")])
        self.finish(jid)
        with patch.object(self.package, "now", return_value=self.clock + 3600):
            jid = self.new()
            self.batch(jid, turns=[self.turn])
            self.finish(jid)
            previous = self.chat()
            self.assertEqual(previous["items"][0]["desktop_prompt"], "do not extend")
        with patch.object(self.package, "now", return_value=self.clock + 86410):
            current = self.chat()
            self.assertNotEqual(previous["history_revision"], current["history_revision"])
            self.assertEqual(current["items"][0]["full_text"], "历史文本")
            self.assertIsNone(current["items"][0]["desktop_prompt"])
            self.assertEqual(self.storage()["bytes"], len("历史文本".encode()))

    def test_grant_rotation_and_stale_confirmation(self):
        self.post(AGENT, self.agent, answer())
        self.assertIsNone(
            self.claim(grants=[dict(project="Study", prompts=True, generation="a" * 32)])
        )
        jid = self.request(prompts=True)
        self.assertIsNone(
            self.claim(grants=[dict(project="Study", prompts=True, generation="b" * 32)])
        )
        self.assertEqual(self.state(jid)["status"], "failed")
        revision = self.storage()["rows"][0]["erase_revision"]
        self.post(AGENT, self.agent, answer())
        self.erase(status=409, revision=revision)
        prior = self.storage()["rows"][0]
        self.assertEqual(prior["count"], 2)
        self.post(PHONE, self.phone, dict(action="mark", id=prior["id"], read=True))
        self.erase(revision=prior["erase_revision"])
        self.assertFalse(self.chat()["items"])

    def test_pending_reply_and_result_removal(self):
        msg = answer()
        self.post(AGENT, self.agent, msg)
        job = dict(action="continue", id=uid(), text="an old question")
        self.post(respond(msg["id"]), self.phone, job)
        self.erase(status=409)
        self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))
        self.erase(status=409)
        result = answer(job_id=job["id"])
        self.post(AGENT, self.agent, result)
        self.assertEqual(self.chat()["items"][1]["followup"]["text"], job["text"])
        self.erase("selected", ids=[result["id"]])
        (previous,) = self.chat()["items"]
        self.assertIsNone(previous["followup"])
        self.assertFalse(previous["can_reply"])
        self.post(respond(msg["id"]), self.phone, dict(job, id=uid()), 409)

    def test_original_sender_source_isolation(self):
        self.claim(self.original, "Home")
        self.claim(self.original, "Lab")
        self.phone = self.owner
        self.scope = dict(device="owner", source="Home", project="Study")
        self.thread = dict(self.scope, session=SESSION)
        for name in ("Home", "Lab"):
            self.post(AGENT, self.original, answer(source=name))
        foreign = message("stop", source="Lab")
        self.post(AGENT, self.original, foreign)
        jid = self.request()
        self.assertIsNone(self.claim(self.original, "Lab"))
        self.assertEqual(self.claim(self.original, "Home")["id"], jid)
        self.batch(jid, self.original, 409, turns=[dict(self.turn, id=foreign["id"])])
        self.batch(jid, self.original, turns=[self.turn])
        self.finish(jid, self.original)
        self.assertEqual(len(self.chat()["items"]), 2)
        self.erase("all")
        self.assertFalse(self.chat()["items"])
        other = self.get(chat=1, **dict(self.thread, source="Lab"))
        self.assertEqual(len(other["items"]), 1)
        self.assertEqual(other["items"][0]["source"], "Lab")

    def test_different_device_cannot_replace_a_cached_turn(self):
        self.discover()
        jid = self.new()
        self.batch(jid, turns=[self.turn])
        self.finish(jid)
        msg = answer(id=self.turn["id"])
        self.post(AGENT, self.pair(self.phone), msg, 409)
        self.post(AGENT, self.agent, dict(msg, session="z" * 32), 409)
        self.assertEqual(self.chat()["items"][0]["full_text"], "历史文本")
        self.post(AGENT, self.agent, msg)
        (current,) = self.chat()["items"]
        self.assertTrue(current["can_reply"])
        self.assertEqual(current["full_text"], msg["full_text"])

    def test_mixed_batch_before_and_after_reauthorization(self):
        plain = message("stop")
        old = answer(
            session="b" * 32, full_text="old copy", desktop_prompt="old input", prompt_allowed=True
        )
        current = answer(permission_mode="inherit", key_id="c" * 24)
        for msg in (plain, old, current):
            self.post(AGENT, self.agent, msg)
        old_thread = dict(self.thread, session=old["session"])
        turns = [
            dict(self.turn, id=m["id"], full_text=m["title"] + str(i))
            for i, m in enumerate((current, old, plain))
        ]

        def sync():
            jid = self.new()
            self.batch(jid, turns=turns)
            self.finish(jid)
            page = self.chat()
            self.assertEqual(page["conversation"]["count"], 3)
            native, prior, notice = page["items"]
            self.assertEqual(native["id"], current["id"])
            self.assertTrue(native["can_reply"])
            self.assertEqual(native["permission_mode"], "inherit")
            for item, turn in zip((prior, notice), turns[1:], strict=True):
                self.assertNotEqual(item["id"], turn["id"])
                self.assertEqual(item["full_text"], turn["full_text"])
                self.assertIsNone(item["desktop_prompt"])
                self.assertTrue(item["history"])
                self.assertFalse(item["can_reply"])
                self.assertEqual(item["permission_mode"], "readonly")
            return prior["id"], notice["id"]

        ids = sync()
        self.assertEqual(sync(), ids)
        (original,) = self.get(chat=1, **old_thread)["items"]
        self.assertEqual(original["id"], old["id"])
        self.assertEqual(original["full_text"], "old copy")
        self.assertEqual(original["desktop_prompt"], "old input")
        self.post(PHONE, self.phone, dict(old_thread, action="erase", mode="all"))
        self.assertEqual(sync(), ids)
        self.assertEqual(self.post(AGENT, self.agent, old)["delivery"], "off")
        self.assertEqual(self.erase("selected", ids=[ids[0]])["count"], 1)
        self.assertEqual(len(self.chat()["items"]), 2)
        self.assertTrue(self.chat()["items"][0]["can_reply"])

    def test_previous_history_grant_is_separate_after_clear(self):
        original = self.thread.copy()
        self.discover()
        jid = self.new(prompts=True)
        self.batch(jid, turns=[dict(self.turn, desktop_prompt="prior prompt")])
        self.finish(jid)
        self.thread["session"] = "b" * 32
        self.post(AGENT, self.agent, answer(session=self.thread["session"]))

        def sync():
            jid = self.new()
            self.batch(jid, turns=[dict(self.turn, full_text="fresh")])
            self.finish(jid)
            _, item = self.chat()["items"]
            self.assertEqual(item["full_text"], "fresh")
            self.assertIsNone(item["desktop_prompt"])
            self.assertNotEqual(item["id"], self.turn["id"])
            return item["id"]

        alias = sync()
        (prior,) = self.get(chat=1, **original)["items"]
        self.assertEqual(prior["desktop_prompt"], "prior prompt")
        self.post(PHONE, self.phone, dict(original, action="erase", mode="history"))
        self.assertEqual(sync(), alias)

    def test_overlap_cannot_alias_another_device_or_unrelated_event(self):
        self.post(AGENT, self.agent, answer())
        other = answer(session="c" * 32)
        self.post(AGENT, self.pair(self.phone), other)
        unrelated = message("permission")
        self.post(AGENT, self.agent, unrelated)
        jid = self.new()
        for msg in (other, unrelated):
            self.batch(jid, status=409, turns=[self.turn, dict(self.turn, id=msg["id"])])
        self.assertEqual(self.state(jid)["count"], 0)
        self.assertEqual(len(self.chat()["items"]), 1)
        self.finish(jid)

    def test_expired_notice_and_delayed_live_stop_respect_alias_deletion(self):
        mids = [uid(), uid()]
        for i, mid in enumerate(mids):
            # Unscoped notifications inside one minute are combined.
            stamp = self.clock - 7 * 86400 + 120 + 65 * i
            with patch.object(self.package, "now", return_value=stamp):
                self.post(AGENT, self.agent, message("stop", id=mid))
        self.post(AGENT, self.agent, answer())

        def sync():
            jid = self.new()
            self.batch(jid, turns=[dict(self.turn, id=mid) for mid in mids])
            self.finish(jid)
            _, first, second = self.chat()["items"]
            return first["id"], second["id"]

        ids = sync()
        self.assertTrue(set(ids).isdisjoint(mids))
        account = self.info(self.phone)["uid"]
        with self.package.connect(True, uid=account) as db:
            self.package.cleanup(db, self.clock + 240, account)
        self.assertEqual(sync(), ids)
        self.erase("selected", ids=[ids[0]])
        self.assertEqual(self.post(AGENT, self.agent, answer(id=mids[0]))["delivery"], "off")
        self.post(AGENT, self.agent, answer(id=mids[1]))
        page = self.chat()
        self.assertEqual(page["conversation"]["history_count"], 0)
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["items"][0]["id"], mids[1])

    def test_normal_expiry_cannot_mask_fresh_import_while_cleanup_pending(self):
        msg = answer(id=self.turn["id"])
        self.post(AGENT, self.agent, msg)
        self.discover()
        with patch.object(self.package, "now", return_value=self.clock + 8 * 86400):
            self.discover()
            jid = self.new()
            self.batch(jid, turns=[self.turn])
            self.finish(jid)
            self.assertEqual(self.chat()["items"][0]["full_text"], "历史文本")

    def test_failed_recovery_needs_explicit_terminal_evidence_before_next_message(self):
        parent, rid = self.timed_out(inherit=True)
        next_request = dict(
            action="continue",
            id=uid(),
            text="A new question",
            continue_after=rid,
            permission_mode="inherit",
            proof="ea" * 32,
        )
        route = respond(parent)
        self.post(route, self.phone, next_request, 409)
        jid = self.new(kind="recover", recover_id=rid)
        finish = dict(action="history_finish", id=jid, status="failed", error="not_completed")
        self.post(AGENT, self.agent, finish)
        self.assertFalse(self.chat()["items"][0]["followup"].get("can_continue"))
        self.post(route, self.phone, next_request, 409)
        jid = self.new(kind="recover", recover_id=rid)
        self.post(AGENT, self.agent, dict(finish, id=jid, terminal=True, error="not_ready"), 422)
        self.post(AGENT, self.agent, dict(finish, id=jid, terminal=True))
        self.assertTrue(self.state(jid)["can_continue"])
        self.assertTrue(self.chat()["items"][0]["followup"]["can_continue"])
        self.post(route, self.phone, dict(next_request, proof="cd" * 32), 409)
        self.post(route, self.phone, next_request)
        self.post(route, self.phone, next_request)
        self.post(route, self.phone, dict(next_request, id=uid()), 409)
        step = self.chat()["items"][0]["followup"]
        self.assertEqual(step["previous"][0]["id"], rid)
        self.assertNotIn("phone", step["previous"][0])
        self.assertNotIn("proof", step["previous"][0])
        job = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertEqual(
            (job["after_turn"], job["continue_after"], job["text"]),
            (rid, rid, next_request["text"]),
        )
        self.post(
            AGENT,
            self.agent,
            dict(action="receipt", id=job["id"], status="failed", not_submitted=True),
        )
        self.post(
            route,
            self.phone,
            dict(next_request, id=uid(), continue_after=job["id"], proof="bc" * 32),
        )
        job2 = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertEqual(job2["after_turn"], rid)
        self.post(AGENT, self.agent, answer(job_id=rid), 409)
        self.assertFalse(self.state(jid).get("can_continue"))

    def imported(self, *, latest=None):
        self.discover()
        sync = self.new()
        self.batch(sync, turns=[latest or self.turn])
        self.finish(sync)
        return self.chat()["items"][0]["id"]

    def connect_job(self, mid):
        jid = self.request(kind="connect", latest_id=mid)
        self.request(kind="connect", latest_id=mid, status=409)
        self.assertEqual(
            self.claim(),
            dict(
                id=jid,
                project="Study",
                session=SESSION,
                kind="connect",
                prompts=False,
                latest_id=mid,
            ),
        )
        return dict(
            action="history_connect",
            source="Lab",
            id=jid,
            latest_id=self.turn["id"],
            permission_mode="readonly",
        )

    def test_connection_is_a_separate_silent_parent_for_one_chat(self):
        self.assertTrue(self.catalog()["history_connect"])
        old = self.imported()
        req = self.connect_job(old)
        self.finish(req["id"], status=409)
        self.batch(req["id"], turns=[self.turn], status=409)
        self.post(AGENT, self.agent, dict(req, permission_mode="inherit"), 422)
        req.update(permission_mode="inherit", key_id="ab" * 12)
        self.assertEqual(self.post(AGENT, self.agent, req)["connected_id"], req["id"])
        self.assertEqual(self.state(req["id"])["status"], "completed")
        self.post(AGENT, self.agent, req, 404)
        self.request(kind="connect", latest_id=old, status=409)
        row = self.catalog()["catalog"][0]
        self.assertEqual(row["count"], 1)
        self.assertEqual(row["unread"], 0)
        self.assertEqual(row["title"], "对话 " + SESSION[-6:])
        parent, history = self.chat()["items"]
        self.assertTrue(parent["connected"] and parent["can_reply"])
        self.assertEqual(parent["permission_mode"], "inherit")
        self.assertEqual(parent["delivery"], "silent")
        self.assertTrue(history["history"])
        self.assertFalse(history["can_reply"])
        self.assertNotIn(self.turn["full_text"], str(parent))
        self.assertIsNone(
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        )
        stale = self.post(AGENT, self.agent, answer(id=old))
        self.assertTrue(stale["stale"])
        prompt = dict(action="continue", id=uid(), text="新的追问")
        self.post(respond(old), self.phone, prompt, 404)
        self.post(respond(parent["id"]), self.phone, prompt, 409)
        self.post(
            respond(parent["id"]),
            self.phone,
            dict(prompt, permission_mode="inherit", proof="ab" * 32),
        )
        follow = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertEqual((follow["id"], follow["parent_id"]), (prompt["id"], parent["id"]))

    def test_connection_scope_alias_latest_and_lost_decision(self):
        self.post(AGENT, self.agent, message("stop", id=self.turn["id"]))
        mid = self.imported()
        self.assertNotEqual(mid, self.turn["id"])
        self.request(kind="connect", status=422)
        for extra in (
            dict(limit=10),
            dict(prompts=True),
            dict(permission_mode="inherit"),
            dict(titles=True),
        ):
            self.request(kind="connect", latest_id=mid, status=422, **extra)
        self.request(kind="connect", latest_id=uid(), status=409)
        req = self.connect_job(mid)
        self.post(AGENT, self.pair(self.phone), req, 404)
        self.post(PHONE, self.phone, req, 422)
        self.post(AGENT, self.agent, dict(req, latest_id=uid()))
        self.assertEqual(self.state(req["id"])["status"], "failed")
        self.assertFalse(self.chat()["items"][0]["can_reply"])
        req = self.connect_job(mid)
        probe = dict(action="history_connect_status", source="Lab", id=req["id"])
        self.assertIsNone(self.post(AGENT, self.agent, probe)["connected_id"])
        self.post(AGENT, self.agent, req, 404)
        req = self.connect_job(mid)
        probe.update(id=req["id"])
        self.post(AGENT, self.agent, req)
        self.assertEqual(self.post(AGENT, self.agent, probe)["connected_id"], req["id"])
        self.assertIsNone(self.post(AGENT, self.original, probe)["connected_id"])
        self.post(AGENT, self.agent, answer())
        self.assertIsNone(self.post(AGENT, self.agent, probe)["connected_id"])

    def test_connection_rechecks_revocation_and_new_stop(self):
        mid = self.imported()
        req = self.connect_job(mid)
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.post(AGENT, self.agent, req, 404)
        self.request(kind="connect", latest_id=mid, status=409)
        self.post(PHONE, self.phone, dict(action="mobile", reply=True, revision=1))
        req = self.connect_job(mid)
        message_new = answer()
        self.post(AGENT, self.agent, message_new)
        self.post(AGENT, self.agent, req, 409)
        self.assertEqual(self.chat()["items"][0]["id"], message_new["id"])

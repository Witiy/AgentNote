"""HTTP/SQLite regression coverage for verified live desktop conversations."""

from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, respond, uid

LINK = dict(permission_mode="inherit", key_id=KEY_ID, steerable=True)


class DesktopLiveServer(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.clock = self.package.now()
        self.turn = uid()
        self.task = dict(kind="desktop", project="Study", session=SESSION, id=self.turn)
        self.hook = dict(
            action="activity",
            project="Study",
            source="Lab",
            session=SESSION,
            id=self.turn,
            state="running",
            prompt_allowed=False,
        )
        self.poll = dict(
            action="history_claim", source="Lab", projects=[dict(project="Study", prompts=True)]
        )
        self.assertIsNone(self.send(self.poll)["job"])
        device = self.get(catalog=1)["history_projects"][0]["device"]
        self.chat = dict(source="Lab", device=device, project="Study", session=SESSION)
        self.claim = dict(action="claim", source="Lab", sessions=[SESSION], running_id=self.turn)
        self.steer = dict(
            action="steer",
            id=uid(),
            running_id=self.turn,
            text="请补充例子",
            permission_mode="inherit",
            proof=PROOF,
        )

    def send(self, data, status=200, token=None):
        return self.post(AGENT, token or self.agent, data, status)

    def get(self, **params):
        return self.c.get(INBOX, headers=self.phone, params=params).raise_for_status().json()

    def detail(self):
        return self.get(chat=1, **self.chat)

    def live(self):
        return self.detail()["conversation"]["desktop_live"]

    def beat(self, **kw):
        return self.send(
            dict(action="heartbeat", source="Lab", tasks=[dict(self.task, desktop_link=LINK) | kw])
        )

    def append(self, status=200, **kw):
        return self.post(respond(self.turn), self.phone, dict(self.steer, **kw), status)

    def valid(self, jid):
        return self.send(dict(action="policy", source="Lab", project="Study", job_id=jid))[
            "job_valid"
        ]

    def request(self, kind, status=200, **kw):
        params = dict(self.chat, action="history_request", kind=kind, **kw)
        if kind == "discover":
            del params["session"]
        return self.post(PHONE, self.phone, params, status).get("id")

    def import_turn(self, previous_age):
        self.previous = uid()
        for kind, payload in [
            ("discover", dict(entries=[dict(id=uid(), session=SESSION, updated=self.clock)])),
            (
                "sync",
                dict(
                    turns=[
                        dict(
                            id=self.previous,
                            created_at=self.clock - previous_age,
                            full_text="历史回答",
                        )
                    ]
                ),
            ),
        ]:
            jid = self.request(kind)
            self.assertEqual(self.send(self.poll)["job"]["id"], jid)
            self.send(dict(action="history_batch", id=jid, **payload))
            self.send(dict(action="history_finish", id=jid, status="completed"))
        self.latest = self.detail()["items"][0]["id"]

    def connection(self, *, modern=True, previous_age=120):
        self.import_turn(previous_age)
        jid = self.request("connect", latest_id=self.latest, live=True)
        claimed = self.send(dict(self.poll, live=True) if modern else self.poll)["job"]
        self.assertEqual(claimed["id"], jid)
        if modern:
            self.assertIs(claimed["live"], True)
        else:
            self.assertNotIn("live", claimed)
        self.status = dict(action="history_status", id=jid)
        self.receipt = dict(action="history_connect_status", source="Lab", id=jid)
        return dict(
            action="history_connect",
            id=jid,
            source="Lab",
            latest_id=self.previous,
            live_id=self.turn,
            state="running",
            started_at=self.clock - 30,
            **LINK,
        )

    def test_watch_then_append_then_real_stop_and_phone_continue(self):
        body = self.connection()
        result = dict(ok=True, live_id=self.turn)
        self.assertEqual(self.send(body), result)
        self.assertEqual(self.send(body), result)
        self.send(dict(body, live_id=uid()), 409)
        self.assertEqual(self.send(self.receipt)["live_id"], self.turn)
        self.assertTrue(self.post(PHONE, self.phone, self.status)["watching"])
        index = self.get(catalog=1)
        self.assertIs(index["desktop_live"], True)
        self.assertEqual(index["catalog"][0]["task"], "running")
        self.assertNotIn("desktop_live", index["catalog"][0])
        self.assertNotIn(KEY_ID, str(index["catalog"]))
        self.assertEqual(self.get()["items"], [])
        self.assertEqual(self.live(), dict(id=self.turn, steers=[], **LINK))
        self.assertEqual(len(self.detail()["items"]), 1)
        self.assertTrue(self.detail()["items"][0]["history"])
        self.post(
            respond(self.turn), self.phone, dict(action="continue", id=uid(), text="无绑定"), 404
        )
        self.assertEqual(self.append()["status"], "queued")
        self.assertEqual(self.append()["status"], "queued")
        self.append(409, text="更改")
        self.assertIsNone(self.send(dict(action="claim", sessions=[SESSION]))["job"])
        self.assertEqual(self.beat()["desktop_pending"], [self.turn])
        progress = [dict(kind="commentary", text="正在核对样本")]
        posted = self.send(
            dict(
                action="heartbeat",
                source="Lab",
                progress_only=True,
                tasks=[dict(self.task, progress=progress)],
            )
        )
        self.assertEqual(posted["desktop_pending"], [self.turn])
        self.assertEqual(self.detail()["pending_progress"][0]["text"], progress[0]["text"])
        job = self.send(self.claim)["job"]
        self.assertEqual(job["id"], self.steer["id"])
        self.assertEqual(job["parent_id"], self.turn)
        self.assertEqual(job["running_id"], self.turn)
        self.assertEqual(job["proof"], PROOF)
        self.assertTrue(self.valid(job["id"]))
        self.assertIsNone(self.send(self.claim)["job"])
        self.assertNotIn("desktop_pending", self.beat())
        self.send(dict(action="receipt", id=job["id"], status="completed"))
        self.assertFalse(self.valid(job["id"]))
        self.assertEqual(self.live()["steers"][0]["status"], "completed")
        self.assertNotIn(PROOF, str(self.detail()))
        self.append(id=uid(), text="未领取的补充")
        self.send(answer(id=self.turn, permission_mode="inherit", key_id=KEY_ID))
        detail = self.detail()
        self.assertNotIn("desktop_live", detail["conversation"])
        self.assertNotIn("live_id", self.send(self.receipt))
        stop = detail["items"][0]
        self.assertTrue(stop["can_reply"])
        self.assertEqual(stop["id"], self.turn)
        self.assertEqual([r["status"] for r in stop["desktop_steers"]], ["completed", "failed"])
        self.assertNotIn("desktop_steers", self.get()["items"][0])
        follow = dict(
            action="continue", id=uid(), text="下一轮", permission_mode="inherit", proof=PROOF
        )
        self.post(respond(self.turn), self.phone, follow)
        self.assertEqual(
            self.send(dict(action="claim", sessions=[SESSION]))["job"]["id"], follow["id"]
        )
        self.assertEqual(self.detail()["items"][0]["followup"]["steers"], [])

    def test_long_turn_uses_observation_for_freshness_and_keeps_actual_start(self):
        body = self.connection(previous_age=9 * 86400)
        self.send(dict(body, started_at=self.clock - 8 * 86400), 409)
        started = self.clock - 2 * 86400
        self.send(dict(body, started_at=started))
        row = self.detail()["conversation"]
        self.assertEqual(row["started_at"], started)
        self.assertEqual(row["task"], "running")
        self.assertTrue(self.live()["steerable"])
        self.send(answer(id=self.turn))
        self.assertGreaterEqual(self.detail()["items"][0]["duration_seconds"], 2 * 86400)

    def test_hook_can_win_race_preserving_prompt_and_progress(self):
        body = self.connection()
        self.send(dict(self.hook, prompt_allowed=True, desktop_prompt="原始输入"))
        self.beat(progress=[dict(kind="commentary", text="核对数据")])
        self.send(dict(body, live_id=uid()), 409)
        self.send(body)
        self.assertEqual(self.detail()["pending_input"]["text"], "原始输入")
        self.assertEqual(self.detail()["pending_progress"][0]["text"], "核对数据")
        self.assertEqual(self.live()["id"], self.turn)

    def test_explicit_opt_in_legacy_idle_fallback_and_rejected_malformed_input(self):
        self.request("discover", 422, live=True)
        self.request("sync", 422, live=True)
        body = self.connection(modern=False)
        self.send(body, 409)
        for field in ("started_at", "state", "live_id", "steerable"):
            self.send({k: v for k, v in body.items() if k != field}, 422)
        idle = {
            k: v
            for k, v in body.items()
            if k not in ("live_id", "started_at", "state", "steerable")
        }
        self.assertEqual(self.send(idle)["connected_id"], body["id"])
        self.assertNotIn("watching", self.post(PHONE, self.phone, self.status))
        self.assertTrue(self.detail()["items"][0]["connected"])

    def test_reject_wrong_sender_expired_turn_and_changed_latest(self):
        body = self.connection()
        self.send(body, 404, token=self.original)
        self.send(body, 404, token=self.pair(self.phone))
        self.send(dict(body, started_at=self.clock - 180), 409)
        self.send(dict(body, started_at=self.clock + 3600), 409)
        self.send(dict(body, live_id=self.previous), 422)
        self.assertEqual(self.send(dict(body, latest_id=uid()))["error"], "connect_latest")
        self.assertNotIn("desktop_live", self.detail()["conversation"])

    def test_approval_and_stop_reuse_original_controls(self):
        body = self.connection()
        self.send(
            dict(body, state="approval", steerable=False, permission_mode="readonly", key_id=None)
        )
        self.assertEqual(self.live(), dict(id=self.turn, steerable=False, steers=[]))
        self.assertEqual(self.detail()["conversation"]["task"], "approval")
        self.append(409)
        req = dict(
            action="approval_request",
            id=uid(),
            source="Lab",
            project="Study",
            session=SESSION,
            tool="Bash",
            command="printf demo",
            reason="demo",
            key_id=KEY_ID,
            live=True,
        )
        self.send(req)
        self.assertEqual(self.detail()["items"][0]["approval"]["command"], req["command"])
        self.beat(state="running")
        self.assertEqual(self.detail()["conversation"]["task"], "approval")
        self.append(409)
        self.send(dict(action="approval_close", id=req["id"], source="Lab", handled=False))
        self.beat(state="running")
        self.assertTrue(self.live()["steerable"])
        ticket = uid()
        poll = dict(
            action="interrupt_poll",
            source="Lab",
            tasks=[dict(self.task, key_id=KEY_ID, ticket=ticket)],
        )
        self.send(poll)
        self.assertEqual(self.detail()["conversation"]["interrupt"]["target"], self.turn)
        vote = dict(action="interrupt", id=uid(), ticket=ticket, proof=PROOF)
        self.post(PHONE, self.phone, vote)
        self.append(409)
        self.send(poll)
        check = dict(action="interrupt_consume", source="Lab", ticket=ticket, id=vote["id"])
        self.send(check)
        self.send(dict(check, action="interrupt_result", status="interrupted"))
        self.assertNotIn("desktop_live", self.detail()["conversation"])
        self.append(409)

    def test_hook_only_signed_append_is_scoped_and_revocable(self):
        self.send(self.hook)
        self.beat()
        self.assertTrue(self.live()["steerable"])
        self.append(409, running_id=uid())
        self.append(409, id=self.turn)
        self.append(422, proof=None)
        self.post(respond(self.turn), self.owner, self.steer, 404)
        self.append()
        self.assertIsNone(self.send(self.claim, token=self.pair(self.phone))["job"])
        self.assertIsNone(self.send(dict(self.claim, sessions=["b" * 32]))["job"])
        self.send(answer(id=self.turn, session="b" * 32), 409)
        self.beat(state="approval")
        self.assertIsNone(self.send(self.claim)["job"])
        self.append(409, id=uid())
        self.beat(state="running")
        jid = self.send(self.claim)["job"]["id"]
        self.assertTrue(self.valid(jid))
        with patch.object(self.package, "now", return_value=self.clock + 190):
            self.assertFalse(self.valid(jid))
            self.append(409, id=uid())
            self.assertFalse(self.live()["steerable"])
        self.beat(desktop_link=dict(LINK, key_id="ef" * 12))
        self.assertFalse(self.valid(jid))
        self.assertEqual(self.live()["steers"][0]["status"], "failed")
        self.append(id=uid())
        self.send(dict(action="heartbeat", source="Lab", tasks=[self.task]))
        self.assertFalse(self.live()["steerable"])
        self.assertIsNone(self.send(self.claim)["job"])
        self.beat()
        self.append(id=uid())
        for state in (False, True):
            prefs = self.c.get(PHONE + "?mobile=1", headers=self.phone).json()
            self.post(PHONE, self.phone, dict(prefs, action="mobile", reply=state))
        self.assertFalse(self.live()["steerable"])
        self.beat()
        self.assertIsNone(self.send(self.claim)["job"])

    def test_cleanup_and_revoked_phone_cannot_dispatch_already_received_steers(self):
        self.send(self.hook)
        self.beat()
        tablet = self.pair(self.phone, "phone")
        self.post(respond(self.turn), tablet, self.steer)
        self.append(id=uid())
        self.package.database.cleanup()
        self.assertEqual(len(self.live()["steers"]), 2)
        jid = self.send(self.claim)["job"]["id"]
        self.assertTrue(self.valid(jid))
        self.post(PHONE, self.phone, dict(action="revoke", id=self.info(tablet)["current_device"]))
        self.assertFalse(self.valid(jid))
        self.send(dict(action="receipt", id=jid, status="completed"), 409)
        self.assertEqual([r["status"] for r in self.live()["steers"]], ["failed", "queued"])
        self.post(PHONE, self.phone, dict(action="revoke", id=self.chat["device"]))
        self.assertFalse(self.live()["steerable"])
        self.append(409, id=uid())

    def test_owner_claim_and_final_policy_are_source_scoped(self):
        self.agent = self.original
        self.phone = self.owner
        self.chat.update(device="owner")
        self.send(dict(self.hook, prompt_allowed=True, desktop_prompt="输入"))
        self.beat()
        self.append()
        self.assertIsNone(self.send(dict(self.claim, source="Other"))["job"])
        self.assertIsNone(self.send({k: v for k, v in self.claim.items() if k != "source"})["job"])
        jid = self.send(self.claim)["job"]["id"]
        self.assertTrue(self.valid(jid))
        for extra in ({}, dict(source="Other")):
            query = dict(action="policy", project="Study", job_id=jid, **extra)
            self.assertFalse(self.send(query)["job_valid"])

    def test_full_heartbeats_only_limit_and_no_carryover(self):
        self.send(self.hook)
        msg = dict(action="heartbeat", source="Lab", tasks=[dict(self.task, desktop_link=LINK)])
        self.send(dict(msg, probe=True), 422)
        self.send(dict(msg, tasks=[dict(self.task, desktop_link=LINK, kind="reply")]), 422)
        self.send(
            dict(
                msg,
                progress_only=True,
                tasks=[
                    dict(
                        self.task,
                        desktop_link=LINK,
                        progress=[dict(kind="commentary", text="准备就绪")],
                    )
                ],
            ),
            422,
        )
        self.beat()
        for _ in range(8):
            self.append(id=uid())
        self.append(429)
        self.send(dict(self.hook, id=uid()))
        self.assertNotIn("desktop_pending", self.beat())
        with self.package.connect() as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM an_jobs WHERE mid=?", (self.turn,)).fetchone()[0],
                0,
            )

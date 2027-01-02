"""Signed once-only decisions stay ephemeral and scoped to the live permission."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, uid
from test_server import subscription


class ApprovalRelay(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.req = dict(
            action="approval_request",
            id=uid(),
            source="Lab",
            project="Study",
            session=SESSION,
            tool="Bash",
            command="printf 'private-test-operation'",
            reason="核对生成的结果",
            key_id=KEY_ID,
        )
        self.poll = dict(action="approval_poll", id=self.req["id"], source="Lab")
        self.vote = dict(action="approval_decide", id=self.req["id"], decision="allow", proof=PROOF)
        self.close = dict(self.poll, action="approval_close", handled=True)

    def issue_approval(self):
        reply = self.post(AGENT, self.agent, self.req)
        self.assertEqual(reply["state"], "waiting")
        self.assertEqual(self.post(AGENT, self.agent, self.poll), {"state": "waiting"})
        self.assertNotIn(self.req["command"], str(self.inbox(self.phone)))
        self.assertNotIn(
            self.req["command"],
            str(self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()),
        )
        return reply["expires_at"]

    def chat(self):
        display = self.inbox(self.phone)
        return self.c.get(
            INBOX,
            headers=self.phone,
            params=dict(chat=1, device=display[0]["device"], project="Study", session=SESSION),
        ).json()["items"]

    def test_one_decision_and_no_plaintext_in_database(self):
        self.issue_approval()
        (card,) = self.chat()
        self.assertEqual(card["approval"]["command"], self.req["command"])
        self.assertEqual(card["approval"]["key_id"], KEY_ID)
        self.assertFalse(card["can_reply"])
        self.post(PHONE, self.phone, self.vote)
        self.post(PHONE, self.phone, dict(self.vote, decision="deny"), 409)
        self.assertEqual(self.chat()[0]["approval"]["state"], "decided")
        self.assertNotIn(PROOF, str(self.chat()))
        self.assertEqual(
            self.post(AGENT, self.agent, self.poll),
            dict(state="decided", decision="allow", proof=PROOF),
        )
        self.post(AGENT, self.agent, self.close)
        self.post(AGENT, self.agent, self.close, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["state"], "expired")
        self.post(AGENT, self.agent, self.req, 409)
        (done,) = self.chat()
        self.assertEqual(done["approval_handled"], "allow")
        self.assertNotIn("approval", done)
        with self.package.connect(uid="owner") as db:
            dump = "".join(db.iterdump())
            for s in (self.req["command"], self.req["reason"], PROOF):
                self.assertNotIn(s, dump)

    def test_foreign_accounts_wrong_device_unsigned_and_replayed_choices(self):
        self.issue_approval()
        other = self.pair(self.phone)
        self.post(AGENT, other, self.poll, 404)
        self.post(AGENT, self.agent, dict(self.poll, source="Elsewhere"), 404)
        self.post(PHONE, self.owner, self.vote, 409)
        self.post(PHONE, self.phone, dict(self.vote, decision="always"), 422)
        self.post(PHONE, self.phone, dict(self.vote, proof=""), 422)
        self.post(PHONE, self.phone, dict(self.vote, command="replace"), 422)
        self.post(AGENT, self.agent, self.vote, 422)
        self.post(PHONE, self.phone, dict(self.vote, decision="deny"))
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["decision"], "deny")
        self.post(AGENT, self.agent, dict(self.close, handled=False))
        self.assertNotIn("approval_handled", self.chat()[0])

    def test_timeout_and_revocation_are_terminal(self):
        expires = self.issue_approval()
        with patch.object(self.package, "now", return_value=expires):
            self.assertNotIn("approval", self.chat()[0])
            self.post(PHONE, self.phone, self.vote, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["state"], "expired")
        self.post(AGENT, self.agent, dict(self.req, id=uid(), tool="apply_patch"))
        newest = self.chat()[0]["id"]
        self.post(PHONE, self.phone, dict(self.vote, id=newest))
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.post(AGENT, self.agent, dict(self.close, id=newest), 409)
        self.assertNotIn("approval", self.chat()[0])
        self.post(AGENT, self.agent, dict(self.req, id=uid()), 409)

    def test_close_and_latest_stop(self):
        self.issue_approval()
        self.post(AGENT, self.agent, answer())
        self.assertNotIn("approval", self.chat()[-1])
        self.post(PHONE, self.phone, self.vote, 409)
        self.post(AGENT, self.agent, self.close, 409)

    def test_full_display_and_single_winner(self):
        for fields in (
            dict(command=" "),
            dict(command="abcdef\u202eghi"),
            dict(command="x" * 6001),
            dict(tool="other"),
        ):
            self.post(AGENT, self.agent, dict(self.req, **fields), 422)
        self.issue_approval()

        def send(decision):
            return self.c.post(
                PHONE, headers=self.phone, json=dict(self.vote, decision=decision)
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(send, ("allow", "deny"))), [200, 409])
        self.post(AGENT, self.agent, self.close)

    def set_level(self, level):
        cfg = self.c.get(PHONE, headers=self.phone).json()
        cfg.pop("server_time")
        cfg["levels"]["permission"] = level
        self.post(PHONE, self.phone, cfg)

    def test_hidden_native_request_survives_long_wait_and_setting_change(self):
        self.set_level("off")
        req = dict(self.req, live=True, reject="cancel", prefix=["printf"])
        start = self.package.now()
        # Use the same clock for lease creation and renewal, even if the
        # first HTTP request crosses a wall-clock second.
        with patch.object(self.package, "now", return_value=start):
            first = self.post(AGENT, self.agent, req)
        self.assertEqual(self.inbox(self.phone), [])
        self.push.assert_not_called()
        directory = self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()
        self.assertNotIn(req["command"], str(directory))
        row = directory["catalog"][0]
        params = dict(chat=1, device=row["device"], project="Study", session=SESSION)
        self.set_level("push")
        for delta in range(20, 901, 20):
            with patch.object(self.package, "now", return_value=start + delta):
                state = self.post(AGENT, self.agent, self.poll)
                self.assertEqual(state["state"], "waiting")
        self.assertEqual(state["expires_at"] - first["expires_at"], 900)
        with patch.object(self.package, "now", return_value=start + 901):
            directory = self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()
            self.assertEqual(directory["catalog"][0]["approval_status"], "waiting")
            self.assertTrue(directory["catalog"][0]["approval_hidden"])
            (card,) = self.c.get(INBOX, headers=self.phone, params=params).json()["items"]
            self.assertEqual(card["approval"]["prefix"], ["printf"])
            self.assertTrue(card["approval"]["live"])
            self.assertEqual(card["approval"]["reject"], "cancel")
            self.post(PHONE, self.phone, dict(self.vote, decision="prefix", prefix=["other"]), 422)
            self.post(PHONE, self.phone, dict(self.vote, decision="prefix"))
            self.post(PHONE, self.phone, self.vote, 409)
            self.assertEqual(self.post(AGENT, self.agent, self.poll)["decision"], "prefix")
            self.post(AGENT, self.agent, self.close)
            self.assertEqual(self.post(AGENT, self.agent, self.poll)["state"], "expired")
        self.assertEqual(self.inbox(self.phone), [])
        with self.package.connect(uid="owner") as db:
            self.assertNotIn("printf", "".join(db.iterdump()))

    def test_native_lease_loss_does_not_authorize_or_restore(self):
        self.post(AGENT, self.agent, dict(self.req, prefix=["printf"]), 422)
        self.post(AGENT, self.agent, dict(self.req, live=True, prefix=["x\n"]), 422)
        reply = self.post(AGENT, self.agent, dict(self.req, live=True))
        self.post(PHONE, self.phone, dict(self.vote, decision="prefix"), 409)
        with patch.object(self.package, "now", return_value=reply["expires_at"]):
            self.assertEqual(self.post(AGENT, self.agent, self.poll), {"state": "expired"})
        self.post(PHONE, self.phone, self.vote, 409)
        self.assertNotIn("approval", self.chat()[0])

    def test_native_revocation_and_reenable_do_not_restore_request(self):
        self.post(AGENT, self.agent, dict(self.req, live=True))
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.post(PHONE, self.phone, dict(action="mobile", revision=1, reply=True))
        self.post(PHONE, self.phone, self.vote, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll), {"state": "expired"})

    def test_no_retry_after_live_approval_decision(self):
        sub = subscription()
        sub["endpoint"] += "retry"
        self.post("/api/subscribe", self.phone, sub)
        self.push.return_value = 503
        self.post(AGENT, self.agent, dict(self.req, live=True))
        self.post(PHONE, self.phone, self.vote)
        with self.package.connect(True) as db:
            db.execute("UPDATE an_push_jobs SET retry_at=1 WHERE mid=?", (self.req["id"],))
        self.package.drain_pushes()
        self.assertEqual(self.push.call_count, 1)
        log = self.post(PHONE, self.phone, dict(action="push_devices", **sub))
        self.assertEqual(log["devices"][0]["recent"][0]["status"], "suppressed")
        self.assertNotIn(self.req["command"], str(log))
        self.post(AGENT, self.agent, self.close)
        self.post("/api/unsubscribe", self.phone, {"endpoint": sub["endpoint"]})

    def test_fanout_rechecks_pending_request_and_keeps_details_private(self):
        self.post("/api/subscribe", self.phone, subscription())
        self.post(AGENT, self.agent, dict(self.req, live=True, prefix=["printf"]))
        self.assertEqual(self.push.call_count, 1)
        self.assertNotIn("printf", str(self.push.call_args))
        self.assertNotIn(self.req["reason"], str(self.push.call_args))
        self.assertLessEqual(self.push.call_args.args[4], 30)
        self.post(PHONE, self.phone, self.vote)
        self.package.fanout(
            self.info(self.phone)["uid"], "permission", self.req["id"], 300, "Study"
        )
        self.assertEqual(self.push.call_count, 1)
        self.post(AGENT, self.agent, self.close)

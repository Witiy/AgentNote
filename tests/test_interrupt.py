"""Scoped, once-only remote stop, using an isolated inbox and local grants."""

import hmac
import json
import time
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import test_mobile_manage as fixtures
from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, respond, uid

manage, common = fixtures.manage, fixtures.common


class InterruptRelay(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.msg = answer()
        self.post(AGENT, self.agent, self.msg)
        self.activity = dict(
            action="activity",
            source="demo",
            project="Study",
            session=SESSION,
            state="running",
            id=uid(),
            prompt_allowed=False,
        )

    def offer(self, mobile=False):
        if mobile:
            mid = uid()
            self.post(
                respond(self.msg["id"]), self.phone, dict(action="continue", id=mid, text="Hello")
            )
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))
            self.post(AGENT, self.agent, dict(action="receipt", status="running", id=mid))
        else:
            self.post(AGENT, self.agent, self.activity)
            mid = self.activity["id"]
        self.task = dict(
            kind="reply" if mobile else "desktop",
            id=mid,
            project="Study",
            session=SESSION,
            key_id=KEY_ID,
            ticket=uid(),
        )
        self.poll = dict(action="interrupt_poll", source="demo", tasks=[self.task])
        self.vote = dict(action="interrupt", id=uid(), ticket=self.task["ticket"], proof=PROOF)
        self.claim = dict(
            action="interrupt_consume",
            source="demo",
            ticket=self.task["ticket"],
            id=self.vote["id"],
        )
        self.result = dict(self.claim, action="interrupt_result", status="interrupted")
        self.assertIsNone(self.post(AGENT, self.agent, self.poll)["request"])
        item = self.row()
        self.assertEqual(item["interrupt"]["state"], "ready")
        self.assertEqual(item["interrupt"]["target"], mid)
        self.assertNotIn("desktop_id", item)
        self.assertNotIn("job_id", item)
        self.cap = next(
            it
            for it in self.package.interrupts.values()
            if str(it.task.ticket) == self.task["ticket"]
        )

    def row(self):
        return self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()["catalog"][0]

    def queue(self):
        self.post(PHONE, self.phone, self.vote)
        self.assertEqual(self.row()["interrupt"], {"state": "queued"})
        self.post(PHONE, self.phone, self.vote, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["request"]["proof"], PROOF)
        self.assertIsNone(self.post(AGENT, self.agent, self.poll)["request"])
        self.post(AGENT, self.agent, self.result, 409)

    def test_active_phone_turn_preserves_terminal_tracking(self):
        self.offer(mobile=True)
        self.queue()
        self.post(AGENT, self.agent, self.claim)
        self.post(AGENT, self.agent, self.claim, 409)
        self.post(AGENT, self.agent, self.result)
        self.post(AGENT, self.agent, self.result, 409)
        self.assertEqual(self.row()["state"], "running")
        self.post(
            AGENT,
            self.agent,
            dict(
                action="receipt",
                id=self.task["id"],
                status="failed",
                terminal=True,
                error="本轮已中断。",
            ),
        )
        self.cap.stamp -= 901
        self.assertEqual(self.row()["interrupt"], {"state": "interrupted"})
        self.assertTrue(self.inbox(self.phone)[0]["followup"]["stopped"])
        self.assertIsNone(
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        )

    def approval(self, session=SESSION):
        req = dict(
            action="approval_request",
            id=uid(),
            source="demo",
            project="Study",
            session=session,
            tool="Bash",
            command="printf demo",
            reason="demo",
            key_id=KEY_ID,
            live=True,
        )
        self.post(AGENT, self.agent, req)
        return dict(action="approval_poll", id=req["id"], source="demo")

    def test_desktop_stop_invalidates_unanswered_approval_and_survives_restart(self):
        self.offer()
        prompt = self.approval()
        self.queue()
        self.post(AGENT, self.agent, self.claim)
        self.assertEqual(self.post(AGENT, self.agent, prompt)["state"], "expired")
        self.post(
            PHONE,
            self.phone,
            dict(action="approval_decide", decision="allow", id=prompt["id"], proof=PROOF),
            409,
        )
        self.post(AGENT, self.agent, dict(prompt, action="approval_close", handled=False))
        self.post(AGENT, self.agent, self.result)
        self.cap.stamp -= 901
        self.assertEqual(self.row()["interrupt"], {"state": "interrupted"})
        self.assertNotEqual(self.row()["task"], "approval")
        self.post(AGENT, self.agent, dict(self.activity, id=uid()))
        self.assertNotIn("interrupt", self.row())
        with self.package.connect(uid="owner") as db:
            dump = "".join(db.iterdump())
            self.assertNotIn(PROOF, dump)
            self.assertNotIn(self.vote["ticket"], dump)

    def test_approval_already_submitted_has_priority(self):
        self.offer()
        prompt = self.approval()
        self.queue()
        self.post(
            PHONE,
            self.phone,
            dict(action="approval_decide", decision="deny", id=prompt["id"], proof=PROOF),
        )
        self.post(AGENT, self.agent, self.claim, 409)
        self.assertEqual(self.post(AGENT, self.agent, prompt)["decision"], "deny")

    def test_account_device_and_revocation(self):
        self.offer()
        other = self.pair(self.phone)
        self.post(PHONE, self.owner, self.vote, 409)
        self.post(PHONE, self.phone, dict(self.vote, proof=""), 422)
        self.post(PHONE, self.phone, dict(self.vote, turn=uid()), 422)
        self.post(PHONE, self.phone, self.vote)
        self.assertIsNone(self.post(AGENT, other, self.poll)["request"])
        self.assertIsNone(self.post(AGENT, self.agent, dict(self.poll, source="Other"))["request"])
        self.assertTrue(self.post(AGENT, self.agent, self.poll)["request"])
        self.post(AGENT, other, self.claim, 409)
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.post(PHONE, self.phone, dict(action="mobile", reply=True, revision=1))
        self.post(AGENT, self.agent, self.claim, 409)
        self.assertNotIn("interrupt", self.row())

    def test_offline_lost_ack_and_newer_turn(self):
        self.offer()
        self.cap.stamp -= 21
        self.assertEqual(self.row()["interrupt"], {"state": "offline"})
        self.post(PHONE, self.phone, self.vote, 409)
        self.post(AGENT, self.agent, self.poll)
        self.queue()
        self.post(AGENT, self.agent, self.claim)
        self.cap.stamp -= 21
        self.assertEqual(self.row()["interrupt"], {"state": "unknown"})
        self.post(AGENT, self.agent, self.claim, 409)
        self.post(AGENT, self.agent, self.result, 409)
        self.post(AGENT, self.agent, dict(self.activity, id=uid()))
        self.assertNotIn("interrupt", self.row())
        self.assertEqual(self.row()["task"], "running")

    def test_changed_turn_before_consume(self):
        self.offer()
        self.queue()
        self.post(AGENT, self.agent, dict(self.activity, id=uid()))
        self.post(AGENT, self.agent, self.claim, 409)

    def test_two_approvals_and_stop_poll_fit_same_ip_rate_limit(self):
        self.offer()
        prompts = [self.approval(), self.approval("b" * 32)]
        # Exercise one minute of concurrent API traffic without sleeping or
        # disabling the production bucket. 2 polls every 2.5 s plus one stop
        # batch, claim, steering and phone refresh per 5 s.
        limit = self.package.access.buckets
        for tick in range(24):
            for key, (left, when) in list(limit.items()):
                limit[key] = (left, when - 2.5)
            for req in prompts:
                self.assertEqual(self.post(AGENT, self.agent, req)["state"], "waiting")
            if tick % 2 == 0:
                self.post(AGENT, self.agent, self.poll)
                self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))
                self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))
                self.row()
        self.assertGreater(min(left for (kind, _), (left, _) in limit.items() if kind == "api"), 50)


class InterruptBridge(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ManageTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.cfg = self.f.cfg
        self.f.cli("146", "s", "INHERIT", "q")
        self.assertIsNone(self.f.row()["interrupt_epoch"])
        self.f.cli("x", "s", "SAVE", "no", "q")
        self.assertIsNone(self.f.row()["interrupt_epoch"])
        self.f.cli("x", "s", "SAVE", "STOP", "q")
        self.row = self.f.row()
        self.assertTrue(self.row["interrupt_epoch"])
        self.scope = self.row["scope"]
        self.thread, self.turn = uid(), uid()
        self.session = common.session_key(self.scope, self.thread)
        self.mid = manage.stop_id(self.cfg, self.thread, self.turn)
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO desktop_runs VALUES(?,?,?,?,?,?)",
                (self.session, self.scope, self.thread, self.turn, self.mid, int(time.time())),
            )
        (self.target,) = manage.interrupt_targets(self.cfg)
        self.f.policy.reset_mock()
        self.daemon = self.enterContext(
            patch.object(manage, "daemon", return_value=nullcontext(None))
        )
        self.agent = self.enterContext(patch.object(manage, "LocalCodex")).return_value
        self.offers = {}
        self.active = ({"id": self.turn, "status": "inProgress"}, "approval")
        self.ended = ({"id": self.turn, "status": "interrupted"}, None)

    def signed(self):
        manage.interrupt_once(self.cfg, self.offers)
        _, self.ticket, _, _ = self.offers[self.mid]
        request = dict(id=uid(), ticket=self.ticket)
        fields = [
            "agentnote.interrupt.v1",
            request["id"],
            self.ticket,
            "desktop",
            self.mid,
            self.session,
            self.row["project"],
        ]
        payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
        request["proof"] = hmac.digest(self.row["project_key"].encode(), payload, "sha256").hex()
        self.f.policy.reset_mock()
        return request

    def test_batch_poll_size_independent_of_tasks_and_no_poll_when_disabled(self):
        with common.mobile_db() as db:
            for _ in range(31):
                thread, turn = uid(), uid()
                db.execute(
                    "INSERT INTO desktop_runs VALUES(?,?,?,?,?,?)",
                    (
                        common.session_key(self.scope, thread),
                        self.scope,
                        thread,
                        turn,
                        manage.stop_id(self.cfg, thread, turn),
                        int(time.time()),
                    ),
                )
        manage.interrupt_once(self.cfg, self.offers)
        self.assertEqual(len(self.offers), 32)
        self.f.policy.assert_called_once()
        payload = self.f.policy.call_args.args[1]
        self.assertEqual(len(payload["tasks"]), 32)
        for private in (self.row["project_key"], self.thread, self.turn, self.row["cwd"]):
            self.assertNotIn(private, str(payload))
        self.f.cli("x", "s", "SAVE", "q")
        self.f.policy.reset_mock()
        manage.interrupt_once(self.cfg, self.offers)
        self.assertFalse(self.offers)
        self.f.policy.assert_not_called()

    def test_never_resume_replay_or_start(self):
        request = self.signed()
        self.agent.snapshot.side_effect = [self.active, self.active, self.ended]
        self.f.policy.side_effect = [{"request": request}, {"ok": True}, {"ok": True}]
        manage.interrupt_once(self.cfg, self.offers)
        manage.interrupt_once(self.cfg, self.offers)
        calls = self.f.policy.call_args_list
        self.assertEqual(
            [c.args[1]["action"] for c in calls],
            ["interrupt_poll", "interrupt_consume", "interrupt_result"],
        )
        self.assertEqual(calls[-1].args[1]["status"], "interrupted")
        self.agent.call.assert_called_once_with(
            "turn/interrupt", threadId=self.thread, turnId=self.turn, _timeout=6
        )

    def test_tampered_binding_or_signature(self):
        request = self.signed()
        for field in ("session", "project", "mid", "kind", "project_key"):
            target = dict(self.target, **{field: "other"})
            self.assertEqual(
                manage.interrupt_task(self.cfg, target, self.ticket, request), "failed"
            )
        self.assertEqual(manage.interrupt_task(self.cfg, self.target, uid(), request), "failed")
        self.daemon.assert_not_called()
        self.f.policy.assert_not_called()

    def test_changed_turn_revocation_and_uncertain_response(self):
        request = self.signed()
        self.f.policy.return_value = {"ok": True}

        def interrupt():
            return manage.interrupt_task(self.cfg, self.target, self.ticket, request)

        self.agent.snapshot.side_effect = [
            self.active,
            ({"id": uid(), "status": "inProgress"}, "running"),
        ]
        self.assertEqual(interrupt(), "failed")
        self.agent.call.assert_not_called()
        self.agent.snapshot.side_effect = [self.active, self.active]
        self.agent.call.side_effect = TimeoutError
        self.assertEqual(interrupt(), "unknown")
        self.agent.call.assert_called_once()
        self.agent.reset_mock()
        self.f.cli("x", "s", "SAVE", "q")
        self.f.cli("x", "s", "SAVE", "STOP", "q")
        self.assertNotEqual(self.target["interrupt_epoch"], self.f.row()["interrupt_epoch"])
        self.agent.snapshot.side_effect = [self.active]
        self.assertEqual(interrupt(), "failed")
        self.agent.call.assert_not_called()
        self.f.cli("6", "s", "SAVE", "q")
        self.assertIsNone(self.f.row()["interrupt_epoch"])

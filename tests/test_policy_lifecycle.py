"""Policy changes and out-of-order events on existing conversations."""

import sqlite3
from contextlib import closing
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond, uid
from test_server import message


class PolicyLifecycle(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.parent = answer()
        self.post(AGENT, self.agent, self.parent)
        self.mid = self.parent["id"]
        self.route = respond(self.mid)
        self.thread = dict(
            device=self.inbox(self.phone)[0]["device"],
            project="Study",
            source="Lab",
            session=SESSION,
        )
        self.request = dict(action="continue", id=uid(), text="Next question")
        self.claim = dict(action="claim", sessions=[SESSION])
        self.policy = dict(action="policy", project="Study", source="Lab")

    def chat(self):
        result = self.c.get(INBOX, headers=self.phone, params=dict(self.thread, chat=1))
        self.assertEqual(result.status_code, 200)
        return result.json()

    def mobile(self, **options):
        current = self.c.get(PHONE + "?mobile=1", headers=self.phone).json()
        self.post(PHONE, self.phone, dict(current, action="mobile", **options))

    def stop(self, enabled):
        current = self.c.get(PHONE, headers=self.phone).json()
        del current["server_time"]
        current["levels"]["stop"] = "silent" if enabled else "off"
        self.post(PHONE, self.phone, current)

    def receive(self):
        self.post(self.route, self.phone, self.request)
        job = self.post(AGENT, self.agent, self.claim)["job"]
        self.assertEqual(job["id"], self.request["id"])
        return job["id"]

    def start(self):
        jid = self.receive()
        self.post(
            AGENT, self.agent, dict(action="receipt", status="running", id=jid, steerable=True)
        )
        return jid

    def test_readonly_followup_and_steer_recheck_both_phones(self):
        also = self.pair(self.phone, "phone")
        jid = self.receive()
        check = dict(self.policy, job_id=jid)
        self.assertTrue(self.post(AGENT, self.agent, check)["job_valid"])
        self.post(
            AGENT, self.agent, dict(action="receipt", status="running", id=jid, steerable=True)
        )
        steer = dict(action="steer", id=uid(), running_id=jid, text="Also compare the result")
        self.post(self.route, also, steer)
        job = self.post(AGENT, self.agent, dict(self.claim, running_id=jid))["job"]
        check["job_id"] = job["id"]
        self.assertTrue(self.post(AGENT, self.agent, check)["job_valid"])
        for invalid in (dict(check, project="Elsewhere"), dict(check, source=None)):
            self.assertFalse(self.post(AGENT, self.agent, invalid)["job_valid"])
        self.post(PHONE, self.phone, dict(action="revoke", id=self.info(also)["current_device"]))
        self.assertFalse(self.post(AGENT, self.agent, check)["job_valid"])

    def test_disabling_global_stop_cancels_only_unclaimed_requests(self):
        self.post(self.route, self.phone, self.request)
        self.stop(False)
        item = self.chat()["items"][0]
        self.assertTrue(item["stop_disabled"])
        self.assertFalse(item["can_reply"])
        self.assertTrue(item["followup"]["not_submitted"])
        self.assertEqual(item["followup"]["status"], "expired")
        policy = self.post(AGENT, self.agent, self.policy)
        self.assertFalse(policy["reply"] or policy["prompt_sync"])
        self.post(self.route, self.phone, dict(self.request, id=uid()), 409)
        self.stop(True)
        self.assertIsNone(self.post(AGENT, self.agent, self.claim)["job"])
        self.assertTrue(self.post(AGENT, self.agent, self.policy)["reply"])

    def test_project_override_and_policy_changes_after_claim(self):
        self.stop(False)
        self.mobile(rules=[dict(project="Study", levels={"stop": "silent"})])
        self.assertTrue(self.chat()["items"][0]["can_reply"])
        jid = self.receive()
        self.mobile(rules=[])
        job = self.chat()["items"][0]["followup"]
        self.assertFalse(job["not_submitted"])
        self.assertFalse(self.post(AGENT, self.agent, dict(self.policy, job_id=jid))["job_valid"])

    def test_stop_off_blocks_steer_and_allows_explicit_recovery_when_reenabled(self):
        jid = self.start()
        self.mobile(rules=[dict(project="Study", levels={"stop": "off"})])
        steer = dict(action="steer", id=uid(), running_id=jid, text="More")
        self.post(self.route, self.phone, steer, 409)
        self.assertFalse(self.chat()["items"][0]["followup"]["steerable"])
        late = answer(job_id=jid, can_reply=False, full_text="Filtered")
        self.assertEqual(self.post(AGENT, self.agent, late)["delivery"], "off")
        (parent,) = self.chat()["items"]
        job = parent["followup"]
        self.assertEqual(job["status"], "failed")
        self.assertFalse(job["recoverable"] or job["retryable"] or job["result_id"])
        self.mobile(rules=[])
        self.assertEqual(self.post(AGENT, self.agent, late)["delivery"], "off")
        self.assertTrue(self.chat()["items"][0]["followup"]["recoverable"])
        poll = dict(
            action="history_claim", source="Lab", projects=[dict(project="Study", prompts=True)]
        )
        self.assertIsNone(self.post(AGENT, self.agent, poll)["job"])
        recover = dict(self.thread, action="history_request", kind="recover", recover_id=jid)
        token = self.post(PHONE, self.phone, recover)["id"]
        self.assertEqual(self.post(AGENT, self.agent, poll)["job"]["id"], token)
        turn = dict(
            id=late["id"], recover_id=jid, created_at=self.package.now(), full_text="Retrieved"
        )
        self.post(AGENT, self.agent, dict(action="history_batch", id=token, turns=[turn]))
        current, parent = self.chat()["items"]
        self.assertEqual(current["full_text"], "Retrieved")
        self.assertTrue(current["can_reply"])
        self.assertEqual(parent["followup"]["result_id"], late["id"])

    def test_migration_recovers_only_previous_filtered_replies(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE an_jobs(uid,mid,device,status,mode,created_at,error,result_id);
                INSERT INTO an_jobs VALUES
                  ('owner','a','owner','completed','reply',1,'本轮结果被通知设置过滤。',NULL),
                  ('owner','b','owner','completed','reply',2,NULL,'other'),
                  ('owner','c','owner','completed','steer',3,NULL,NULL);
            """)
            self.package.setup(db)
            self.package.setup(db)
            self.assertEqual(
                db.execute("SELECT status,not_submitted FROM an_jobs ORDER BY mid").fetchall(),
                [("failed", 0), ("completed", 0), ("completed", 0)],
            )

    def test_superseded_mobile_result_and_duplicate_stop_leave_latest_turn_intact(self):
        jid = self.start()
        current = answer(full_text="New desktop result")
        receipt = self.post(AGENT, self.agent, current)
        late = answer(job_id=jid, full_text="Late result")
        self.assertTrue(self.post(AGENT, self.agent, late)["stale"])
        self.assertTrue(self.post(AGENT, self.agent, self.parent)["stale"])
        self.assertEqual(self.post(AGENT, self.agent, current), receipt)
        self.post(AGENT, self.agent, dict(self.parent, full_text="Changed"), 409)
        latest, old = self.chat()["items"]
        self.assertEqual(latest["id"], current["id"])
        self.assertTrue(latest["can_reply"])
        self.assertEqual(old["followup"]["status"], "failed")
        self.assertFalse(old["followup"]["recoverable"])

    def test_newer_desktop_stop_unblocks_claim_without_waiting_for_old_receipt(self):
        jid = self.start()
        current = self.post(AGENT, self.agent, answer())
        self.route = respond(current["id"])
        self.request = dict(action="continue", id=uid(), text="Ask about current answer")
        self.start()
        self.assertTrue(self.post(AGENT, self.agent, answer(job_id=jid))["stale"])
        current, old = self.chat()["items"]
        self.assertEqual(current["followup"]["status"], "running")
        self.assertEqual(old["followup"]["status"], "failed")

    def desktop(self, started):
        event = dict(
            action="activity",
            source="Lab",
            project="Study",
            session=SESSION,
            id=uid(),
            state="running",
            prompt_allowed=True,
            started_at=started,
        )
        self.post(AGENT, self.agent, dict(event, desktop_prompt="Private input"))
        return event

    def test_revocation_after_preview_expiry_vetoes_only_that_turn(self):
        t = self.package.now() + 1
        with patch.object(self.package, "now", return_value=t) as clock:
            for gate in ("pause", "sync", "stop", None):
                event = self.desktop(clock.return_value)
                task = dict(id=event["id"], kind="desktop", session=SESSION, project="Study")
                clock.return_value += 750
                self.post(AGENT, self.agent, dict(action="heartbeat", source="Lab", tasks=[task]))
                self.assertIsNone(self.chat()["pending_input"])
                for enabled in (False, True):
                    if gate == "pause":
                        self.post(
                            PHONE,
                            self.phone,
                            dict(action="organize", id=self.mid, prompt_sync=enabled),
                        )
                    elif gate == "sync":
                        self.mobile(sync=enabled)
                    elif gate == "stop":
                        self.stop(enabled)
                clock.return_value += 10
                final = answer(id=event["id"], prompt_allowed=True, desktop_prompt="Private input")
                self.post(AGENT, self.agent, final)
                saved = self.chat()["items"][0]["desktop_prompt"]
                self.assertEqual(saved, None if gate else "Private input", gate)
                clock.return_value += 1

    def test_matching_desktop_interrupt_closes_permission_but_not_new_activity(self):
        t = self.package.now() + 1
        with patch.object(self.package, "now", return_value=t) as clock:
            event = self.desktop(t)
            clock.return_value += 700
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            interrupted = dict(event, state="interrupted")
            self.post(AGENT, self.agent, interrupted)
            chat = self.chat()
            self.assertEqual(chat["conversation"]["task"], "failed")
            self.assertTrue(chat["items"][-1]["can_reply"])
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            self.post(AGENT, self.agent, interrupted)
            chat = self.chat()
            self.assertEqual(chat["conversation"]["task"], "approval")
            self.assertFalse(chat["items"][-1]["can_reply"])
            clock.return_value += 1
            self.desktop(clock.return_value)
            self.post(AGENT, self.agent, interrupted)
            self.assertEqual(self.chat()["conversation"]["task"], "running")

    def test_terminal_receipt_only_resolves_earlier_permission_notices(self):
        with patch.object(self.package, "now", return_value=self.package.now()):
            jid = self.start()
            terminal = dict(action="receipt", status="failed", terminal=True, id=jid)
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            self.post(AGENT, self.agent, terminal)
            chat = self.chat()
            self.assertEqual(chat["conversation"]["task"], "failed")
            self.assertTrue(chat["items"][-1]["followup"]["can_continue"])
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            self.post(AGENT, self.agent, terminal)
            chat = self.chat()
            self.assertEqual(chat["conversation"]["task"], "approval")
            self.assertFalse(chat["items"][-1]["followup"]["can_continue"])
            self.post(self.route, self.phone, dict(self.request, id=uid(), continue_after=jid), 409)

    def test_new_reply_after_approval_interruption_is_not_waiting_for_old_permission(self):
        with patch.object(self.package, "now", return_value=self.package.now()):
            jid = self.start()
            self.post(AGENT, self.agent, message("permission", session=SESSION, project="Study"))
            self.post(
                AGENT, self.agent, dict(action="receipt", status="failed", id=jid, terminal=True)
            )
            self.request = dict(action="continue", text="Next", id=uid(), continue_after=jid)
            self.start()
            self.assertEqual(self.chat()["conversation"]["task"], "running")

    def test_interrupt_during_paused_sync_still_closes_exact_desktop_task(self):
        event = self.desktop(self.package.now())
        self.mobile(sync=False)
        self.post(AGENT, self.agent, dict(event, state="interrupted"))
        self.mobile(sync=True)
        self.assertTrue(self.chat()["items"][0]["can_reply"])

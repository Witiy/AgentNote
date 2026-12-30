"""Definitive pre-start failures and short-lived Bridge presence on the original routes."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, respond, uid
from test_creation import GRANT


class ReplyRetry(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.other = self.pair(self.phone)
        self.claim = dict(action="claim", sessions=[SESSION])
        self.failed = dict(
            action="receipt", status="failed", not_submitted=True, error="原会话忙碌。"
        )

    def receive(self, *, inherit=False, phone=None):
        item = answer(**(dict(permission_mode="inherit", key_id=KEY_ID) if inherit else {}))
        self.post(AGENT, self.agent, item)
        request = dict(action="continue", id=uid(), text="Continue")
        if inherit:
            request.update(permission_mode="inherit", proof=PROOF)
        route = respond(item["id"])
        self.post(route, phone or self.phone, request)
        job = self.post(AGENT, self.agent, self.claim)["job"]
        self.assertEqual(job["id"], request["id"])
        self.mid, self.route, self.request = item["id"], route, request
        self.fail = dict(self.failed, id=request["id"])
        self.retry = dict(request, id=uid(), retry_of=request["id"])
        if inherit:
            self.retry["proof"] = "a1" * 32

    def step(self):
        return self.c.get(INBOX, headers=self.phone, params={"id": self.mid}).json()["followup"]

    def entry(self):
        return self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()["catalog"][0]

    def test_migration_does_not_infer_safe_retry_from_legacy_error(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE an_jobs(uid,mid,device,status,mode,created_at,error,result_id);
                INSERT INTO an_jobs VALUES('owner','m','owner','failed','reply',1,'未提交',NULL);
            """)
            self.package.setup(db)
            self.package.setup(db)
            db.row_factory = sqlite3.Row
            legacy = db.execute("SELECT * FROM an_jobs").fetchone()
            self.assertEqual(legacy["not_submitted"], 0)
            self.assertIsNone(legacy["retry_of"])
            self.assertTrue(self.package.recoverable(legacy))

    def test_one_fresh_request_only_after_definitive_failure(self):
        self.receive(inherit=True)
        self.post(AGENT, self.other, self.fail, 404)
        self.post(self.route, self.phone, self.retry, 409)
        self.post(AGENT, self.agent, self.fail)
        self.post(AGENT, self.agent, self.fail)
        failed = self.step()
        self.assertTrue(failed["not_submitted"])
        self.assertTrue(failed["retryable"])
        self.assertFalse(failed["recoverable"])
        self.assertNotIn("proof", failed)
        self.assertNotIn("phone", failed)
        self.assertTrue(self.entry()["not_submitted"])
        self.post(self.route, self.phone, dict(self.request, id=uid()), 409)
        for change in (dict(text="different"), dict(retry_of=uid()), dict(proof=PROOF)):
            self.post(self.route, self.phone, dict(self.retry, **change), 409)
        self.post(self.route, self.phone, dict(self.retry, id=self.request["id"]), 422)
        self.post(
            self.route, self.phone, {k: v for k, v in self.retry.items() if k != "proof"}, 422
        )
        with ThreadPoolExecutor(2) as pool:

            def attempt(_):
                body = dict(self.retry, id=uid())
                result = self.c.post(self.route, headers=self.phone, json=body)
                return result.status_code, body

            outcomes = sorted(pool.map(attempt, range(2)), key=lambda item: item[0])
        self.assertEqual([code for code, _ in outcomes], [200, 409])
        accepted = outcomes[0][1]
        self.post(self.route, self.phone, accepted)
        self.assertNotIn("not_submitted", self.entry())
        self.post(self.route, self.phone, dict(accepted, retry_of=uid()), 409)
        self.post(self.route, self.phone, self.request, 409)
        self.post(AGENT, self.agent, self.fail, 404)
        self.assertFalse(self.step().get("retryable"))
        job = self.post(AGENT, self.agent, self.claim)["job"]
        self.assertEqual((job["id"], job["proof"]), (accepted["id"], accepted["proof"]))
        self.assertIsNone(self.post(AGENT, self.agent, self.claim)["job"])
        self.post(AGENT, self.agent, dict(self.fail, id=accepted["id"]))
        self.assertTrue(self.step()["retryable"])
        second = dict(self.retry, retry_of=accepted["id"], proof="d3" * 32)
        self.post(self.route, self.phone, dict(second, id=self.request["id"]), 409)
        self.post(self.route, self.phone, second)
        self.assertEqual(self.post(AGENT, self.agent, self.claim)["job"]["id"], second["id"])
        self.post(
            AGENT, self.agent, answer(job_id=second["id"], permission_mode="inherit", key_id=KEY_ID)
        )
        self.assertEqual(self.step()["status"], "completed")
        self.post(self.route, self.phone, dict(second, id=uid(), retry_of=second["id"]), 409)

    def test_uncertain_late_or_expired_failure_stays_recovery_only(self):
        self.receive()
        self.post(AGENT, self.agent, dict(self.fail, status="running"), 422)
        self.post(AGENT, self.agent, dict(action="receipt", status="running", id=self.fail["id"]))
        self.post(AGENT, self.agent, self.fail, 409)
        self.post(AGENT, self.agent, dict(self.fail, not_submitted=False))
        self.post(AGENT, self.agent, self.fail, 409)
        self.assertFalse(self.step().get("retryable"))
        self.assertTrue(self.step()["recoverable"])
        self.post(self.route, self.phone, self.retry, 409)
        self.receive()
        self.post(AGENT, self.agent, {k: v for k, v in self.fail.items() if k != "not_submitted"})
        self.assertFalse(self.step().get("retryable"))
        self.assertTrue(self.step()["recoverable"])
        self.post(self.route, self.phone, self.retry, 409)
        self.receive()
        with patch.object(self.package, "now", return_value=self.package.now() + 301):
            self.post(AGENT, self.agent, self.fail, 409)
            self.post(self.route, self.phone, self.retry, 409)
            self.assertFalse(self.step().get("retryable"))

    def test_newer_answer_disabled_or_revoked_device_blocks_retry(self):
        self.receive()
        self.post(AGENT, self.agent, self.fail)
        self.post(AGENT, self.agent, answer())
        self.assertFalse(self.step().get("retryable"))
        self.post(self.route, self.phone, self.retry, 409)
        self.receive()
        self.post(AGENT, self.agent, self.fail)
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.assertFalse(self.step().get("retryable"))
        self.assertFalse(self.step()["recoverable"])
        self.post(self.route, self.phone, self.retry, 409)
        self.post(PHONE, self.phone, dict(action="mobile", revision=1))
        self.assertTrue(self.step()["retryable"])
        device = self.inbox(self.phone)[0]["device"]
        self.post(PHONE, self.phone, dict(action="revoke", id=device))
        self.assertFalse(self.step().get("retryable"))
        self.post(self.route, self.phone, self.retry, 409)

    def test_no_recovery_or_history_link_for_a_request_never_sent(self):
        self.receive()
        self.post(AGENT, self.agent, self.fail)
        claim = dict(
            action="history_claim", source="Lab", projects=[dict(project="Study", prompts=True)]
        )
        self.post(AGENT, self.agent, claim)
        scope = dict(
            device=self.inbox(self.phone)[0]["device"],
            source="Lab",
            project="Study",
            session=SESSION,
        )
        sync = dict(scope, action="history_request", kind="sync")
        self.post(PHONE, self.phone, dict(sync, kind="recover", recover_id=self.request["id"]), 409)
        self.post(PHONE, self.phone, sync)
        job = self.post(AGENT, self.agent, claim)["job"]
        self.assertNotIn(self.request["id"], str(job))

    def test_first_turn_and_steer_cannot_be_retried_as_continuation(self):
        create_claim = dict(action="create_claim", source="Lab", projects=[GRANT])
        self.post(AGENT, self.agent, create_claim)
        grant = self.c.get(INBOX + "?catalog=1", headers=self.phone).json()["create_projects"][0]
        create = dict(
            GRANT, action="create", id=uid(), device=grant["device"], source="Lab", text="Hi"
        )
        self.post(PHONE, self.phone, create)
        self.post(AGENT, self.agent, create_claim)
        self.post(AGENT, self.agent, dict(self.failed, id=create["id"]), 409)
        self.post(
            AGENT,
            self.agent,
            dict(
                action="create_bind",
                source="Lab",
                session="b" * 32,
                id=create["id"],
                epoch=GRANT["epoch"],
            ),
        )
        self.post(AGENT, self.agent, dict(self.failed, id=create["id"]), 409)
        self.receive()
        self.post(
            AGENT,
            self.agent,
            dict(action="receipt", status="running", steerable=True, id=self.request["id"]),
        )
        extra = dict(action="steer", id=uid(), running_id=self.request["id"], text="one more")
        self.post(self.route, self.phone, dict(extra, retry_of=uid()), 422)
        self.post(self.route, self.phone, extra)
        self.post(AGENT, self.agent, dict(self.claim, running_id=self.request["id"]))
        self.post(AGENT, self.agent, dict(self.failed, id=extra["id"]), 409)

    def test_readonly_resume_rechecks_the_grant_and_original_phone(self):
        extra = self.pair(self.phone, "phone")
        self.receive(phone=extra)
        request = dict(action="policy", project="Study", job_id=self.request["id"])
        self.assertFalse(self.post(AGENT, self.agent, request)["job_valid"])
        request.update(source="Lab")
        self.assertTrue(self.post(AGENT, self.agent, request)["job_valid"])
        self.post(AGENT, self.other, request, 404)
        self.assertFalse(
            self.post(AGENT, self.agent, dict(request, project="Another"))["job_valid"]
        )
        self.post(PHONE, self.phone, dict(action="revoke", id=self.info(extra)["current_device"]))
        self.assertFalse(self.post(AGENT, self.agent, request)["job_valid"])
        self.post(AGENT, self.agent, self.fail)
        self.assertFalse(self.step()["retryable"])
        self.post(self.route, self.phone, self.retry, 409)

    def test_readonly_resume_owner_must_match_source_and_latest_reply(self):
        msg = answer(source="Desktop")
        self.post(AGENT, self.original, msg)
        followup = dict(action="continue", id=uid(), text="Continue")
        self.post(respond(msg["id"]), self.owner, followup)
        policy = dict(action="policy", project="Study", source="Desktop", job_id=followup["id"])
        self.assertFalse(self.post(AGENT, self.original, policy)["job_valid"])
        self.post(AGENT, self.original, self.claim)
        self.assertTrue(self.post(AGENT, self.original, policy)["job_valid"])
        self.assertFalse(
            self.post(AGENT, self.original, dict(policy, source="Laptop"))["job_valid"]
        )
        self.post(AGENT, self.original, answer(source="Desktop"))
        self.assertFalse(self.post(AGENT, self.original, policy)["job_valid"])

    def test_queue_expiry_can_continue_but_claim_expiry_needs_local_evidence(self):
        msg = answer()
        self.post(AGENT, self.agent, msg)
        route = respond(msg["id"])
        self.mid = msg["id"]
        original = dict(action="continue", id=uid(), text="expired")
        self.post(route, self.phone, original)
        t = self.package.now()
        with patch.object(self.package, "now", return_value=t + 901):
            step = self.step()
            self.assertTrue(step["can_continue"])
            self.assertFalse(step["recoverable"])
            new = dict(original, id=uid(), continue_after=original["id"], text="new question")
            self.post(route, self.phone, new)
            self.assertEqual(self.post(AGENT, self.agent, self.claim)["job"]["id"], new["id"])
        with patch.object(self.package, "now", return_value=t + 1203):
            step = self.step()
            self.assertFalse(step.get("can_continue"))
            self.assertTrue(step["recoverable"])
            late = dict(action="receipt", id=new["id"], status="running")
            self.post(AGENT, self.agent, late, 409)
            self.post(AGENT, self.agent, dict(late, verified_start=True))
            self.assertEqual(self.step()["status"], "running")
            self.post(AGENT, self.agent, dict(late, status="failed", terminal=True))
            self.assertTrue(self.step()["can_continue"])

    def test_terminal_receipts_require_a_started_reply_and_keep_steers(self):
        self.receive()
        jid = self.request["id"]
        end = dict(action="receipt", id=jid, status="failed", terminal=True)
        self.post(AGENT, self.agent, end, 409)
        self.post(AGENT, self.agent, dict(end, not_submitted=True), 422)
        self.post(
            AGENT, self.agent, dict(action="receipt", id=jid, status="running", steerable=True)
        )
        self.post(
            self.route, self.phone, dict(action="steer", running_id=jid, id=uid(), text="more")
        )
        self.post(AGENT, self.agent, end)
        self.assertTrue(self.step()["can_continue"])
        nxt = dict(self.request, id=uid(), continue_after=jid, text="new")
        self.post(self.route, self.phone, dict(nxt, retry_of=jid), 422)
        self.post(self.route, self.phone, nxt)
        step = self.step()
        self.assertEqual(step["previous"][0]["steers"][0]["text"], "more")
        self.assertFalse(step["steers"])
        self.post(self.route, self.phone, self.request, 409)
        self.post(AGENT, self.agent, answer(job_id=jid), 409)
        self.assertEqual(self.post(AGENT, self.agent, self.claim)["job"]["id"], nxt["id"])


class BridgePresence(AccountFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(self.package.BRIDGES, clear=True))
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.presence = dict(source="Lab", node="ab" * 6, daemon=True, sessions={SESSION: "loaded"})
        self.claim = dict(action="claim", sessions=[], presence=self.presence)

    def list(self, phone=None, **params):
        return self.c.get(
            INBOX, headers=phone or self.phone, params=params or {"catalog": 1}
        ).json()["bridges"]

    def test_presence_without_claim_is_limited_scoped_and_transient(self):
        version = self.c.get("/api/version?bridge=1").json()
        self.assertTrue(version["bridge_presence"])
        self.assertNotIn("bridge_presence", self.c.get("/api/version").json())
        item = answer()
        self.post(AGENT, self.agent, item)
        device = self.inbox(self.phone)[0]["device"]
        chat = dict(chat=1, device=device, project="Study", session=SESSION)
        self.post(respond(item["id"]), self.phone, dict(action="continue", id=uid(), text="Next"))
        t = self.package.now()
        with patch.object(self.package, "now", return_value=t):
            self.assertIsNone(self.post(AGENT, self.agent, self.claim)["job"])
        self.assertFalse(self.list(self.owner))
        row = dict(self.presence, device=device, stamp=t, online=True)
        self.assertEqual(self.list(), [row])
        self.assertEqual(self.list(**chat), [row])
        self.assertIsNotNone(
            self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        )
        self.post(
            AGENT,
            self.agent,
            dict(
                self.claim, presence=dict(self.presence, node="45" * 6, daemon=False, sessions={})
            ),
        )
        self.assertEqual(len(self.list()), 2)
        with patch.object(self.package, "now", return_value=t + 50):
            old_nodes = self.list()
            self.assertEqual(len(old_nodes), 2)
            for old in old_nodes:
                self.assertFalse(old["online"])
                self.assertFalse(old["sessions"])
        self.post(PHONE, self.phone, dict(action="revoke", id=device))
        self.assertFalse(self.list())
        self.post(AGENT, self.agent, self.claim, 401)

    def test_legacy_source_scoping_and_hidden_sessions(self):
        self.post(AGENT, self.original, answer(source="Laptop"))
        self.post(AGENT, self.original, answer(source="Desk"))
        for name, state in (("Laptop", "saved"), ("Desk", "manual")):
            report = dict(
                self.presence, source=name, sessions={SESSION: state, "x" * 32: "unknown"}
            )
            self.post(AGENT, self.original, dict(self.claim, presence=report))
        self.assertEqual(len(self.list(self.owner)), 2)
        for name, state in (("Laptop", "saved"), ("Desk", "manual")):
            (row,) = self.list(
                self.owner, chat=1, device="owner", source=name, project="Study", session=SESSION
            )
            self.assertEqual(row["source"], name)
            self.assertEqual(row["sessions"], {SESSION: state})

    def test_presence_only_reports_visible_sessions_and_purges_expired_nodes(self):
        self.post(AGENT, self.agent, answer())
        t = self.package.now()
        report = dict(self.presence, sessions={SESSION: "saved", "z" * 32: "unknown"})
        with patch.object(self.package, "now", return_value=t):
            self.post(AGENT, self.agent, dict(self.claim, presence=report))
        self.assertEqual(self.list()[0]["sessions"], {SESSION: "saved"})
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.assertFalse(self.list()[0]["sessions"])
        with patch.object(self.package, "now", return_value=t + 901):
            self.assertFalse(self.list())

    def test_strict_wire_format_and_legacy_claim(self):
        self.post(AGENT, self.phone, self.claim, 401)
        self.post(AGENT, self.agent, dict(action="claim", sessions=[]), 422)
        self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))
        for override in (
            dict(node="node-name"),
            dict(daemon=1),
            dict(sessions={SESSION: "bogus"}),
            dict(sessions={"raw/path": "saved"}),
            dict(cwd="x"),
            dict(sessions={f"{i:032x}": "loaded" for i in range(101)}),
        ):
            self.post(
                AGENT, self.agent, dict(self.claim, presence=dict(self.presence, **override)), 422
            )
        self.assertFalse(self.list())

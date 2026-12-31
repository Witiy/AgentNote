"""A project grant opens one fresh conversation. Only its desktop chooses a thread."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, respond, uid

EPOCH = "a1" * 16
GRANT = dict(project="Study", epoch=EPOCH, access="readonly")
MODELS = [dict(model="test-1.0", efforts=["low", "high"])]


class Creation(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.assertIsNone(self.claim())
        entry = self.get(catalog=1)["create_projects"][0]
        self.scope = {k: entry[k] for k in ("device", "source", "project")}
        self.req = dict(
            action="create",
            **self.scope,
            id=uid(),
            epoch=EPOCH,
            access="readonly",
            text="Hello，独立对话",
            model="test-1.0",
            effort="low",
        )
        self.thread = dict(self.scope, session=SESSION)

    def claim(self, token=None, projects=(GRANT,), models=MODELS, source="Lab"):
        return self.post(
            AGENT,
            token or self.agent,
            dict(action="create_claim", projects=projects, source=source, models=models),
        )["job"]

    def get(self, phone=None, **kwargs):
        r = self.c.get(INBOX, headers=phone or self.phone, params=kwargs)
        self.assertEqual(r.status_code, 200)
        return r.json()

    def create(self, status=200, token=None, **kw):
        return self.post(PHONE, token or self.phone, dict(self.req, **kw), status)

    def state(self, token=None, status=200):
        return self.post(
            PHONE, token or self.phone, dict(action="create_status", id=self.req["id"]), status
        )

    def valid(self, token=None, source="Lab", project="Study"):
        return self.post(
            AGENT,
            token or self.agent,
            dict(action="policy", job_id=self.req["id"], source=source, project=project),
        )["job_valid"]

    def bind(self, status=200, token=None, **extra):
        data = dict(
            action="create_bind", source="Lab", session=SESSION, id=self.req["id"], epoch=EPOCH
        )
        return self.post(AGENT, token or self.agent, dict(data, **extra), status)

    def test_only_a_bound_verified_first_turn_allows_a_new_message(self):
        self.create()
        job = self.claim()
        end = dict(action="receipt", id=job["id"], status="failed", terminal=True)
        self.post(AGENT, self.agent, end, 409)
        self.bind()
        route = respond(job["parent_id"])
        new = dict(action="continue", continue_after=job["id"], id=uid(), text="Another task")
        self.post(route, self.phone, new, 409)
        self.post(AGENT, self.agent, dict(action="receipt", id=job["id"], status="running"))
        self.post(AGENT, self.agent, end)
        self.assertTrue(self.get(chat=1, **self.thread)["items"][0]["followup"]["can_continue"])
        self.post(route, self.phone, new)
        self.assertIsNone(self.claim())
        followup = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertEqual(followup["after_turn"], job["id"])
        self.assertEqual(followup["mode"], "reply")
        self.assertEqual(self.state()["session"], SESSION)
        self.assertTrue(
            self.post(
                AGENT,
                self.agent,
                dict(action="policy", source="Lab", project="Study", job_id=new["id"]),
            )["job_valid"]
        )

    def test_parallel_first_message_and_first_result(self):
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda _: self.create(), range(3)))
            self.assertEqual([r["status"] for r in results], ["queued"] * 3)
            jobs = [j for j in pool.map(lambda _: self.claim(), range(3)) if j]
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["text"], self.req["text"])
        self.assertEqual(job["effort"], "low")
        self.assertNotIn("session", job)
        self.assertEqual(self.create()["status"], "received")
        self.create(409, text="repeat")
        self.assertTrue(self.valid())
        self.assertFalse(self.valid(project="Other"))
        self.assertFalse(self.get(catalog=1)["catalog"])
        self.bind()
        self.bind()
        self.bind(409, session="b" * 32)
        self.assertTrue(self.valid())
        self.assertEqual(self.state()["session"], SESSION)
        self.assertEqual(self.create()["status"], "bound")
        self.assertIsNone(self.claim())
        page = self.get(catalog=1)
        self.assertFalse(page["items"])
        entry = page["catalog"][0]
        self.assertEqual(
            (entry["count"], entry["title"], entry["task"]), (0, self.req["text"], "received")
        )
        start = self.get(chat=1, **self.thread)["items"][0]
        self.assertTrue(start["mobile_start"])
        self.assertEqual(start["followup"]["text"], job["text"])
        self.assertFalse(start["can_reply"])
        self.assertEqual(start["id"], job["parent_id"])
        self.post(
            AGENT,
            self.agent,
            dict(action="receipt", id=job["id"], status="running", steerable=True),
        )
        self.assertFalse(self.valid())
        self.post(
            AGENT,
            self.agent,
            dict(
                action="heartbeat",
                source="Lab",
                tasks=[
                    dict(
                        kind="reply",
                        id=job["id"],
                        project="Study",
                        session=SESSION,
                        state="approval",
                    )
                ],
            ),
        )
        self.assertEqual(self.get(catalog=1)["catalog"][0]["task"], "approval")
        result = answer(job_id=job["id"])
        self.post(AGENT, self.agent, result)
        title = self.get()["items"][0]["notice_title"]
        self.assertNotIn(self.req["text"], title)
        self.assertEqual(title, "Lab - Study - 对话 " + SESSION[-6:])
        page = self.get(chat=1, **self.thread)
        self.assertEqual(page["conversation"]["count"], 1)
        self.assertEqual(len(page["items"]), 2)
        self.assertTrue(self.get(catalog=1)["items"][0]["can_reply"])
        self.post(respond(result["id"]), self.phone, dict(action="continue", id=uid(), text="Next"))
        again = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertEqual((again["parent_id"], again["session"]), (result["id"], SESSION))

    def test_identity_and_origin(self):
        other = self.pair(self.phone)
        other_phone = self.pair(self.phone, role="phone")
        self.create()
        self.state(other_phone, 404)
        self.create(404, other_phone)
        self.assertFalse(self.get(self.owner, catalog=1)["catalog"])
        self.create(409, self.owner)
        self.assertIsNone(self.claim(other))
        self.assertIsNotNone(self.claim())
        self.assertFalse(self.valid(other))
        self.bind(404, other)
        self.bind(404, epoch="b" * 32)
        self.assertIsNone(self.claim(self.original, source="Desk"))
        self.req.update(id=uid(), device="owner", source="Desk")
        self.create(200, self.owner)
        self.assertIsNone(self.claim(self.original, source="Laptop"))
        self.assertIsNotNone(self.claim(self.original, source="Desk"))
        self.assertFalse(self.valid(self.original, source="Laptop"))
        self.bind(404, self.original, source="Laptop")
        self.bind(200, self.original, source="Desk")
        self.post(AGENT, self.original, answer(job_id=self.req["id"], source="Laptop"), 409)
        self.post(AGENT, self.original, answer(job_id=self.req["id"], source="Desk"))

    def test_presence_expiry_no_lease_replay(self):
        t = self.package.now()
        self.create()
        with patch.object(self.package, "now", return_value=t + 21):
            self.assertIsNone(self.claim())
            self.assertEqual(self.state()["status"], "expired")
        with patch.object(self.package, "now", return_value=t + 100):
            self.assertFalse(self.get(catalog=1)["create_projects"])
            self.create(409, id=uid())
            self.claim()
            self.req.update(id=uid())
            self.create()
            self.claim()
        with patch.object(self.package, "now", return_value=t + 200):
            self.assertIsNone(self.claim())
            self.assertFalse(self.valid())
            self.bind(409)
            self.assertEqual(self.create()["status"], "expired")

    def test_revoke_and_rotate(self):
        self.create()
        self.claim()
        self.claim(projects=[])
        self.assertEqual(self.state()["status"], "failed")
        self.assertFalse(self.get(catalog=1)["create_projects"])
        self.claim()
        self.bind(409)
        for grants, models in (([dict(GRANT, epoch="b" * 32)], MODELS), ([GRANT], [])):
            self.req.update(id=uid())
            self.create()
            self.assertIsNone(self.claim(projects=grants, models=models))
            self.assertEqual(self.state()["status"], "failed")
            self.claim()
        self.req.update(id=uid())
        self.create()
        self.claim()
        self.post(PHONE, self.phone, dict(action="revoke", id=self.scope["device"]))
        self.assertEqual(self.state()["status"], "failed")
        self.assertFalse(self.get(catalog=1)["create_projects"])

    def test_pause_or_revoke_between_preflights(self):
        self.create()
        self.claim()
        for i in range(2):
            if i:
                self.req.update(id=uid())
                self.create()
                self.claim()
                self.bind()
            for step, enabled in enumerate((False, True)):
                self.post(
                    PHONE, self.phone, dict(action="mobile", revision=2 * i + step, reply=enabled)
                )
                self.assertFalse(self.valid())
                self.assertEqual(bool(self.get(catalog=1)["create_projects"]), enabled)
            if not i:
                self.bind(409)
            self.assertIsNone(self.claim())

    def test_revoke_phone_after_bind(self):
        secondary = self.pair(self.phone, role="phone")
        self.create(token=secondary)
        self.claim()
        self.bind()
        self.assertTrue(self.valid())
        self.post(
            PHONE, self.phone, dict(action="revoke", id=self.info(secondary)["current_device"])
        )
        self.assertFalse(self.valid())

    def test_access_and_model_whitelist(self):
        for invalid in (
            dict(cwd="/example"),
            dict(session=SESSION),
            dict(model=None),
            dict(proof=PROOF),
            dict(text=" "),
            dict(text="a" * 4001),
            dict(model="--arg"),
            dict(effort="custom"),
            dict(access="workspace"),
            dict(permission_mode="inherit"),
        ):
            self.create(422, **invalid)
        for invalid in (
            dict(access="workspace", proof=PROOF),
            dict(effort="medium"),
            dict(model="other"),
            dict(project="Other"),
            dict(epoch="b" * 32),
        ):
            self.create(409, **invalid)
        for projects in ([dict(GRANT, access="workspace")], [GRANT, GRANT]):
            self.post(
                AGENT, self.agent, dict(action="create_claim", projects=projects, source="Lab"), 422
            )
        for access in ("readonly", "workspace"):
            grant = dict(GRANT, access=access, key_id=KEY_ID)
            self.claim(projects=[grant])
            self.req.update(id=uid(), access=access)
            self.create(422)
            self.create(proof=PROOF)
            job = self.claim(projects=[grant])
            self.assertEqual((job["permission_mode"], job["proof"]), ("inherit", PROOF))
            fail = dict(action="receipt", id=self.req["id"], status="failed", error="校验失败")
            self.post(AGENT, self.agent, fail)
            self.post(AGENT, self.agent, fail)
            self.assertEqual(self.state()["error"], "校验失败")
            self.bind(409)

    def test_cannot_bind_existing_or_clear_running(self):
        self.post(AGENT, self.agent, answer())
        self.create()
        self.claim()
        self.bind(409)
        self.bind(session="b" * 32)
        erase = dict(self.thread, session="b" * 32, action="erase", mode="all")
        self.post(PHONE, self.phone, erase, 409)
        result = answer(session="b" * 32, job_id=self.req["id"])
        self.post(AGENT, self.agent, result)
        self.post(PHONE, self.phone, dict(erase, mode="selected", ids=[result["id"]]))
        self.assertNotIn(self.req["text"], str(self.get(catalog=1)))
        self.state(status=404)
        self.create(409)
        self.assertIsNone(self.claim())

    def test_anchor_never_resurrects_an_archived_answer(self):
        self.create()
        self.claim()
        self.bind()
        result = answer(job_id=self.req["id"])
        self.post(AGENT, self.agent, result)
        for flag in (True, False):
            self.post(PHONE, self.phone, dict(action="mark", id=result["id"], archived=flag))
            self.assertEqual(bool(self.get(catalog=1)["catalog"]), not flag)
            self.assertEqual(len(self.get(archived=flag)["items"]), 1)

    def test_empty_project_pin_and_cleanup(self):
        pin = dict(self.scope, action="project_pin", pinned=True)
        self.post(PHONE, self.phone, dict(pin, project="Elsewhere"), 404)
        self.post(PHONE, self.phone, pin)
        self.package.database.cleanup()
        self.assertTrue(self.get(catalog=1)["create_projects"][0]["project_pinned"])
        self.post(
            AGENT,
            self.agent,
            dict(
                action="history_claim",
                source="Lab",
                projects=[dict(project="Study", prompts=False)],
            ),
        )
        self.assertTrue(self.get(catalog=1)["history_projects"][0]["project_pinned"])
        self.claim(projects=[])
        self.post(PHONE, self.phone, dict(pin, pinned=False))
        self.assertFalse(self.get(catalog=1)["history_projects"][0]["project_pinned"])

"""Existing thread overrides, mixed Bridge versions, and signed model choices."""

import hmac
import json
import unittest
from unittest.mock import patch

import test_mobile_client as mobile
from test_accounts import AGENT, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond, uid

NODE = "ac" * 6
MODELS = [dict(model="lab.1", efforts=["low", "high"]), dict(model="lab.2", efforts=["ultra"])]


class FollowupModels(AccountFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(self.package.BRIDGES, clear=True))
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        note = answer()
        self.post(AGENT, self.agent, note)
        self.route = respond(note["id"])
        device = self.inbox(self.phone)[0]["device"]
        self.params = dict(chat=1, device=device, project="Study", session=SESSION)
        self.request = dict(action="continue", id=uid(), text="Next", model="lab.1", effort="high")

    def chat(self):
        return self.c.get(INBOX, headers=self.phone, params=self.params).json()

    def advertise(self, **updates):
        report = dict(
            source="Lab", node=NODE, daemon=True, sessions={SESSION: "loaded"}, models=MODELS
        )
        report.update(updates)
        self.post(AGENT, self.agent, dict(action="claim", sessions=[], presence=report))

    def claim(self, **updates):
        claim = dict(action="claim", sessions=[SESSION], **updates)
        return self.post(AGENT, self.agent, claim)["job"]

    def test_scope_and_expiry_without_create_grant(self):
        self.assertTrue(self.c.get("/api/version?bridge=1").json()["supports_followup_models"])
        self.post(self.route, self.phone, self.request, 409)
        for update in [
            dict(daemon=False),
            dict(sessions={SESSION: "manual"}),
            dict(sessions={"b" * 32: "loaded"}),
        ]:
            self.advertise(**update)
            self.assertNotIn("models", self.chat()["bridges"][0])
            self.post(self.route, self.phone, self.request, 409)
        self.advertise(sessions={SESSION: "saved"})
        self.assertEqual(self.chat()["bridges"][0]["models"], MODELS)
        directory = self.c.get(INBOX + "?catalog=1", headers=self.phone).json()
        self.assertNotIn("models", directory["bridges"][0])
        self.assertNotIn("lab.1", self.c.get(INBOX, headers=self.owner, params=self.params).text)
        with patch.object(self.package, "now", return_value=self.package.now() + 46):
            self.assertNotIn("models", self.chat()["bridges"][0])
            self.post(self.route, self.phone, self.request, 409)

    def test_only_matching_node_claims_retries_and_reports_selected_model(self):
        self.advertise()
        req = self.request
        self.post(self.route, self.phone, req)
        self.post(self.route, self.phone, req)
        self.post(self.route, self.phone, dict(req, effort="low"), 409)
        self.assertIsNone(self.claim())  # An older Bridge must not silently use defaults.
        self.assertIsNone(self.claim(model_node="1" * 12))
        job = self.claim(model_node=NODE)
        self.assertEqual((job["model"], job["effort"]), ("lab.1", "high"))
        self.assertEqual(self.chat()["items"][0]["followup"]["model"], "lab.1")
        failure = dict(action="receipt", id=req["id"], status="failed", not_submitted=True)
        self.post(AGENT, self.agent, failure)
        retry = dict(req, id=uid(), retry_of=req["id"])
        self.post(self.route, self.phone, dict(retry, model="lab.2", effort="ultra"), 409)
        self.post(self.route, self.phone, retry)
        job = self.claim(model_node=NODE)
        self.assertEqual(job["id"], retry["id"])
        self.post(AGENT, self.agent, dict(action="receipt", id=job["id"], status="running"))
        self.post(AGENT, self.agent, answer(job_id=job["id"]))
        item, original = self.chat()["items"]
        self.assertEqual((item["selected_model"], item["selected_effort"]), ("lab.1", "high"))
        self.assertNotIn("selected_model", original)

    def test_forbid_unavailable_options_or_steer_and_keep_legacy_claims(self):
        self.advertise()
        for changes, status in [
            (dict(model="other"), 409),
            (dict(effort="ultra"), 409),
            (dict(model="bad/path"), 422),
            (dict(model=None), 422),
            (dict(action="steer", running_id=uid()), 422),
        ]:
            self.post(self.route, self.phone, dict(self.request, **changes), status)
        self.post(self.route, self.phone, dict(action="continue", id=uid(), text="Next"))
        job = self.claim()
        self.assertNotIn("model", job)
        self.assertNotIn("effort", job)


class ModelBridge(unittest.TestCase):
    def test_signed_fields_cover_model_effort_and_failed_parent(self):
        row = dict(mid=uid(), session=SESSION, project_key="anp_" + "x" * 24)
        job = dict(
            id=uid(),
            text="再来一轮",
            permission_mode="inherit",
            continue_after=uid(),
            model="lab.1",
            effort="high",
        )
        fields = [
            "agentnote.inherit.v2",
            "continue",
            job["id"],
            row["mid"],
            SESSION,
            "",
            job["text"],
            job["continue_after"],
            "lab.1",
            "high",
        ]
        payload = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
        job["proof"] = hmac.digest(row["project_key"].encode(), payload, "sha256").hex()
        mobile.manage.verify_permission(row, job, "reply", None)
        for change in [
            dict(model="lab.2"),
            dict(effort="low"),
            dict(continue_after=uid()),
            dict(model=None, effort=None),
            dict(effort=None),
        ]:
            with self.assertRaises(mobile.common.AgentNoteError):
                mobile.manage.verify_permission(row, dict(job, **change), "reply", None)

    def test_recheck_local_catalog_preserve_readonly_and_never_change_steer(self):
        agent = mobile.manage.LocalCodex(None, uid())
        job = dict(id=uid(), text="next", model="lab.1", effort="high")
        row = dict(project_key=None)
        with (
            patch.object(agent, "models", return_value=[MODELS[1]]),
            self.assertRaises(mobile.common.AgentNoteError),
        ):
            agent.check_model(job)
        with self.assertRaises(mobile.common.AgentNoteError):
            mobile.manage.verify_permission(row, job, "steer", uid())
        turn = uid()
        with patch.object(agent, "call", return_value={"turn": {"id": turn}}) as call:
            agent.submit(row, job)
            params = call.call_args.kwargs
            self.assertEqual((params["model"], params["effort"]), ("lab.1", "high"))
            self.assertEqual(params["sandboxPolicy"], dict(type="readOnly", networkAccess=False))
            agent.submit(row, dict(id=uid(), text="normal"))
            self.assertNotIn("model", call.call_args.kwargs)
            self.assertNotIn("effort", call.call_args.kwargs)

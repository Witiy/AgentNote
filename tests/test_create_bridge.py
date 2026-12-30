"""Project-level first turns against a real local AgentNote and a private fake Codex."""

import hmac
import json
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

manage = mobile.manage
common = mobile.common


class CreateBridge(unittest.TestCase):
    def setUp(self):
        case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.phone = case.server()
        self.cfg = case.cfg
        self.calls = []
        self.mutate = lambda result: None
        self.fresh = str(uuid4())
        self.model = "lab-model.1"
        self.enterContext(patch.object(mobile, "handle_connection", self.daemon))

    def daemon(self, conn):
        """A new socket for each catalog refresh, first turn or recovery probe."""
        for line in conn:
            call = json.loads(line)
            self.calls.append(call)
            method, params = call["method"], call.get("params", {})
            result = {}
            if method == "initialized":
                continue
            if method == "model/list":
                common_options = dict(
                    supportedReasoningEfforts=[
                        dict(reasoningEffort=effort, description="private")
                        for effort in ("high", "high", "unavailable", "low")
                    ]
                )
                result["data"] = [
                    dict(model=self.model, **common_options),
                    dict(model="hidden", hidden=True, **common_options),
                    dict(model="private/path", **common_options),
                    dict(model=self.model, **common_options),
                ]
            if method in ("thread/start", "thread/read"):
                result = dict(
                    cwd=str(self.case.cwd),
                    thread=dict(
                        id=self.fresh,
                        cwd=str(self.case.cwd),
                        ephemeral=False,
                        turns=[],
                        status=dict(type="idle"),
                    ),
                    approvalPolicy="on-request",
                    approvalsReviewer="user",
                    sandbox=dict(
                        type="workspaceWrite"
                        if params.get("sandbox") == "workspace-write"
                        else "readOnly",
                        networkAccess=False,
                    ),
                    model=self.model,
                )
                self.mutate(result)
            if method == "turn/start":
                result = dict(turn=dict(id=self.case.next))
            if method == "thread/turns/list":
                result["data"] = [
                    dict(
                        id=self.case.next,
                        status="completed",
                        items=[
                            dict(type="userMessage", clientId=self.recovered_id),
                            dict(type="agentMessage", phase="final_answer", text="recovered"),
                        ],
                    )
                ]
            conn.send(json.dumps(dict(id=call["id"], result=result)))
            if method == "turn/start":
                conn.send(
                    json.dumps(dict(method="item/fileChange/requestApproval", id=999, params={}))
                )
                conn.send(
                    json.dumps(
                        dict(
                            method="item/completed",
                            params=dict(
                                threadId=self.fresh,
                                turnId=self.case.next,
                                item=dict(
                                    type="agentMessage", phase="final_answer", text="new result"
                                ),
                            ),
                        )
                    )
                )
                conn.send(
                    json.dumps(
                        dict(
                            method="turn/completed",
                            params=dict(
                                threadId=self.fresh,
                                turn=dict(id=self.case.next, status="completed"),
                            ),
                        )
                    )
                )

    def calls_for(self, method):
        return [item["params"] for item in self.calls if item["method"] == method]

    def inbox(self):
        return self.phone.get("/api/inbox?catalog=1").raise_for_status().json()

    def poll(self):
        return manage.BridgeWorkers(self.cfg).poll(once=True)

    def enable(self, *, inherit=False, access="readonly"):
        self.case.enable(inherit=inherit, steer=True)
        self.project = common.grant(self.cfg, str(self.case.cwd))
        with common.mobile_db() as db:
            manage.add_create_grant(db, common.profile_id(self.cfg), self.project["scope"], access)
        self.assertFalse(self.poll())
        (self.offer,) = self.inbox()["create_projects"]
        self.assertEqual(self.offer["models"], [dict(model=self.model, efforts=["low", "high"])])
        self.assertNotIn(str(self.case.cwd), str(self.offer))
        if inherit:
            self.assertNotIn(self.project["project_key"], str(self.offer))

    def post(self, **data):
        return self.phone.post("/api/preferences", json=data).raise_for_status().json()

    def queue(self, **options):
        request = {k: self.offer[k] for k in ("device", "source", "project", "epoch", "access")}
        request.update(action="create", id=str(uuid4()), text="项目独立测试 🧪", **options)
        if self.offer["key_id"] and "proof" not in options:
            fields = [
                "agentnote.create.v1",
                request["id"],
                request["project"],
                request["epoch"],
                request["access"],
                request.get("model", ""),
                request.get("effort", ""),
                request["text"],
            ]
            message = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
            request["proof"] = hmac.digest(
                self.project["project_key"].encode(), message, "sha256"
            ).hex()
        self.assertEqual(self.post(**request)["status"], "queued")
        self.recovered_id = request["id"]
        return request

    def test_readonly_new_thread_continuation_and_replay(self):
        self.enable()
        self.case.trigger()
        original = common.bindings(self.cfg)
        request = self.queue()
        self.assertTrue(self.poll())
        (start,) = self.calls_for("thread/start")
        self.assertEqual(
            start,
            dict(
                cwd=str(self.case.cwd),
                ephemeral=False,
                sandbox="read-only",
                approvalPolicy="on-request",
                approvalsReviewer="user",
            ),
        )
        (turn,) = self.calls_for("turn/start")
        self.assertEqual(turn["threadId"], self.fresh)
        self.assertEqual(turn["input"], [dict(type="text", text=request["text"])])
        self.assertEqual(turn["clientUserMessageId"], request["id"])
        self.assertEqual(turn["sandboxPolicy"], dict(type="readOnly", networkAccess=False))
        self.assertNotIn("effort", turn)
        self.assertNotIn("model", turn)
        self.assertFalse(self.calls_for("thread/resume"))
        self.assertFalse(manage.pending_tasks(self.cfg))
        session = common.session_key(self.project["scope"], self.fresh)
        self.assertEqual(self.post(**request)["session"], session)
        self.assertFalse(self.poll())
        self.assertEqual(len(self.calls_for("thread/start")), 1)
        self.assertEqual(len(self.calls_for("turn/start")), 1)
        all_rows = common.bindings(self.cfg)
        row = all_rows.pop(session)
        self.assertEqual(original, all_rows)
        self.assertEqual(row["thread"], self.fresh)
        self.assertEqual(row["turn"], self.case.next)
        self.assertEqual(len(self.inbox()["catalog"]), 2)
        self.assertNotIn(self.fresh, str(self.inbox()))
        self.phone.post(
            "/api/questions/" + row["mid"] + "/reply", json=self.case.event
        ).raise_for_status()
        with patch.object(manage, "run_job") as reply:
            self.assertTrue(self.poll())
            self.assertEqual(reply.call_args.args[2], row)

    def test_workspace_signed_choices_and_human_approval(self):
        self.enable(inherit=True, access="workspace")
        self.queue(model=self.model, effort="high", proof="0" * 64)
        self.assertTrue(self.poll())
        self.assertFalse(self.calls_for("thread/start"))
        self.queue(model=self.model, effort="high")
        self.assertTrue(self.poll())
        (start,) = self.calls_for("thread/start")
        self.assertEqual(start["model"], self.model)
        self.assertEqual(start["sandbox"], "workspace-write")
        (turn,) = self.calls_for("turn/start")
        self.assertEqual(turn["effort"], "high")
        for params in (start, turn):
            self.assertEqual(params["approvalsReviewer"], "user")
            self.assertEqual(params["approvalPolicy"], "on-request")
        self.assertEqual(
            turn["sandboxPolicy"],
            dict(
                type="workspaceWrite",
                writableRoots=[],
                networkAccess=False,
                excludeTmpdirEnvVar=True,
                excludeSlashTmp=True,
            ),
        )
        self.assertEqual(len(common.bindings(self.cfg)), 1)

    def test_signed_readonly_and_fresh_model_catalog(self):
        self.enable(inherit=True)
        self.queue(proof="1" * 64)
        self.assertTrue(self.poll())
        pool = manage.BridgeWorkers(self.cfg)
        self.assertFalse(pool.poll(once=True))
        request = self.queue(model=self.model, effort="high")
        self.model = "changed"
        pool.create_at = 0
        self.assertTrue(pool.poll(once=True))
        self.assertEqual(self.post(action="create_status", id=request["id"])["status"], "failed")
        self.assertFalse(self.calls_for("thread/start"))
        self.queue()
        self.assertTrue(self.poll())
        (turn,) = self.calls_for("turn/start")
        self.assertEqual(turn["sandboxPolicy"]["type"], "readOnly")

    def test_reject_unsafe_daemon_results_before_binding(self):
        self.enable()
        for change in (
            lambda r: r.update(approvalsReviewer="auto_review"),
            lambda r: r.update(approvalPolicy="never"),
            lambda r: r["sandbox"].update(type="dangerFullAccess"),
            lambda r: r["sandbox"].update(networkAccess=True),
            lambda r: r["thread"].update(cwd=str(self.case.home)),
            lambda r: r["thread"].update(ephemeral=True),
            lambda r: r["thread"].update(parentThreadId=self.case.thread),
            lambda r: r["thread"].update(turns=[dict(id=self.case.turn)]),
        ):
            self.mutate = change
            request = self.queue()
            self.assertTrue(self.poll())
            self.assertEqual(
                self.post(action="create_status", id=request["id"])["status"], "failed"
            )
        self.assertFalse(self.calls_for("turn/start"))
        self.assertFalse(common.bindings(self.cfg))

    def test_revoke_after_binding_and_flush_empty_catalog_once(self):
        self.enable()
        self.queue()
        original = manage.post

        def revoke(cfg, data):
            result = original(cfg, data)
            if data["action"] == "create_bind":
                with common.mobile_db() as db:
                    db.execute("DELETE FROM create_grants")
            return result

        with patch.object(manage, "post", side_effect=revoke):
            self.assertTrue(self.poll())
        self.assertEqual(len(self.calls_for("thread/start")), 1)
        self.assertFalse(self.calls_for("turn/start"))
        self.assertFalse(common.bindings(self.cfg))
        self.assertFalse(self.poll())
        self.assertFalse(self.inbox()["create_projects"])
        with patch.object(manage, "api") as api:
            self.assertFalse(self.poll())
            api.assert_not_called()

    def test_signed_fields_and_grant_generation_rechecked_before_thread(self):
        self.enable(inherit=True, access="workspace")
        self.queue(model=self.model, effort="high")
        job, row = manage.BridgeWorkers(self.cfg).claim_create(0)
        for change in (
            dict(model=None, effort=None),
            dict(effort="low"),
            dict(access="readonly"),
            dict(epoch=uuid4().hex),
            dict(text="modified"),
        ):
            with self.assertRaises(common.AgentNoteError):
                manage.run_create(self.cfg, dict(job, **change), row)
        # A complete disable / re-enable between polls must invalidate the
        # original request, even with the same account, name, path and key.
        with common.mobile_db() as db:
            db.execute("UPDATE create_grants SET create_epoch=?", (uuid4().hex,))
        with self.assertRaises(common.AgentNoteError):
            manage.run_create(self.cfg, job, row)
        self.assertFalse(self.calls_for("thread/start"))

    def test_lost_bind_ack_never_recreates_or_submits(self):
        self.enable()
        self.queue()
        job, row = manage.BridgeWorkers(self.cfg).claim_create(0)
        original = manage.post

        def lost_ack(cfg, data):
            result = original(cfg, data)
            if data["action"] == "create_bind":
                raise ConnectionError()
            return result

        with patch.object(manage, "post", side_effect=lost_ack), self.assertRaises(ConnectionError):
            manage.run_create(self.cfg, job, row)
        with self.assertRaisesRegex(common.AgentNoteError, "已处理相同"):
            manage.run_create(self.cfg, job, row)
        self.assertEqual(len(self.calls_for("thread/start")), 1)
        self.assertFalse(self.calls_for("turn/start"))
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertFalse(common.bindings(self.cfg))

    def test_start_ack_loss_exact_id_only_no_second_start(self):
        self.enable()
        request = self.queue()
        with patch.object(manage, "track_turn", side_effect=ConnectionError):
            self.assertTrue(self.poll())
        (pending,) = manage.pending_tasks(self.cfg)
        self.assertIsNone(pending["turn"])
        self.recovered_id = str(uuid4())
        self.assertTrue(self.poll())
        self.assertTrue(manage.pending_tasks(self.cfg))
        self.recovered_id = request["id"]
        self.assertTrue(self.poll())
        self.assertFalse(manage.pending_tasks(self.cfg))
        (row,) = common.bindings(self.cfg).values()
        self.assertEqual(row["turn"], self.case.next)
        self.assertEqual(len(self.calls_for("thread/start")), 1)
        self.assertEqual(len(self.calls_for("turn/start")), 1)
        self.assertFalse(self.calls_for("thread/resume"))

    def test_running_creation_shares_worker_limit_and_excludes_recovery(self):
        self.enable()
        self.queue()
        started = threading.Event()
        finish = threading.Event()

        def wait(*args):
            started.set()
            finish.wait(timeout=5)
            return "result"

        pool = manage.BridgeWorkers(self.cfg)
        with patch.object(manage.LocalCodex, "wait", side_effect=wait):
            try:
                self.assertTrue(pool.poll())
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(len(manage.pending_tasks(self.cfg)), 1)
                self.assertFalse(pool.poll())
                self.assertEqual(len(pool.workers), 1)
                with (
                    patch.object(manage, "MAX_PARALLEL", 1),
                    patch.object(pool, "claim_create") as claim,
                ):
                    self.assertFalse(pool.poll())
                    claim.assert_not_called()
            finally:
                finish.set()
                for t in pool.workers.values():
                    t.join(timeout=5)
        self.assertFalse(manage.pending_tasks(self.cfg))

    def test_old_server_backoff_and_no_requests_before_opt_in(self):
        self.case.enable()
        profile = common.profile_id(self.cfg)
        project = common.grant(self.cfg, str(self.case.cwd))
        pool = manage.BridgeWorkers(self.cfg)
        with patch.object(manage, "api", return_value=(422, {})) as api:
            self.assertIsNone(pool.claim_create(0))
            api.assert_not_called()
            with common.mobile_db() as db:
                manage.add_create_grant(db, profile, project["scope"], "readonly")
            self.assertIsNone(pool.claim_create(6))
            self.assertIsNone(pool.claim_create(10))
            self.assertIsNone(pool.claim_create(70))
            api.assert_called_once()
            self.assertIsNone(pool.claim_create(307))
            self.assertEqual(api.call_count, 2)

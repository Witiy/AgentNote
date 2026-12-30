"""Cold resume, definite pre-start failure, and metadata-only presence."""

import contextlib
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

manage, common = mobile.manage, mobile.common


class ResumeBridge(unittest.TestCase):
    def setUp(self):
        self.case = case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.calls = []
        self.read = dict(
            source="cli",
            id=case.thread,
            cwd=str(case.cwd),
            ephemeral=False,
            status=dict(type="notLoaded"),
        )
        self.resume = dict(
            thread=dict(self.read, status=dict(type="idle")),
            cwd=str(case.cwd),
            runtimeWorkspaceRoots=[str(case.cwd)],
            approvalPolicy="on-request",
            approvalsReviewer="user",
            sandbox=dict(type="readOnly", networkAccess=False),
        )
        self.latest = case.turn
        self.on_resume = lambda: None
        self.enterContext(patch.object(mobile, "handle_connection", self.peer))
        self.loaded = dict(data=[], nextCursor=None)

    def peer(self, conn):
        for raw in conn:
            msg = json.loads(raw)
            self.calls.append(msg)
            method = msg["method"]
            if method == "initialized":
                continue
            result = {}
            if method == "thread/read":
                result = dict(thread=self.read)
            elif method == "thread/loaded/list":
                result = self.loaded
            elif method == "thread/turns/list":
                result = dict(data=[dict(id=self.latest, status="completed")])
            elif method == "thread/resume":
                self.on_resume()
                result = self.resume
            elif method == "turn/start":
                result = dict(turn=dict(id=self.case.next))
            conn.send(json.dumps(dict(id=msg["id"], result=result)))
            if method == "turn/start":
                conn.send(
                    json.dumps(
                        dict(
                            method="item/completed",
                            params=dict(
                                threadId=self.case.thread,
                                turnId=self.case.next,
                                item=dict(
                                    type="agentMessage", phase="final_answer", text="continued"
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
                                threadId=self.case.thread,
                                turn=dict(id=self.case.next, status="completed"),
                            ),
                        )
                    )
                )

    def rpc(self, method):
        return [c["params"] for c in self.calls if c["method"] == method]

    def grant(self, write=False):
        with (
            patch.object(manage, "require_private_terminal"),
            patch(
                "builtins.input",
                side_effect=["00" if write else "0", "s", "WRITE" if write else "SAVE", "q"],
            ),
            contextlib.redirect_stdout(mobile.io.StringIO()),
        ):
            manage.manage_permissions()

    def set_project(self, write=False):
        self.case.enable(inherit=write)
        self.case.trigger()
        self.cfg = self.case.cfg
        self.row = next(iter(common.bindings(self.cfg).values()))
        self.route = f"/api/questions/{self.row['mid']}/reply"

    def test_offline_and_manual_then_authorize_and_retry_once(self):
        phone = self.case.server()
        self.set_project()
        workers = manage.BridgeWorkers(self.cfg, advertise=True)

        def inbox():
            return phone.get("/api/inbox?catalog=1").raise_for_status().json()

        self.assertFalse(workers.poll(once=True))
        status = inbox()["bridges"][0]
        self.assertTrue(status["daemon"])
        self.assertEqual(status["sessions"], {self.row["session"]: "manual"})
        self.assertNotIn(self.case.thread, str(status))
        self.assertNotIn(str(self.case.cwd), str(status))
        self.assertEqual(self.rpc("thread/read"), [])
        self.assertIsNone(workers.presence(workers.presence_at - 1, {}))
        phone.post(self.route, json=self.case.event).raise_for_status()
        self.assertTrue(workers.poll(once=True))
        failed = inbox()["items"][0]["followup"]
        self.assertTrue(failed["not_submitted"] and failed["retryable"], failed)
        self.assertFalse(failed["recoverable"])
        self.assertIn("已卸载", failed["error"])
        self.assertEqual(self.rpc("thread/resume"), [])
        self.grant()
        self.assertEqual(self.row["session"], next(iter(common.bindings(self.cfg))))
        workers.presence_at = 0
        self.assertFalse(workers.poll(once=True))
        self.assertEqual(inbox()["bridges"][0]["sessions"][self.row["session"]], "saved")
        retry = dict(self.case.event, id=str(uuid4()), retry_of=failed["id"])
        for _ in range(2):
            phone.post(self.route, json=retry).raise_for_status()
        self.assertTrue(workers.poll(once=True))
        self.assertFalse(workers.poll(once=True))
        result, previous = inbox()["items"]
        self.assertEqual(result["session"], self.row["session"])
        self.assertEqual(result["parent_id"], previous["id"])
        self.assertEqual(result["body"], "continued")
        self.assertEqual(len(self.rpc("thread/turns/list")), 2)
        self.assertEqual(self.rpc("thread/start"), [])
        (call,) = self.rpc("thread/resume")
        self.assertEqual(
            call,
            dict(
                threadId=self.case.thread,
                excludeTurns=True,
                sandbox="read-only",
                approvalPolicy="on-request",
                approvalsReviewer="user",
            ),
        )
        (turn,) = self.rpc("turn/start")
        self.assertEqual(turn["clientUserMessageId"], retry["id"])
        self.assertEqual(turn["sandboxPolicy"], dict(type="readOnly", networkAccess=False))

    def test_signed_workspace_cold_start_then_lost_ack_never_retry(self):
        phone = self.case.server()
        self.set_project(write=True)
        self.grant(write=True)
        self.resume["sandbox"] = dict(type="workspaceWrite", writableRoots=[str(self.case.cwd)])
        payload = dict(
            self.case.event, permission_mode="inherit", proof=mobile.sign(self.row, self.case.event)
        )
        phone.post(self.route, json=payload).raise_for_status()
        workers = manage.BridgeWorkers(self.cfg)
        with patch.object(manage, "track_turn", side_effect=ConnectionError()):
            self.assertTrue(workers.poll(once=True))
        item = phone.get("/api/inbox?id=" + self.row["mid"]).raise_for_status().json()
        self.assertFalse(item["followup"].get("retryable"))
        self.assertEqual(item["followup"]["status"], "received")
        (turn,) = self.rpc("turn/start")
        self.assertFalse(turn["sandboxPolicy"]["networkAccess"])
        self.assertTrue(turn["sandboxPolicy"]["excludeSlashTmp"])
        self.assertEqual(turn["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertEqual(turn["approvalsReviewer"], "user")
        self.assertEqual(turn["approvalPolicy"], "on-request")
        self.assertEqual(len(manage.pending_tasks(self.cfg)), 1)

    def local(self):
        self.enterContext(patch.object(mobile.hook, "api", self.case.api))
        self.case.policy["job_valid"] = True
        self.case.enable()
        mobile.hook.deliver(self.case.hook, "Stop")
        self.grant()
        self.cfg = self.case.cfg
        self.row = next(iter(common.bindings(self.cfg).values()))

    def run_blocked(self, reason):
        job = dict(
            id=str(uuid4()),
            mode="reply",
            text="check",
            project=self.row["project"],
            session=self.row["session"],
            parent_id=self.row["mid"],
        )
        with self.assertRaisesRegex(manage.BeforeSubmitError, reason):
            manage.run_job(self.cfg, job, self.row)
        self.assertEqual(self.rpc("turn/start"), [])
        self.assertFalse(manage.pending_tasks(self.cfg))

    def test_validate_before_resume_then_recheck_grant_latest_and_policy(self):
        self.local()
        for patch_data, reason in [
            ({"cwd": str(self.case.home)}, "目录"),
            ({"parentThreadId": str(uuid4())}, "子会话"),
            ({"forkedFromId": str(uuid4())}, "分叉"),
            ({"id": str(uuid4())}, "标识"),
            ({"ephemeral": True}, "临时"),
            ({"source": "unknown"}, "无法确认"),
            ({"status": {"type": "active"}}, "执行任务"),
            ({"status": {"type": "active", "activeFlags": ["waitingOnApproval"]}}, "审批"),
            ({"status": {"type": "systemError"}}, "空闲"),
        ]:
            with self.subTest(change=patch_data), patch.dict(self.read, patch_data):
                self.run_blocked(reason)
        with patch.object(manage, "node_label", return_value="f" * 12):
            self.run_blocked("节点")
        with patch.dict(self.case.policy, job_valid=False):
            self.run_blocked("已失效")
        with patch.object(self, "latest", str(uuid4())):
            self.run_blocked("回合已变化")
        self.assertEqual(self.rpc("thread/resume"), [])
        for patch_data in [
            {"sandbox": {"type": "dangerFullAccess"}},
            {"sandbox": {"type": "readOnly", "networkAccess": True}},
            {"sandbox": {"type": "readOnly", "writableRoots": ["/"]}},
            {"approvalsReviewer": "auto_review"},
            {"approvalPolicy": "never"},
            {"runtimeWorkspaceRoots": ["/"]},
            {"cwd": "/"},
        ]:
            with self.subTest(change=patch_data), patch.dict(self.resume, patch_data):
                self.run_blocked("沙箱")
        # A rejected resume can leave the thread loaded; the next attempt
        # must not silently take the less restrictive live-session path.
        with (
            patch.dict(self.read, status=dict(type="idle")),
            patch.dict(self.resume, approvalPolicy="never"),
        ):
            self.run_blocked("沙箱")
            self.assertEqual(set(self.rpc("thread/resume")[-1]), {"threadId", "excludeTurns"})
        self.on_resume = lambda: setattr(self, "latest", str(uuid4()))
        self.run_blocked("回合已变化")
        self.latest = self.case.turn

        def revoke():
            with common.mobile_db() as db:
                db.execute("DELETE FROM resume_grants")

        self.on_resume = revoke
        self.run_blocked("会话或设备已变化")
        with patch.dict(self.read, status=dict(type="idle")):
            self.run_blocked("授权已改变")

    def test_grant_changed_during_claim_cannot_widen_resume(self):
        self.local()
        with common.mobile_db() as db:
            db.execute("UPDATE resume_grants SET resume_epoch=?", (uuid4().hex,))
        self.run_blocked("授权已变化")
        self.assertFalse(self.rpc("thread/resume"))

    def test_first_authorization_after_bridge_launch_advertises_without_restart(self):
        worker = manage.BridgeWorkers(self.case.cfg, advertise=True)
        with patch.object(manage, "api", return_value=(200, dict(bridge_presence=True))) as api:
            self.assertIsNone(worker.presence(3, {}))
            api.assert_not_called()
            self.local()
            self.assertTrue(worker.presence(20, common.bindings(self.cfg))["daemon"])
            api.assert_called_once()

    def test_presence_is_bounded_private_and_never_wakes(self):
        self.local()
        rows = common.bindings(self.cfg)

        def state():
            return manage.bridge_presence(self.cfg, rows)["sessions"][self.row["session"]]

        self.loaded.update(nextCursor="more")
        self.assertEqual(state(), "unknown")
        self.loaded.update(data=[self.case.thread])
        self.assertEqual(state(), "loaded")
        with (
            patch.object(manage, "daemon", side_effect=manage.DaemonOffline()),
            patch.object(manage, "wake_daemon") as wake,
        ):
            self.assertEqual(state(), "saved")
            wake.assert_not_called()
        self.assertFalse(self.rpc("thread/resume") or self.rpc("thread/read"))
        with patch.object(manage, "api", return_value=(200, {"version": "0.9.0"})):
            self.assertIsNone(manage.BridgeWorkers(self.cfg, advertise=True).presence(10, rows))

    def test_wake_only_on_absent_endpoint_before_first_rpc(self):
        with patch.object(manage, "wake_daemon") as wake:
            with patch.object(manage, "daemon", side_effect=common.AgentNoteError("unsafe")):
                with self.assertRaisesRegex(common.AgentNoteError, "unsafe"), manage.task_daemon():
                    self.fail()
            wake.assert_not_called()
            with patch.object(
                manage,
                "daemon",
                side_effect=[manage.DaemonOffline(), contextlib.nullcontext("new")],
            ):
                with (
                    self.assertRaisesRegex(manage.DaemonOffline, "after"),
                    manage.task_daemon() as conn,
                ):
                    self.assertEqual(conn, "new")
                    raise manage.DaemonOffline("after")
            wake.assert_called_once()

    def test_old_receipt_fallback_never_retries_a_start(self):
        with (
            patch.object(manage, "api", return_value=(422, {})) as api,
            patch.object(manage, "receipt") as receipt,
        ):
            manage.report_failure(self.case.cfg, self.case.event, manage.BeforeSubmitError("busy"))
            self.assertTrue(api.call_args.args[-1]["not_submitted"])
            receipt.assert_called_once_with(self.case.cfg, self.case.event, "failed", error="busy")

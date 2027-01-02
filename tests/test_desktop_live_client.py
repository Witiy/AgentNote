"""Exercise selective observation and signed cross-client steering without a real account."""

import hashlib
import hmac
import json
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_history_connect_client as connect
import test_mobile_manage as menus

common, manage = connect.common, connect.manage


class DesktopConsent(unittest.TestCase):
    def test_old_grants_stay_off_and_only_full_preset_proposes_desktop_steering(self):
        fx = menus.ManageTests("test_runtime_status_checks_only_saved_permissions")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.assertIn("请先开启", fx.cli("1", "l", "q"))
        fx.cli("14567", "s", "INHERIT", "q")
        old = fx.row()
        self.assertIsNone(old["desktop_steer_epoch"])
        for index in range(3):
            self.assertEqual(
                manage.preset_values(index, manage.permission_settings(old))["desktop_steer"],
                index == 2,
            )
        self.assertEqual(fx.row(), old)
        fx.cli("l", "s", "SAVE", "no", "q")
        self.assertEqual(fx.row(), old)
        fx.cli("l", "s", "SAVE", "LIVE", "q")
        self.assertTrue(fx.row()["desktop_steer_epoch"])
        self.assertEqual(fx.row()["project_key"], old["project_key"])
        for key in ("4", "5", "6"):
            draft = manage.permission_settings(fx.row())
            manage.toggle_menu_item(key, draft.copy(), draft)
            self.assertFalse(draft["desktop_steer"])
        fx.cli("5", "s", "SAVE", "q")
        self.assertIsNone(fx.row()["desktop_steer_epoch"])


class DesktopConnection(unittest.TestCase):
    def setUp(self):
        hx = self.hx = connect.HistoryConnectClient(
            "test_connect_confirmed_latest_never_replays_or_promotes_history"
        )
        self.addCleanup(hx.doCleanups)
        hx.setUp()
        self.cfg, self.scope = hx.cfg, hx.row["scope"]
        self.key = "anp_" + "a" * 24
        self.epoch = uuid4().hex
        with common.mobile_db() as db:
            db.execute("UPDATE projects SET steer=1")
            db.execute("INSERT INTO inherited_grants VALUES(?,?)", (self.scope, self.key))
            db.execute("INSERT INTO progress_grants VALUES(?)", (self.scope,))
            db.execute("INSERT INTO desktop_steer_grants VALUES(?,?)", (self.scope, self.epoch))
        hx.job["live"] = True
        hx.fx.policy.update(progress_sync=True, supports_inherit=True)
        hx.fx.thread.update(status=dict(type="active", activeFlags=[]), canAcceptDirectInput=True)
        self.turn = str(uuid4())
        self.mid = manage.stop_id(self.cfg, hx.thread, self.turn)
        hx.fx.turns.insert(
            0, dict(id=self.turn, status="inProgress", startedAt=int(time.time()), items=[])
        )
        hx.reply = dict(ok=True, live_id=self.mid)
        self.sent = []

    def target(self):
        with common.mobile_db() as db:
            return db.execute("""SELECT d.*, p.project,p.cwd,l.desktop_steer_epoch FROM desktop_runs d
                JOIN projects p USING(scope) LEFT JOIN desktop_steer_grants l USING(scope)""").fetchone()

    def test_watch_exact_active_without_resuming_or_reading_prompts(self):
        hx = self.hx
        payload = hx.connect()
        self.assertEqual(payload["live_id"], self.mid)
        self.assertEqual(payload["latest_id"], hx.latest)
        self.assertTrue(payload["steerable"])
        self.assertNotIn(self.turn, str(payload))
        self.assertNotIn(self.key, str(payload))
        self.assertIsNone(hx.bound())
        target = self.target()
        self.assertEqual(target["turn"], self.turn)
        self.assertTrue(manage.progress_active(target, self.mid, "desktop"))
        hx.fx.toggle("history", "off")
        self.assertIsNone(self.target())

    def test_approval_and_unverified_input_are_observation_only(self):
        self.hx.fx.thread["status"]["activeFlags"] = ["waitingOnApproval"]
        payload = self.hx.connect()
        self.assertEqual(payload["state"], "approval")
        self.assertFalse(payload["steerable"])
        self.hx.fx.thread.update(status={"type": "active"}, canAcceptDirectInput=False)
        self.assertFalse(self.hx.connect()["steerable"])
        self.hx.fx.thread.update(canAcceptDirectInput=True)
        with common.mobile_db() as db:
            db.execute("DELETE FROM desktop_steer_grants")
        self.assertFalse(self.hx.connect()["steerable"])

    def test_missing_latest_and_inflight_revoke(self):
        original = self.hx.fx.turns[1]
        original["status"] = "interrupted"
        self.hx.connect("connect_latest")
        original["status"] = "completed"
        self.hx.on_upload = lambda: self.hx.fx.toggle("history", "off")
        manage.history_once(self.cfg)
        self.assertIsNone(self.target())

    def test_filtered_completion_closes_activity_without_copying_private_text(self):
        self.hx.connect()
        agent = manage.LocalCodex(None, self.hx.thread)
        turn = dict(
            id=self.turn,
            status="completed",
            items=[dict(type="agentMessage", phase="commentary", text="not a final answer")],
        )
        with (
            patch.object(agent, "latest_turn", return_value=turn),
            patch.object(manage, "deliver") as deliver,
        ):
            manage.finish_watch(self.cfg, self.target(), agent)
        deliver.assert_called_once()
        event, kind = deliver.call_args.args
        self.assertEqual((kind, event["turn_id"]), ("Stop", self.turn))
        self.assertIsNone(event["last_assistant_message"])

    def test_lost_connection_receipt_only_probes(self):
        def post(cfg, payload):
            result = self.hx.post(cfg, payload)
            if payload["action"] == "history_connect":
                raise OSError("lost")
            return result

        with patch.object(manage, "post", side_effect=post):
            manage.history_once(self.cfg)
        self.assertEqual(self.target()["mid"], self.mid)
        self.assertEqual(
            [p["action"] for p in self.hx.fx.messages],
            ["history_claim", "history_connect", "history_connect_status"],
        )

    def offer(self, **kw):
        job = dict(
            id=str(uuid4()),
            mode="steer",
            project="A",
            session=self.hx.session,
            text="核对摘要",
            parent_id=self.mid,
            running_id=self.mid,
            permission_mode="inherit",
        )
        fields = [
            "agentnote.inherit.v1",
            "steer",
            job["id"],
            self.mid,
            job["session"],
            self.mid,
            job["text"],
        ]
        job["proof"] = hmac.new(
            self.key.encode(),
            json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode(),
            hashlib.sha256,
        ).hexdigest()
        job.update(kw)
        return job

    def process(self, target, job, *, policy=None, lost=False):
        def post(cfg, payload):
            self.assertEqual(payload["action"], "claim")
            self.assertEqual(payload["running_id"], self.mid)
            return {"job": job}

        def submit(agent, row, offer, turn):
            self.assertEqual((agent.thread, turn), (self.hx.thread, self.turn))
            self.sent.append(offer["id"])
            if lost:
                raise OSError("dropped response")

        with (
            patch.object(manage, "post", side_effect=post),
            patch.object(manage, "receipt") as ack,
            patch.object(manage, "content_policy", side_effect=policy, return_value=(True, True)),
            patch.object(manage.LocalCodex, "submit", autospec=True, side_effect=submit),
        ):
            manage.desktop_steer(self.cfg, target)
            return ack.call_args.args[2] if ack.called else None

    def test_signed_steer_reserves_before_rpc_and_never_replays(self):
        self.hx.connect()
        row = self.target()
        first = self.offer()
        self.assertEqual(self.process(row, first), "completed")
        second = self.offer()
        self.assertEqual(self.process(row, second, lost=True), "failed")
        self.assertEqual(self.process(row, second), "failed")
        self.assertEqual(self.sent, [first["id"], second["id"]])

    def test_wrong_target_replay_approval_and_revocation_never_send(self):
        self.hx.connect()
        row = self.target()
        for mismatch in (
            dict(text="被替换"),
            dict(session="bad"),
            dict(permission_mode="readonly"),
            dict(parent_id=str(uuid4())),
            dict(running_id=str(uuid4())),
            dict(model="unknown"),
        ):
            self.assertEqual(self.process(row, self.offer(**mismatch)), "failed")
        self.hx.fx.thread["status"]["activeFlags"] = ["waitingOnApproval"]
        self.assertEqual(self.process(row, self.offer()), "failed")
        self.hx.fx.thread["status"]["activeFlags"] = []
        self.hx.fx.turns[0]["id"] = str(uuid4())
        self.assertEqual(self.process(row, self.offer()), "failed")
        self.hx.fx.turns[0]["id"] = self.turn
        self.assertEqual(
            self.process(row, self.offer(), policy=lambda *a, **kw: (True, False)), "failed"
        )

        def revoke(*args, **kw):
            with common.mobile_db() as db:
                db.execute("DELETE FROM desktop_steer_grants")
            return True, True

        self.assertEqual(self.process(row, self.offer(), policy=revoke), "failed")
        self.assertIsNone(self.process(row, self.offer()))
        self.assertFalse(self.sent)

"""Recover only a verified original phone result. Never execute a new turn."""

import json
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_history_client as history

manage, common = history.manage, history.common


def uid():
    return str(uuid4())


class HistoryRecovery(unittest.TestCase):
    def setUp(self):
        fx = self.fx = history.HistoryClient("test_explicit_consent_and_revoke_last_advertisement")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.cfg = fx.cfg
        fx.toggle()
        fx.policy.update(reply=True, supports_inherit=True)
        self.thread = fx.thread["id"]
        self.parent, self.rid = uid(), uid()
        with common.mobile_db() as db:
            db.execute("UPDATE projects SET reply=1")
        self.row = common.grant(self.cfg, str(fx.cwd))
        common.remember_turn(self.row, self.parent, self.thread, uid(), replyable=True)
        self.session = common.session_key(self.row["scope"], self.thread)
        self.turn = fx.turns[0]
        self.turn["items"][0]["clientId"] = self.rid
        self.expected = manage.stop_id(self.cfg, self.thread, self.turn["id"])
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?)",
                (self.rid, self.session, self.turn["id"], int(time.time())),
            )
        fx.job = dict(
            id=uid(),
            project="A",
            kind="recover",
            session=self.session,
            prompts=False,
            recover_id=self.rid,
            recover_parent=self.parent,
            permission_mode="readonly",
        )
        self.recorded = fx.recv
        self.enterContext(patch.object(fx, "recv", side_effect=self.recv))
        self.enterContext(patch.object(manage, "post", side_effect=self.post))
        self.on_upload = lambda: None
        self.on_chunk = lambda: None

    def recv(self, timeout):
        fx = self.fx
        msg = fx.request
        if msg["method"] == "thread/turns/list" and fx.job["kind"] == "recover":
            params = msg["params"]
            self.assertEqual(params["limit"], 1)
            self.assertEqual(params["threadId"], self.thread)
            self.assertIn(params["itemsView"], ("summary", "notLoaded"))
            return json.dumps(dict(id=msg["id"], result=dict(data=fx.turns[:1])))
        return self.recorded(timeout)

    def post(self, cfg, payload):
        result = self.fx.post(cfg, payload)
        self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode()), 32768)
        if payload["action"] == "history_part":
            self.on_chunk()
        if payload["action"] == "history_batch" and self.fx.job["kind"] == "recover":
            self.on_upload()
            return dict(ok=True, recovered_id=self.expected)
        return result

    def recover(self, error=None):
        fx = self.fx
        fx.calls.clear()
        fx.messages.clear()
        manage.history_once(self.cfg)
        self.assertTrue(
            {m["method"] for m in fx.calls}
            <= {
                "initialize",
                "initialized",
                "thread/list",
                "thread/read",
                "thread/turns/list",
            }
        )
        for private in (
            self.thread,
            self.turn["id"],
            str(fx.cwd),
            "hidden",
            "question",
            "desktop_prompt",
        ):
            self.assertNotIn(private, str(fx.messages))
        last = fx.messages[-1]
        if error:
            self.assertEqual((last["action"], last.get("error")), ("history_finish", error))
            self.assertFalse(any(m["action"] == "history_batch" for m in fx.messages))
            return
        self.assertEqual(last["action"], "history_batch")
        (entry,) = last["turns"]
        self.assertEqual((entry["id"], entry["recover_id"]), (self.expected, self.rid))
        return entry

    def bound(self):
        return common.bindings(self.cfg)[self.session]["mid"]

    def test_cold_thread_large_answer_no_replay_or_prompt(self):
        self.fx.thread["status"] = dict(type="notLoaded")
        self.turn["items"][-1]["text"] = "文" * 16000
        self.turn["items"].insert(1, dict(type="userMessage", clientId=uid()))
        self.turn.pop("startedAt")
        entry = self.recover()
        self.assertEqual(entry["chunks"], 4)
        self.assertEqual(self.bound(), self.expected)
        self.recover("no_binding")

    def test_inherited_key_and_exact_first_input(self):
        with common.mobile_db() as db:
            db.execute("INSERT INTO inherited_grants VALUES(?,?)", (self.row["scope"], "private"))
        self.fx.job.update(permission_mode="inherit", key_id="f" * 24)
        self.recover("mismatch")
        self.fx.job["key_id"] = manage.digest(b"private")[:24]
        self.turn["items"].insert(0, dict(type="userMessage", clientId=uid()))
        self.recover("mismatch")
        self.turn["items"].pop(0)
        self.fx.thread["status"] = dict(type="idle")
        entry = self.recover()
        self.assertEqual(entry["full_text"], "answer 12")
        self.assertEqual(self.bound(), self.expected)

    def test_no_guess_from_newer_running_failed_or_sensitive_turns(self):
        self.fx.turns.insert(0, history.turn(15))
        self.recover("newer_turn")
        self.fx.turns.pop(0)
        self.turn["status"] = "inProgress"
        self.recover("not_ready")
        self.turn["status"] = "interrupted"
        self.recover("not_completed")
        self.turn["status"] = "completed"
        self.turn["items"][-1]["text"] = "sk-" + "e" * 48
        self.recover("no_answer")
        self.assertEqual(self.bound(), self.parent)

    def test_recheck_after_chunks_and_no_stale_binding(self):
        self.turn["items"][-1]["text"] = "文" * 15000
        self.on_chunk = lambda: self.fx.turns.insert(0, history.turn(21))
        self.recover("newer_turn")
        self.assertEqual(self.bound(), self.parent)

    def test_must_have_original_binding_run_and_permission(self):
        self.fx.job["recover_id"] = uid()
        self.recover("no_run")
        self.fx.job.update(recover_id=self.rid, recover_parent=uid())
        self.recover("no_binding")
        self.fx.job.update(recover_parent=self.parent)
        self.fx.policy["reply"] = False
        self.recover("access")
        self.fx.policy["reply"] = True
        with common.mobile_db() as db:
            db.execute("UPDATE runs SET session=?", ("f" * 64,))
        self.recover("no_run")
        self.assertEqual(self.bound(), self.parent)

    def test_ack_cannot_overwrite_newer_live_turn(self):
        latest = uid()
        self.on_upload = lambda: common.remember_turn(
            self.row, latest, self.thread, uid(), replyable=True
        )
        self.recover()
        self.assertEqual(self.bound(), latest)

    def test_restart_after_lost_ack_only_probes(self):
        def interrupted():
            raise SystemExit()

        self.on_upload = interrupted
        with self.assertRaises(SystemExit):
            self.recover()
        self.assertEqual(self.bound(), self.parent)
        self.fx.job = None
        with (
            patch.object(
                manage, "heartbeat", return_value=dict(result_ids={self.rid: self.expected})
            ) as probe,
            patch.object(manage, "daemon") as daemon,
        ):
            self.assertFalse(manage.BridgeWorkers(self.cfg).poll(once=True))
            manage.history_once(self.cfg)
            manage.history_once(self.cfg)
            probe.assert_called_once()
            self.assertTrue(probe.call_args.kwargs["probe"])
            daemon.assert_not_called()
        self.assertEqual(self.bound(), self.expected)

    def test_ordinary_sync_links_prior_reply_without_rebinding_or_duplicating_input(self):
        self.fx.toggle("prompts")
        self.fx.turns.insert(0, history.turn(13))
        latest = uid()
        common.remember_turn(self.row, latest, self.thread, self.fx.turns[0]["id"], replyable=True)
        fresh, recovered, other, *_ = self.fx.request_job(
            prompts=True, past_replies=[self.rid, uid()]
        )
        self.assertEqual(fresh["desktop_prompt"], "question 13")
        self.assertEqual(recovered["past_reply_id"], self.rid)
        self.assertNotIn("desktop_prompt", recovered)
        self.assertNotIn("prompt_truncated", recovered)
        self.assertNotIn("past_reply_id", other)
        self.turn["items"][0]["clientId"] = uid()
        self.assertNotIn("past_reply_id", self.fx.request_job(past_replies=[self.rid])[1])
        self.assertEqual(self.bound(), latest)

    def test_verified_interruption_reports_only_terminal_state_and_keeps_binding(self):
        self.fx.job["verify_terminal"] = True
        self.fx.thread["status"] = dict(type="idle")
        for state in ("failed", "interrupted"):
            self.fx.thread["status"] = dict(type="systemError" if state == "failed" else "idle")
            self.turn["status"] = state
            self.recover("not_completed")
            self.assertTrue(self.fx.messages[-1]["terminal"])
            self.assertEqual(self.bound(), self.parent)
        self.turn["items"][0]["clientId"] = uid()
        self.recover("mismatch")
        self.assertNotIn("terminal", self.fx.messages[-1])

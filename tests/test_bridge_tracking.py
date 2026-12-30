"""Long phone tasks, recovery and desktop activity with the real HTTP service."""

import contextlib
import json
import os
import sqlite3
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

manage = mobile.manage
common = mobile.common


class Tracking(unittest.TestCase):
    def setUp(self):
        case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.phone = case.server()
        self.cfg = case.cfg
        case.enable()
        case.trigger()
        self.row = next(iter(common.bindings(self.cfg).values()))
        self.turn = case.next
        self.jid = case.event["id"]

    def queue(self):
        self.phone.post(
            "/api/questions/" + self.row["mid"] + "/reply", json=self.case.event
        ).raise_for_status()

    def item(self):
        return self.phone.get("/api/inbox?catalog=1").raise_for_status().json()

    def starts(self):
        return [
            msg
            for msg in map(json.loads, (self.case.home / "proxy.log").read_text().splitlines())
            if msg.get("method") == "turn/start"
        ]

    def snapshot(self, peer, method, **params):
        # A restarted Bridge may only inspect the identified turn.
        if method == "initialize":
            return {}
        self.assertEqual(params["threadId"], self.row["thread"])
        if method == "thread/read":
            self.assertFalse(params["includeTurns"])
            return dict(
                thread=dict(id=self.row["thread"], cwd=self.row["cwd"], status=dict(type="idle"))
            )
        self.assertEqual(method, "thread/turns/list")
        return dict(
            data=[
                dict(
                    id=self.turn,
                    status="completed",
                    items=[
                        dict(type="userMessage", clientId=self.jid),
                        dict(type="agentMessage", phase="final_answer", text="recovered answer"),
                    ],
                )
            ]
        )

    def interrupt(self, lost_ack=False):
        self.queue()
        if lost_ack:
            stop = patch.object(manage, "track_turn", side_effect=ConnectionError())
        else:
            stop = patch.object(manage.LocalCodex, "wait", side_effect=ConnectionError())
        with stop:
            manage.BridgeWorkers(self.cfg).poll(once=True)
        (pending,) = manage.pending_tasks(self.cfg)
        self.assertEqual(pending["turn"], None if lost_ack else self.turn)
        self.assertEqual(len(self.starts()), 1)
        self.assertEqual(
            self.item()["items"][0]["followup"]["status"], "received" if lost_ack else "running"
        )

    def resume(self):
        with patch.object(manage.LocalCodex, "call", autospec=True, side_effect=self.snapshot):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertEqual(len(self.starts()), 1)

    def test_verified_end_preserves_original_and_continues_once_in_place(self):
        self.verified_continuation("interrupted")

    def test_loaded_system_error_requires_verified_failed_turn(self):
        agent = manage.LocalCodex(None, self.row["thread"])
        info = dict(id=self.row["thread"], cwd=self.row["cwd"], status=dict(type="systemError"))
        with self.assertRaises(common.AgentNoteError):
            agent.check_thread(info, self.row)
        agent.failed_turn = (self.turn, self.jid)
        with (
            patch.object(
                agent,
                "latest_turn",
                return_value=dict(
                    id=str(uuid4()),
                    status="failed",
                    items=[dict(type="userMessage", clientId=self.jid)],
                ),
            ),
            self.assertRaises(common.AgentNoteError),
        ):
            agent.check_thread(info, self.row)
        self.verified_continuation("failed")

    def verified_continuation(self, status):
        self.interrupt()
        request = dict(
            self.case.event, id=str(uuid4()), text="What was finished?", continue_after=self.jid
        )
        new_turn = str(uuid4())
        real_rpc = manage.LocalCodex.call

        def rpc(peer, method, **params):
            if method == "thread/turns/list":
                return dict(
                    data=[
                        dict(
                            id=self.turn,
                            status=status,
                            items=[dict(type="userMessage", clientId=self.jid)],
                        )
                    ]
                )
            reply = real_rpc(peer, method, **params)
            if status == "failed" and method in ("thread/read", "thread/resume"):
                reply["thread"]["status"] = dict(type="systemError")
            return reply

        with patch.object(manage.LocalCodex, "call", autospec=True, side_effect=rpc):
            manage.BridgeWorkers(self.cfg).poll(once=True)
            self.assertFalse(manage.pending_tasks(self.cfg))
            failed = self.item()["items"][0]["followup"]
            self.assertTrue(failed["can_continue"])
            self.assertEqual(len(self.starts()), 1)
            for _ in range(2):
                self.phone.post(
                    "/api/questions/" + self.row["mid"] + "/reply", json=request
                ).raise_for_status()
            with patch.dict("os.environ", TEST_NEXT=new_turn):
                manage.BridgeWorkers(self.cfg).poll(once=True)
        starts = self.starts()
        self.assertEqual(
            [s["params"]["clientUserMessageId"] for s in starts], [self.jid, request["id"]]
        )
        self.assertEqual(starts[-1]["params"]["input"][0]["text"], request["text"])
        self.assertTrue(all(s["params"]["threadId"] == self.row["thread"] for s in starts))
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]]["turn"], new_turn)
        self.assertEqual(self.item()["items"][-1]["followup"]["previous"][0]["id"], self.jid)

    def test_terminal_anchor_must_be_latest_and_match_first_user_message(self):
        agent = manage.LocalCodex(None, self.row["thread"])
        agent.failed_turn = (self.turn, self.jid)
        original = dict(
            id=self.turn, status="failed", items=[dict(type="userMessage", clientId=self.jid)]
        )
        for change in (
            dict(id=str(uuid4())),
            dict(status="completed"),
            dict(status="inProgress"),
            dict(items=[]),
            dict(items=[dict(type="userMessage", clientId=str(uuid4())), *original["items"]]),
        ):
            with (
                patch.object(agent, "latest_turn", return_value=dict(original, **change)),
                self.assertRaises(common.AgentNoteError),
            ):
                agent.check_latest(self.row)

    def test_reconnect_does_not_repeat_prompt(self):
        self.interrupt()
        self.resume()
        self.assertEqual(manage.pending_tasks(self.cfg), [])
        current, previous = self.item()["items"]
        self.assertEqual(previous["followup"]["status"], "completed")
        self.assertEqual(current["body"], "recovered answer")
        self.assertEqual(current["parent_id"], self.row["mid"])
        self.assertFalse(manage.BridgeWorkers(self.cfg).poll(once=True))
        self.assertEqual(len(self.starts()), 1)

    def test_start_ack_missing_requires_exact_client_message_id(self):
        self.interrupt(lost_ack=True)
        original = self.jid
        self.jid = str(uuid4())
        self.resume()
        self.assertEqual(len(self.item()["items"]), 1)
        self.assertEqual(len(manage.pending_tasks(self.cfg)), 1)
        self.jid = original
        self.resume()
        self.assertEqual(len(self.item()["items"]), 2)
        self.assertFalse(manage.pending_tasks(self.cfg))

    def expire_receipt(self):
        with (
            contextlib.closing(sqlite3.connect(self.case.home / "data/messages.sqlite3")) as db,
            db,
        ):
            db.execute("UPDATE an_jobs SET updated=updated-310,created_at=created_at-310")
        self.assertEqual(self.item()["items"][0]["followup"]["status"], "expired")

    def lose_running_receipt(self):
        self.queue()
        with patch.object(manage, "receipt", side_effect=ConnectionError()):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        (task,) = manage.pending_tasks(self.cfg)
        self.assertEqual(task["turn"], self.turn)
        self.expire_receipt()

    def test_lost_running_receipt_after_claim_timeout(self):
        self.lose_running_receipt()
        self.resume()
        current, prior = self.item()["items"]
        self.assertEqual(prior["followup"]["status"], "completed")
        self.assertEqual(current["body"], "recovered answer")
        self.assertFalse(manage.pending_tasks(self.cfg))

    def test_expired_receipt_cannot_adopt_a_different_turn_or_block_the_session(self):
        self.lose_running_receipt()
        self.turn = str(uuid4())
        self.resume()
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertEqual(self.item()["items"][0]["followup"]["status"], "expired")

    def test_expired_submission_without_matching_client_id_releases_tracking(self):
        self.interrupt(lost_ack=True)
        self.expire_receipt()

        def later_input(peer, method, **params):
            result = self.snapshot(peer, method, **params)
            if "data" in result:
                # Only a later steer carries the ID. Never adopt this turn.
                result["data"][0]["items"].insert(
                    0, dict(type="userMessage", clientId=str(uuid4()))
                )
            return result

        with patch.object(manage.LocalCodex, "call", autospec=True, side_effect=later_input):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertEqual(len(self.starts()), 1)
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertEqual(len(self.item()["items"]), 1)

    def test_expired_submission_recovers_by_exact_first_client_id(self):
        self.interrupt(lost_ack=True)
        self.expire_receipt()
        self.resume()
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertEqual(self.item()["items"][0]["body"], "recovered answer")

    def test_duplicate_stop_keeps_latest_binding(self):
        # Simulate a v0.9.1 database, complete with its original binding.
        with common.mobile_db() as db:
            db.execute("DROP TABLE delivered_turns")
            db.execute("DROP TABLE pending_media")
        self.case.trigger(turn_id=self.turn, last_assistant_message="B")
        latest = common.bindings(self.cfg)[self.row["session"]]
        self.assertEqual(latest["turn"], self.turn)
        self.case.trigger()
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]], latest)
        # Older servers don't mark duplicate notifications stale.
        with patch.object(mobile.hook, "notify", return_value="silent"):
            mobile.hook.deliver(self.case.hook, "Stop")
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]], latest)

    def test_filtered_phone_result_keeps_parent_for_recovery(self):
        self.queue()
        notify = mobile.hook.notify

        def disable_stop(cfg, payload):
            self.phone.post(
                "/api/preferences",
                json=dict(action="mobile", rules=[dict(project="Study", levels={"stop": "off"})]),
            ).raise_for_status()
            return notify(cfg, payload)

        with patch.object(mobile.hook, "notify", side_effect=disable_stop):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertEqual(len(self.starts()), 1)
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]], self.row)
        self.assertEqual(len(self.item()["items"]), 1)

    def test_unsubmitted_job_does_not_suppress_desktop_hook(self):
        self.queue()
        with patch.dict(os.environ, TEST_FAIL="busy"):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertFalse(self.starts())
        self.case.trigger(hook_event_name="UserPromptSubmit", turn_id=self.turn, prompt="test")
        with common.mobile_db() as db:
            self.assertEqual(db.execute("SELECT turn FROM desktop_runs").fetchone()[0], self.turn)

    def test_recover_after_100_newer_chats(self):
        self.interrupt()
        with common.mobile_db() as db:
            for _ in range(100):
                thread = str(uuid4())
                db.execute(
                    "INSERT INTO bindings VALUES(?,?,?,?,?,?)",
                    (
                        common.session_key(self.row["scope"], thread),
                        self.row["scope"],
                        thread,
                        str(uuid4()),
                        str(uuid4()),
                        self.row["updated"] + 1,
                    ),
                )
        self.assertNotIn(self.row["session"], common.bindings(self.cfg))
        self.resume()
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertEqual(self.item()["items"][0]["body"], "recovered answer")

    def test_never_take_later_answer(self):
        self.interrupt()
        self.turn = str(uuid4())
        self.resume()
        self.assertEqual(self.item()["items"][0]["followup"]["status"], "failed")
        self.assertFalse(manage.pending_tasks(self.cfg))

    def test_revoked_binding_cannot_recover(self):
        self.interrupt()
        self.case.mobile("disable")
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.assertFalse(manage.BridgeWorkers(self.cfg).poll(once=True))
        self.assertEqual(len(self.item()["items"]), 1)

    def test_lost_upload_ack_restores_binding_without_second_publish(self):
        self.queue()
        with patch.object(mobile.hook, "remember_turn", side_effect=ConnectionError()):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertTrue(manage.pending_tasks(self.cfg))
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]]["mid"], self.row["mid"])
        with patch.object(manage, "send_turn") as send:
            manage.BridgeWorkers(self.cfg).poll(once=True)
            send.assert_not_called()
        current, previous = self.item()["items"]
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]]["mid"], current["id"])
        self.assertEqual(previous["followup"]["result_id"], current["id"])
        self.assertEqual(len(self.starts()), 1)
        self.assertFalse(manage.pending_tasks(self.cfg))

    def test_long_wait_verified_heartbeats_and_approval(self):
        self.interrupt()
        clock = SimpleNamespace(now=0)
        peer = manage.LocalCodex(None, self.row["thread"])

        def read(deadline):
            clock.now = deadline
            if clock.now >= 7301:
                peer.events.append(("message", self.turn, "done"))
                peer.events.append(("turn", self.turn, "completed"))

        def latest(row):
            return dict(
                id=self.turn, status="inProgress"
            ), "approval" if clock.now <= 60 else "running"

        sent = []

        def send(cfg, tasks):
            self.assertEqual(cfg, self.cfg)
            sent.extend(tasks)
            if len(sent) <= 2:
                result = manage.api(
                    cfg[0],
                    "/api/messages",
                    cfg[1],
                    dict(action="heartbeat", source=cfg[2], tasks=tasks),
                )
                self.assertEqual(result, (200, {"active": [self.jid]}))
                self.assertEqual(self.item()["catalog"][0]["task"], tasks[0]["state"])
            return {"active": [self.jid]}

        with (
            patch.object(manage, "time", SimpleNamespace(monotonic=lambda: clock.now)),
            patch.object(manage, "heartbeat", side_effect=send),
            patch.object(peer, "snapshot", side_effect=latest),
            patch.object(peer, "read", side_effect=read),
        ):
            self.assertEqual(peer.wait(self.cfg, self.row, dict(id=self.jid), self.turn), "done")
        self.assertEqual(len(sent), 121)
        self.assertNotIn(self.row["thread"], str(sent))

    def test_desktop_without_prompt_and_exact_turn(self):
        self.case.trigger(hook_event_name="UserPromptSubmit", turn_id=self.turn, prompt="private")
        with patch.object(
            manage.LocalCodex,
            "snapshot",
            return_value=(dict(id=self.turn, status="inProgress"), "approval"),
        ):
            manage.observe_desktop(self.cfg)
        data = self.item()
        self.assertNotIn("private", str(data))
        self.assertEqual(data["catalog"][0]["task"], "approval")
        with (
            patch.object(
                manage.LocalCodex,
                "snapshot",
                return_value=(dict(id=str(uuid4()), status="inProgress"), "running"),
            ),
            patch.object(manage, "heartbeat") as send,
        ):
            manage.observe_desktop(self.cfg)
            send.assert_not_called()
        self.case.trigger(turn_id=self.turn)
        with common.mobile_db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM desktop_runs").fetchone()[0], 0)
        self.assertEqual(self.item()["catalog"][0]["task"], "completed")

    def test_desktop_failure_without_hook_closes_exact_activity_and_progress(self):
        self.case.mobile("progress", "on", confirm="PROGRESS")
        self.case.trigger(hook_event_name="UserPromptSubmit", turn_id=self.turn, prompt="private")
        with common.mobile_db() as db:
            db.execute("UPDATE desktop_runs SET started=started-700")
            self.assertTrue(db.execute("SELECT 1 FROM progress_runs").fetchone())
        self.assertEqual(self.item()["catalog"][0]["task"], "running")
        with patch.object(
            manage.LocalCodex, "snapshot", return_value=(dict(id=self.turn, status="failed"), None)
        ):
            with (
                patch.object(manage, "post", side_effect=ConnectionError()),
                self.assertRaises(ConnectionError),
            ):
                manage.observe_desktop(self.cfg)
            manage.observe_desktop(self.cfg)
        self.assertEqual(self.item()["catalog"][0]["task"], "failed")
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM desktop_runs").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM progress_runs").fetchone())

    def test_parallel_distinct_sessions_and_no_second_claim_on_busy_session(self):
        self.queue()
        self.case.trigger(session_id=str(uuid4()), turn_id=str(uuid4()))
        other = self.item()["items"][0]
        self.phone.post(
            "/api/questions/" + other["id"] + "/reply", json=dict(self.case.event, id=str(uuid4()))
        ).raise_for_status()
        started = threading.Event()
        release = threading.Event()
        finished = []

        def worker(cfg, job, row):
            if job["id"] == self.jid:
                started.set()
                release.wait(timeout=8)
            finished.append(row["session"])

        pool = manage.BridgeWorkers(self.cfg)
        with patch.object(manage, "run_job", side_effect=worker):
            try:
                self.assertTrue(pool.poll())
                self.assertTrue(started.wait(timeout=2))
                self.assertTrue(pool.poll())
                pool.workers[other["session"]].join(timeout=2)
                self.assertEqual(finished, [other["session"]])
                with patch.object(manage, "post", return_value={"job": None}) as claim:
                    pool.poll()
                    self.assertNotIn(self.row["session"], claim.call_args.args[1]["sessions"])
            finally:
                release.set()
                for thread in pool.workers.values():
                    thread.join(timeout=3)
        self.assertEqual(finished, [other["session"], self.row["session"]])

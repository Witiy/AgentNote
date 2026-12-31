"""Codex native RPC approvals with a temporary project, a fake socket and signed replies."""

import hmac
import json
import time
import unittest
from collections import deque
from contextlib import nullcontext
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

common, hook, manage = mobile.common, mobile.hook, mobile.manage
COMMAND = "item/commandExecution/requestApproval"
FILE = "item/fileChange/requestApproval"


def amendment(tokens):
    return {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": tokens}}


class NativeApproval(unittest.TestCase):
    def setUp(self):
        fx = self.fx = mobile.MobileTests("test_roundtrip")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        fx.policy.update(
            supports_inherit=True, supports_approvals=True, supports_native_approvals=True
        )
        self.enterContext(patch.object(hook, "api", self.relay))
        fx.enable(inherit=True)
        project = common.grant(fx.cfg, str(fx.cwd))
        scope = project["scope"]
        self.key = project["project_key"].encode()
        self.row = dict(
            scope=scope,
            session=common.session_key(scope, fx.thread),
            project=project["project"],
            cwd=str(fx.cwd),
            thread=fx.thread,
            turn=fx.turn,
            epoch=uuid4().hex,
        )
        with common.mobile_db() as db:
            db.execute("INSERT INTO approval_grants VALUES(?,?)", (scope, self.row["epoch"]))
        self.command = (
            "PYTHONPATH=src OMP_NUM_THREADS=4 python3 -u scripts/train.py --device cuda:1"
        )
        self.tokens = ["PYTHONPATH=src", "OMP_NUM_THREADS=4", "python3", "-u", "scripts/train.py"]
        self.params = dict(
            threadId=fx.thread,
            turnId=fx.turn,
            itemId="run",
            environmentId="local",
            cwd=str(fx.cwd),
            command=self.command,
            reason="可以用空闲的 GPU 运行任务吗？",
            availableDecisions=["accept", amendment(self.tokens), "cancel"],
            proposedExecpolicyAmendment=self.tokens,
        )
        self.rpc = dict(id=6, method=COMMAND, params=self.params)
        self.flags = ["waitingOnApproval"]
        self.latest = fx.turn
        self.items = []
        self.vote = "allow"
        self.change = lambda action: None
        self.polls = 0
        self.ack = True
        self.enterContext(patch.object(manage, "daemon", lambda: nullcontext(self)))
        self.enterContext(patch.object(manage.time, "sleep", return_value=None))

    def enable_prefix(self):
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO prefix_grants VALUES(?,?,?)",
                (self.row["scope"], self.row["epoch"], uuid4().hex),
            )

    def send(self, frame):
        """Enforce the read-only subscription contract, including which thread is attached."""
        obj = json.loads(frame)
        method = obj.get("method")
        if not method:
            self.answers.append(obj)
            return
        if method == "initialized":
            return
        params = obj["params"]
        if method != "initialize":
            self.assertEqual(params["threadId"], self.fx.thread)
        result = {}
        if method == "initialize":
            self.assertIs(params["capabilities"]["requiredHumanApproval"], True)
        elif method in ("thread/read", "thread/resume"):
            status = dict(type="active", activeFlags=self.flags)
            result["thread"] = dict(id=self.fx.thread, cwd=str(self.fx.cwd), status=status)
            if method == "thread/resume":
                self.assertEqual(params, dict(threadId=self.fx.thread, excludeTurns=True))
                result["approvalsReviewer"] = "user"
                self.frames.append(self.rpc)
        elif method == "thread/turns/list":
            result["data"] = [dict(id=self.latest, status="inProgress")]
        elif method == "thread/items/list":
            self.assertEqual(params["turnId"], self.fx.turn)
            result["data"] = self.items
        else:
            self.fail(f"Unexpected RPC {method}")
        self.frames.append(dict(id=obj["id"], result=result))

    def recv(self, timeout):
        if not self.frames:
            raise TimeoutError()
        return json.dumps(self.frames.popleft())

    def relay(self, url, path, token, payload):
        action = payload.get("action")
        if action == "approval_request":
            self.request = payload
            return 200, dict(state="waiting")
        if action in ("approval_poll", "approval_close"):
            req = self.request
            self.assertEqual(payload["id"], req["id"])
            self.change(action)
            if action == "approval_close":
                self.closed = payload["handled"]
                return 200, dict(ok=self.ack)
            self.polls += 1
            if self.polls == 1:
                return 200, dict(state="waiting")
            fields = ["agentnote.approval.v2", req["reject"]]
            if "prefix" in req:
                fields.append(req["prefix"])
            fields.extend(req[k] for k in ("id", "session", "project", "tool", "command", "reason"))
            data = json.dumps([*fields, self.vote], ensure_ascii=False, separators=(",", ":"))
            proof = hmac.digest(self.key, data.encode(), "sha256").hex()
            return 200, dict(state="decided", decision=self.vote, proof=proof)
        return self.fx.api(url, path, token, payload)

    def review(self):
        self.frames, self.answers = deque(), []
        self.polls = 0
        self.request = self.closed = None
        self.fx.messages.clear()
        manage.review_native(self.fx.cfg, self.row)
        return self.answers

    def test_two_wakeups_for_unsupported_item_share_one_notice_id(self):
        self.params["environmentId"] = "remote"
        self.review()
        first = self.fx.messages[-1]["id"]
        self.review()
        self.assertEqual(first, self.fx.messages[-1]["id"])
        self.params["itemId"] = "next"
        self.review()
        self.assertNotEqual(first, self.fx.messages[-1]["id"])

    def test_old_service_never_receives_native_operation(self):
        self.fx.policy.pop("supports_native_approvals")
        self.assertEqual(self.review(), [])
        self.assertIsNone(self.request)
        self.assertNotIn(self.command, str(self.fx.messages))

    def test_new_event_during_approval_rescans_same_turn(self):
        pending = []
        handled = []

        def turn(cfg, row):
            handled.append(row["turn"])
            if len(handled) == 1:
                for _ in range(2):
                    manage.schedule_review(cfg, self.row, row["turn"], fresh=True)
            return True

        key = self.row["scope"], self.row["session"], self.row["turn"]
        with (
            patch.object(manage.threading, "Thread") as worker,
            patch.object(manage, "review_native", turn),
        ):
            worker.side_effect = lambda **kw: pending.append(kw["target"]) or unittest.mock.Mock()
            manage.schedule_review(self.fx.cfg, self.row, self.fx.turn)
            self.assertEqual(len(pending), 1)
            pending.pop()()
            self.assertNotIn(key, manage._reviewing)
            self.assertEqual(handled, [self.fx.turn, self.fx.turn])
            manage.schedule_review(self.fx.cfg, self.row, self.fx.turn)
            self.assertFalse(pending)
            manage.schedule_review(self.fx.cfg, self.row, self.fx.turn, fresh=True)
            pending.pop()()
            self.assertEqual(len(handled), 3)
            manage.forget_review(self.row, self.fx.turn)

    def test_single_use_and_prefix_require_separate_grants(self):
        for vote, result in (("allow", "accept"), ("deny", "cancel")):
            self.vote = vote
            self.assertEqual(self.review(), [dict(id=6, result=dict(decision=result))])
            self.assertTrue(self.closed)
            self.assertEqual(self.request["command"], self.command)
            self.assertEqual(self.request["reason"], self.params["reason"])
            self.assertNotIn("prefix", self.request)
            for private in (self.fx.thread, self.fx.turn, self.key.decode(), str(self.fx.cwd)):
                self.assertNotIn(private, str(self.request))
        self.vote = "prefix"
        self.assertEqual(self.review(), [])
        self.assertFalse(self.closed)
        self.enable_prefix()
        self.assertEqual(self.review(), [dict(id=6, result=dict(decision=amendment(self.tokens)))])
        self.assertEqual(self.request["prefix"], self.tokens)

    def test_still_waiting_on_same_request_after_five_minutes(self):
        now = time.monotonic()

        def advance(action):
            nonlocal now
            if action == "approval_poll" and not self.polls:
                now += 300

        self.change = advance
        with patch.object(manage.time, "monotonic", side_effect=lambda: now):
            self.assertEqual(self.review(), [dict(id=6, result=dict(decision="accept"))])
            self.assertEqual(self.polls, 2)

    def test_only_the_exact_offered_rule_is_selectable(self):
        self.enable_prefix()
        project = manage.native_grant(self.fx.cfg, self.row)
        for tokens in ([], ["x"] * 65, [""], ["x\r"], ["x" * 2001], ["--password=sensitive"]):
            with self.subTest(tokens=tokens):
                params = dict(
                    self.params,
                    proposedExecpolicyAmendment=tokens,
                    availableDecisions=["accept", "decline", amendment(tokens)],
                )
                self.assertIsNone(manage.native_prefix(project, dict(self.rpc, params=params)))
        for change in (dict(kind="humanCommand"), dict(proposedExecpolicyAmendment=["python3"])):
            with patch.dict(self.params, change):
                self.assertIsNone(manage.native_prefix(project, self.rpc))
        with common.mobile_db() as db:
            db.execute("UPDATE approval_grants SET approval_epoch=?", (uuid4().hex,))
        self.assertIsNone(manage.native_grant(self.fx.cfg, self.row))
        self.assertIsNone(manage.approval_grant(self.fx.cfg, self.row["cwd"])["prefix_epoch"])

    def test_scope_session_and_turn_must_still_match(self):
        for field in ("scope", "project", "session", "epoch", "thread", "cwd"):
            with self.subTest(field=field):
                row = dict(self.row, **{field: str(uuid4())})
                self.assertIsNone(manage.native_grant(self.fx.cfg, row))
        for flags, turn in (([], self.fx.turn), (self.flags, self.fx.next)):
            self.flags, self.latest = flags, turn
            self.assertEqual(self.review(), [])
            self.assertIsNone(self.request)
            self.assertFalse(self.fx.messages)

    def test_unsupported_approvals_only_report_a_generic_desktop_notice(self):
        for change in (
            dict(networkApprovalContext={}),
            dict(additionalPermissions={}),
            dict(environmentId="remote"),
            dict(availableDecisions=["accept"]),
            dict(availableDecisions=["acceptForSession", "decline"]),
            dict(command="echo --password=sensitive"),
            dict(cwd=str(self.fx.home)),
            dict(threadId=self.fx.next),
            dict(turnId=self.fx.next),
        ):
            with self.subTest(change=change), patch.dict(self.params, change):
                self.assertEqual(self.review(), [])
                self.assertIsNone(self.request)
                (notice,) = [m for m in self.fx.messages if m.get("category") == "permission"]
                self.assertNotIn(self.params["command"], str(notice))
                self.assertNotIn(self.params["reason"], str(notice))

    def test_file_review_requires_one_exact_in_progress_diff(self):
        self.rpc = dict(
            method=FILE,
            id="file",
            params=dict(threadId=self.fx.thread, turnId=self.fx.turn, itemId="patch"),
        )
        edit = dict(kind=dict(type="update"), path="readme", diff="-done\n+完成")
        item = dict(id="patch", type="fileChange", status="inProgress", changes=[edit])
        entry = dict(turnId=self.fx.turn, item=item)
        self.items = [entry]
        self.vote = "deny"
        self.assertEqual(self.review(), [dict(id="file", result=dict(decision="decline"))])
        self.assertEqual(self.request["command"], 'update  "readme"\n-done\n+完成')
        for items in (
            [],
            [entry, entry],
            [dict(entry, turnId=self.fx.next)],
            [dict(entry, item=dict(item, status="completed"))],
        ):
            self.items = items
            self.assertEqual(self.review(), [])
            self.assertIsNone(self.request)

    def test_terminal_resolution_or_replay_during_final_ack_cannot_be_answered(self):
        for action in ("approval_poll", "approval_close"):

            def resolve(phase):
                if phase == action:
                    params = dict(threadId=self.fx.thread, requestId=6)
                    self.frames.extend(
                        [dict(method="serverRequest/resolved", params=params), self.rpc]
                    )

            self.change = resolve
            self.assertEqual(self.review(), [])
            self.assertIs(self.closed, action == "approval_close")

    def test_completed_item_changed_request_or_new_turn_cancels_pending_answer(self):
        done = dict(
            threadId=self.fx.thread,
            turnId=self.fx.turn,
            item=dict(id="run", type="commandExecution"),
        )
        for event in (
            dict(method="item/completed", params=done),
            dict(self.rpc, params=dict(self.params, command="echo replaced")),
            None,
        ):

            def change(phase):
                if phase == "approval_poll":
                    if event:
                        self.frames.append(event)
                    else:
                        self.latest = self.fx.next

            self.change = change
            self.assertEqual(self.review(), [])
            self.assertIs(self.closed, False)

    def test_revocation_or_failed_close_blocks_the_decision(self):
        self.ack = False
        self.assertEqual(self.review(), [])
        self.ack = True

        def revoke(action):
            if action == "approval_close":
                with common.mobile_db() as db:
                    db.execute("DELETE FROM approval_grants")

        self.change = revoke
        self.assertEqual(self.review(), [])
        self.assertTrue(self.closed)

    def test_stale_or_other_node_listener_does_not_intercept_hook(self):
        cfg = self.fx.cfg
        profile = common.profile_id(cfg)
        node, now = hook.listener_node(), int(time.time())
        for host, stamp, expected in (
            (node, now - 60, False),
            ("other", now, False),
            (node, now, True),
        ):
            with common.mobile_db() as db:
                db.execute(
                    "INSERT OR REPLACE INTO approval_listeners VALUES(?,?,?)",
                    (profile, host, stamp),
                )
            self.assertIs(hook.signal_native(cfg, self.fx.hook), expected)
            with common.mobile_db() as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM approval_signals").fetchone()[0], int(expected)
                )

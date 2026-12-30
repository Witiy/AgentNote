"""Opt-in activity observations over the real local protocol and isolated HTTP app."""

import argparse
import contextlib
import io
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile
from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond

manage = mobile.manage
common = mobile.common


def step(text="已核对样本数量。"):
    return dict(kind="commentary", text=text)


def commentary(text, **kw):
    return dict(type="agentMessage", phase="commentary", text=text, **kw)


def identifier():
    return str(uuid4())


class RunProgressAPI(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.other = self.pair(self.phone)
        self.mid = self.post(AGENT, self.agent, answer())["id"]
        item = self.inbox(self.phone)[0]
        self.scope = {k: item[k] for k in ("device", "project", "session", "source")}
        self.activity = dict(
            action="activity",
            source="demo",
            project="Study",
            session=SESSION,
            id=identifier(),
            state="running",
            prompt_allowed=False,
        )
        self.task = dict(
            kind="desktop",
            project="Study",
            session=SESSION,
            id=self.activity["id"],
            progress=[step()],
        )

    def send(self, status=200, sender=None, **kw):
        body = dict(action="heartbeat", source="demo", tasks=[self.task], progress_only=True)
        return self.post(AGENT, sender or self.agent, {**body, **kw}, status)

    def chat(self, **kwargs):
        return (
            self.c.get(INBOX, params=dict(self.scope, chat=1, **kwargs), headers=self.phone)
            .raise_for_status()
            .json()
        )

    def test_desktop_bound_to_exact_turn_only_in_chat_and_removed_with_answer(self):
        self.assertEqual(self.send()["progress_received"], [])
        self.post(AGENT, self.agent, self.activity)
        for sender in (self.other, self.original):
            self.assertFalse(self.send(sender=sender)["progress_received"])
        for change in (dict(project="Other"), dict(session="b" * 32), dict(id=identifier())):
            self.assertFalse(self.send(tasks=[dict(self.task, **change)])["progress_received"])
        for bad in (
            [],
            [step()] * 13,
            [step("x" * 181)],
            [dict(kind="tool", text="raw command")],
            [dict(kind="reasoning", text="private")],
            [step("/do/not/share")],
            [step("我的密码在这里")],
            [dict(step(), arguments="hidden")],
        ):
            self.send(422, tasks=[dict(self.task, progress=bad)])
        self.send(422, probe=True)
        self.send(422, tasks=[dict(self.task, state="approval")])
        self.assertNotIn("pending_progress", self.chat())
        result = self.send()
        self.assertEqual(result["progress_received"], [self.activity["id"]])
        self.send()
        current = self.chat()
        self.assertEqual(len(current["pending_progress"]), 1)
        self.assertIsNone(current["conversation"]["last_heartbeat"])
        self.assertNotIn("pending_progress", self.chat(before=self.mid))
        self.assertNotIn(step()["text"], str(self.inbox(self.phone)))
        self.assertNotIn(step()["text"], str(current["conversation"]))
        self.assertEqual(len(self.inbox(self.phone)), 1)
        for n in range(2):
            self.send(tasks=[dict(self.task, progress=[step(str(i + n * 10)) for i in range(10)])])
        self.assertEqual(
            [s["text"] for s in self.chat()["pending_progress"]], list(map(str, range(8, 20)))
        )
        final = answer(id=self.task["id"])
        self.post(AGENT, self.agent, final)
        self.assertFalse(self.send()["progress_received"])
        data = self.chat()
        self.assertNotIn("pending_progress", data)
        self.assertEqual(data["items"][0]["progress"][-1]["text"], "19")
        self.assertTrue(data["items"][0]["can_reply"])
        self.assertNotIn("progress", self.inbox(self.phone)[0])
        self.assertNotIn(
            "progress", self.c.get(INBOX, params={"id": final["id"]}, headers=self.phone).json()
        )
        self.post(
            PHONE, self.phone, dict(self.scope, action="erase", mode="selected", ids=[final["id"]])
        )
        self.assertFalse(self.send()["progress_received"])
        self.assertNotIn("progress", self.chat()["items"][0])

    def start_reply(self):
        jid = identifier()
        self.post(respond(self.mid), self.phone, dict(id=jid, action="continue", text="下一步"))
        job = self.post(AGENT, self.agent, dict(action="claim", sessions=[SESSION]))["job"]
        self.assertTrue(job["progress_sync"])
        self.task.update(kind="reply", id=jid)
        self.assertFalse(self.send()["progress_received"])
        self.post(AGENT, self.agent, dict(action="receipt", status="running", id=jid))
        return jid

    def test_owner_sources_and_newer_turns_do_not_share_progress(self):
        self.agent = self.original
        self.post(AGENT, self.original, self.activity)
        self.assertFalse(self.send(source="Remote")["progress_received"])
        self.assertTrue(self.send()["progress_received"])
        params = dict(chat=1, device="owner", project="Study", session=SESSION, source="demo")
        view = self.c.get(INBOX, headers=self.owner, params=params).raise_for_status().json()
        self.assertIsNone(view["pending_input"])
        self.assertEqual(view["pending_progress"][0]["text"], step()["text"])
        self.post(AGENT, self.original, dict(self.activity, id=identifier()))
        self.assertFalse(self.send()["progress_received"])
        view = self.c.get(INBOX, headers=self.owner, params=params).raise_for_status().json()
        self.assertNotIn("pending_progress", view)

    def test_rollback_writes_without_progress_cannot_reuse_or_orphan_steps(self):
        # v0.7.3 writes the new turn ID and terminal job status without
        # touching the columns added by v0.8. Preserve that write contract.
        self.post(AGENT, self.agent, self.activity)
        self.assertTrue(self.send()["progress_received"])
        current = identifier()
        with self.package.connect(True) as db:
            db.execute("UPDATE an_activity SET mid=? WHERE mid=?", (current, self.activity["id"]))
        self.assertNotIn("pending_progress", self.chat())
        self.post(AGENT, self.agent, answer(id=current))
        self.assertNotIn("progress", self.chat()["items"][0])
        self.mid = current
        jid = self.start_reply()
        self.assertTrue(self.send()["progress_received"])
        with self.package.connect(True) as db:
            db.execute("UPDATE an_jobs SET status='completed' WHERE id=?", (jid,))
            self.assertIsNone(
                db.execute("SELECT progress FROM an_jobs WHERE id=?", (jid,)).fetchone()[0]
            )

    def test_phone_approval_is_independent_of_status_and_attaches_to_result(self):
        jid = self.start_reply()
        self.send(progress_only=False, tasks=[dict(self.task, state="approval")])
        data = self.chat()
        self.assertEqual(data["conversation"]["task"], "approval")
        self.assertEqual(data["pending_progress"][0]["text"], step()["text"])
        self.assertNotIn("progress", data["items"][0])
        with patch.object(self.package, "now", return_value=self.package.now() + 45):
            self.send(tasks=[dict(self.task, progress=[step("新的进展")])])
            current = self.chat()
        self.assertEqual(current["conversation"]["task"], "approval")
        self.assertEqual(
            data["conversation"]["last_heartbeat"], current["conversation"]["last_heartbeat"]
        )
        self.post(AGENT, self.agent, answer(job_id=jid))
        result = self.chat()
        self.assertNotIn("pending_progress", result)
        self.assertEqual(result["items"][0]["progress"], current["pending_progress"])
        self.assertNotIn("progress", result["items"][1])
        self.assertEqual(result["items"][1]["followup"]["status"], "completed")

    def test_phone_pause_resume_preserves_veto_for_whole_turn(self):
        self.start_reply()
        self.send()
        for value in (False, True):
            self.post(PHONE, self.phone, dict(action="organize", id=self.mid, prompt_sync=value))
            self.assertNotIn("pending_progress", self.chat())
            self.assertFalse(self.send()["progress_received"])
        self.post(AGENT, self.agent, answer(job_id=self.task["id"]))
        self.assertNotIn("progress", self.chat()["items"][0])

    def test_switch_full_sync_off_drops_desktop_progress_and_ignores_late_packets(self):
        self.post(AGENT, self.agent, self.activity)
        self.send()
        for enabled in (False, True):
            prefs = self.c.get(PHONE + "?mobile=1", headers=self.phone).json()
            self.post(PHONE, self.phone, dict(prefs, action="mobile", sync=enabled))
            self.assertNotIn("pending_progress", self.chat())
            self.assertFalse(self.send()["progress_received"])
        self.post(AGENT, self.agent, dict(self.activity, state="interrupted"))
        self.assertFalse(self.send()["progress_received"])
        newer = dict(self.activity, id=identifier())
        self.post(AGENT, self.agent, newer)
        self.assertFalse(self.send()["progress_received"])
        self.task["id"] = newer["id"]
        self.assertTrue(self.send()["progress_received"])
        self.post(PHONE, self.phone, dict(action="revoke", id=self.scope["device"]))
        self.assertNotIn("pending_progress", self.chat())
        self.send(401)

    def test_deadline_cannot_be_extended_by_progress(self):
        self.start_reply()
        clock = self.package.now()
        with patch.object(self.package, "now", return_value=clock + 86300):
            self.assertTrue(self.send()["progress_received"])
        with patch.object(self.package, "now", return_value=clock + 86405):
            self.assertFalse(self.send()["progress_received"])
            data = self.chat()
            self.assertNotIn("pending_progress", data)
            self.assertEqual(data["conversation"]["task"], "expired")


class RunProgressBridge(unittest.TestCase):
    def setUp(self):
        case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.phone = case.server()
        case.enable()
        case.trigger()
        self.cfg = case.cfg
        self.row = next(iter(common.bindings(self.cfg).values()))

    def toggle(self, mode="on", confirm="PROGRESS"):
        with (
            patch.object(manage, "require_private_terminal"),
            patch("builtins.input", return_value=confirm),
        ):
            manage.mobile_project(argparse.Namespace(operation="progress", mode=mode))

    def chat(self):
        return (
            self.phone.get(
                INBOX,
                params=dict(chat=1, device="owner", project="Study", session=self.row["session"]),
            )
            .raise_for_status()
            .json()
        )

    def test_real_socket_commentary_kept_separate_from_final_answer(self):
        self.toggle(confirm="no")
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM progress_grants").fetchone())
        self.toggle()
        self.assertEqual(common.bindings(self.cfg)[self.row["session"]], self.row)
        self.phone.post(respond(self.row["mid"]), json=self.case.event).raise_for_status()
        manage.BridgeWorkers(self.cfg).poll(once=True)
        item = self.chat()["items"][0]
        self.assertEqual(item["full_text"], "mobile result")
        self.assertEqual([r["text"] for r in item["progress"]], ["never share"])
        self.assertTrue(item["can_reply"])
        self.assertNotIn("never share", self.phone.get(INBOX + "?catalog=1").text)
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM progress_runs").fetchone())

    def test_desktop_read_only_sampling_dedup_and_revocation(self):
        self.toggle()
        self.case.trigger(
            hook_event_name="UserPromptSubmit", turn_id=self.case.next, prompt="hidden prompt"
        )
        sent = {}
        turn = self.case.next

        def call(peer, method, **params):
            if method == "initialize":
                return {}
            self.assertEqual(method, "thread/items/list")
            self.assertEqual(params["threadId"], self.row["thread"])
            self.assertEqual(params["turnId"], turn)
            self.assertEqual(params["limit"], 12)
            return dict(
                data=[
                    dict(
                        turnId=turn,
                        item=dict(
                            type="commandExecution",
                            command="hidden command",
                            aggregatedOutput="hidden output",
                        ),
                    ),
                    dict(turnId=turn, item=commentary("正在核对表格。")),
                    dict(turnId=turn, item=dict(type="reasoning", text="hidden reasoning")),
                    dict(turnId=identifier(), item=commentary("hidden other turn")),
                ]
            )

        with (
            patch.object(
                manage.LocalCodex,
                "snapshot",
                return_value=(dict(id=turn, status="inProgress"), "running"),
            ),
            patch.object(manage.LocalCodex, "call", autospec=True, side_effect=call) as calls,
            patch.object(manage, "heartbeat", wraps=manage.heartbeat) as post,
        ):
            manage.observe_desktop(self.cfg, refresh=False, sent=sent)
            data = self.chat()
            self.assertEqual(
                [s["text"] for s in data["pending_progress"]], ["正在核对表格。", "执行命令"]
            )
            self.assertNotIn("hidden", str(post.call_args_list))
            self.assertNotIn(turn, str(post.call_args_list))
            manage.observe_desktop(self.cfg, refresh=False, sent=sent)
            self.assertEqual(post.call_count, 1)
            manage.observe_desktop(self.cfg, refresh=True, sent=sent)
            self.assertNotIn("progress", post.call_args.args[1][0])
            self.toggle("off")
            self.toggle()
            self.assertNotIn("pending_progress", self.chat())
            calls.reset_mock()
            manage.observe_desktop(self.cfg, refresh=False, sent=sent)
            calls.assert_not_called()
        self.case.trigger(turn_id=turn)
        self.assertNotIn("progress", self.chat()["items"][0])

    def test_legacy_daemon_or_missing_opt_in_never_breaks_status(self):
        self.case.trigger(hook_event_name="UserPromptSubmit", turn_id=self.case.next)
        self.toggle()
        with patch.object(manage, "daemon") as daemon:
            manage.observe_desktop(self.cfg, refresh=False)
            daemon.assert_not_called()
        other = identifier()
        self.case.trigger(hook_event_name="UserPromptSubmit", turn_id=other)
        with (
            patch.object(
                manage.LocalCodex,
                "snapshot",
                return_value=(dict(id=other, status="inProgress"), "running"),
            ),
            patch.object(manage, "progress_page", side_effect=common.AgentNoteError("unsupported")),
            patch.object(manage, "heartbeat", wraps=manage.heartbeat) as post,
        ):
            manage.observe_desktop(self.cfg, refresh=False)
            post.assert_not_called()
            manage.observe_desktop(self.cfg)
            self.assertNotIn("progress", post.call_args.args[1][0])
        data = self.chat()
        self.assertEqual(data["conversation"]["task"], "running")
        self.assertNotIn("pending_progress", data)


class RunStepFiltering(unittest.TestCase):
    def test_summary_fallback_requires_exact_active_turn_and_public_phase(self):
        turn = identifier()
        agent = manage.LocalCodex(None, SESSION)
        for tid, status, item, expected in (
            (turn, "inProgress", commentary("校对中"), [step("校对中")]),
            (turn, "completed", commentary("旧轮"), []),
            (identifier(), "inProgress", commentary("新轮"), []),
            (turn, "inProgress", dict(type="agentMessage", text="不明阶段"), []),
            (turn, "inProgress", dict(type="reasoning", text="未公开"), []),
        ):
            latest = dict(id=tid, status=status, items=[dict(type="userMessage"), item])
            with patch.object(
                agent, "call", side_effect=[common.AgentNoteError(), {"data": [latest]}]
            ) as call:
                self.assertEqual(manage.progress_page(agent, turn), expected)
                self.assertEqual(call.call_args.args[0], "thread/turns/list")
                self.assertEqual(call.call_args.kwargs["itemsView"], "summary")

    def test_started_tool_shows_only_category_before_completion(self):
        from unittest.mock import Mock

        turn = identifier()
        conn = Mock()
        agent = manage.LocalCodex(conn, SESSION)
        agent.progress = manage.ReplyProgress(None, None, identifier())
        for thread, item in (
            (identifier(), dict(type="webSearch")),
            (SESSION, commentary("未完成")),
            (SESSION, dict(type="commandExecution", command="private")),
        ):
            conn.recv.return_value = json.dumps(
                dict(method="item/started", params=dict(threadId=thread, turnId=turn, item=item))
            )
            agent.read(0)
        self.assertEqual(list(agent.progress.pending), [(turn, dict(kind="tool", text="执行命令"))])
        self.assertFalse(agent.events)

    def test_private_data_and_nonfinal_phases_never_enter_progress(self):
        for item in (
            commentary("Bearer " + "q" * 40),
            commentary("查看 /tmp/hidden"),
            commentary("raw credentials", moderation={"moderated": True}),
            commentary("hidden", moderation={"moderated": False, "display": {"mode": "hide"}}),
            commentary("hidden", delivery="async"),
            commentary("ssh host.example"),
            commentary("正在执行git status"),
            commentary("请检查本地token值"),
            dict(type="reasoning", text="private"),
            dict(type="functionCallOutput", output="private"),
            dict(type="agentMessage", text="ambiguous"),
            dict(type="agentMessage", phase="final_answer", text="answer"),
        ):
            self.assertIsNone(manage.progress_step(item))
        self.assertEqual(len(manage.progress_step(commentary("测" * 500))["text"]), 180)
        self.assertEqual(
            manage.progress_step(dict(type="mcpToolCall", arguments="private", server="private")),
            dict(kind="tool", text="调用工具"),
        )

    def test_flood_coalesces_and_legacy_rejection_does_not_break_heartbeat(self):
        row = dict(session=SESSION, project="Study")
        jid = identifier()
        cfg = ("https://example.org", "test", "demo")
        state = manage.ReplyProgress(cfg, row, jid)
        turn = identifier()
        with (
            patch.object(manage, "verify_tracking"),
            patch.object(manage, "progress_active", return_value=True),
            patch.object(manage, "heartbeat", return_value={"progress_received": [jid]}) as send,
        ):
            state.observe(turn, commentary("开始"))
            state.flush(turn)
            for n in range(100):
                state.observe(turn, commentary(f"进展 {n}"))
                state.flush(turn)
            self.assertEqual(send.call_count, 1)
            state.flush(turn, final=True)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(len(send.call_args.args[1][0]["progress"]), 12)
        with patch.object(manage, "api", side_effect=[(422, {}), (200, {"active": [jid]})]) as api:
            task = dict(manage.task_ref(row, jid, "reply", "running"), progress=[step()])
            self.assertEqual(manage.heartbeat(cfg, [task]), {"active": [jid]})
            self.assertNotIn("progress", api.call_args.args[3]["tasks"][0])
        for batch in manage.heartbeat_batches([dict(task, progress=[step("🌿" * 180)] * 12)] * 40):
            self.assertLess(
                len(
                    json.dumps(
                        dict(tasks=batch, action="heartbeat", source="x" * 40), ensure_ascii=False
                    ).encode()
                ),
                32768,
            )

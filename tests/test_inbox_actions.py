"""Check mobile cleanup on real SQLite, with no live delivery."""

import sqlite3
from contextlib import closing

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond, uid
from test_server import message, subscription


class InboxActions(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.scope = dict(
            project="Study", source="Lab", device=self.info(self.phone)["devices"][-1]["id"]
        )

    def get(self, **params):
        response = self.c.get(INBOX, headers=self.phone, params=params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def action(self, name, status=200, **kwargs):
        return self.post(PHONE, self.phone, dict(action=name, **kwargs), status)

    def send(self, item):
        return self.post(AGENT, self.agent, item)["id"]

    def test_all_pages_read_pending_preserved_and_account_isolated(self):
        pending = message("ask")
        self.send(pending)
        self.post(AGENT, self.original, pending)
        archived = self.send(answer())
        self.action("mark", id=archived, archived=True)
        with closing(sqlite3.connect(self.home / "messages.sqlite3")) as db, db:
            db.executemany(
                """INSERT INTO guest_messages SELECT uid,?,source,'notify',title,body,
                options,created_at,NULL,NULL,request_hash FROM guest_messages WHERE id=?""",
                [(uid(), pending["id"]) for _ in range(201)],
            )
        self.assertEqual(len(self.inbox(self.phone)), 200)
        self.post(PHONE, self.agent, dict(action="read_all"), 401)
        self.assertEqual(self.action("read_all")["count"], 202)
        self.assertEqual(self.action("read_all")["count"], 0)
        self.assertTrue(all(r["read"] for r in self.inbox(self.phone)))
        self.assertFalse(self.inbox(self.owner)[0]["read"])
        self.assertFalse(self.get(archived=1)["items"][0]["read"])
        self.assertEqual(self.action("read_all", archived=True)["count"], 1)
        self.action("dismiss", 409, id=pending["id"])
        self.post(respond(pending["id"]), self.phone, dict(answer="yes"))
        self.action("dismiss", id=pending["id"])
        self.assertEqual(
            self.c.get("/api/questions/" + pending["id"], headers=self.agent).json()["answer"],
            "yes",
        )

    def test_dismiss_preserves_chat_and_new_events(self):
        mid = self.send(answer())
        self.action("dismiss", id=mid)
        self.action("dismiss", id=mid)
        self.assertEqual(self.inbox(self.phone), [])
        self.assertTrue(self.get(id=mid)["dismissed"])
        (row,) = self.get(catalog=1)["catalog"]
        self.assertEqual(row["unread"], 0)
        (record,) = self.get(chat=1, session=SESSION, **self.scope)["items"]
        self.assertTrue(record["can_reply"])
        self.assertEqual(record["full_text"], "Long answer")
        first = self.send(message("notify"))
        self.action("dismiss", id=first)
        second = self.send(message("notify"))
        self.assertEqual([m["id"] for m in self.inbox(self.phone)], [second])
        self.post(PHONE, self.owner, dict(action="dismiss", id=second), 404)

    def test_delete_chat_requires_fresh_confirmation(self):
        item = answer()
        self.send(item)
        args = dict(mode="delete", session=SESSION, **self.scope)
        self.action("erase", 422, **args)
        revision = self.get(catalog=1)["catalog"][0]["erase_revision"]
        self.send(answer())
        self.action("erase", 409, revision=revision, **args)
        revision = self.get(catalog=1)["catalog"][0]["erase_revision"]
        self.assertEqual(self.action("erase", revision=revision, **args)["count"], 2)
        self.assertEqual(self.get(catalog=1)["catalog"], [])
        self.assertEqual(self.post(AGENT, self.agent, item)["status"], "suppressed")

    def test_project_includes_archive_and_grants_but_not_other_device(self):
        grant = dict(
            action="history_claim", source="Lab", projects=[dict(project="Study", prompts=True)]
        )
        self.post(AGENT, self.agent, grant)
        self.send(answer())
        archived = self.send(answer(session="b" * 32))
        self.action("mark", id=archived, archived=True)
        self.send(message("notify", project="Study"))
        other = self.pair(self.phone)
        keep = self.post(AGENT, other, answer())["id"]
        review = self.action("review_project", **self.scope)
        self.assertEqual((review["count"], review["notices"]), (2, 1))
        self.send(answer())
        self.action("delete_project", 409, revision=review["revision"], **self.scope)
        review = self.action("review_project", **self.scope)
        self.action("delete_project", revision=review["revision"], **self.scope)
        self.assertEqual([r["id"] for r in self.inbox(self.phone)], [keep])
        self.assertEqual(self.get(archived=1)["items"], [])
        self.post(AGENT, self.agent, grant)
        self.assertFalse(self.get(catalog=1)["history_projects"])
        self.send(answer())
        self.assertTrue(self.get(catalog=1)["history_projects"])

    def test_project_busy_rolls_back_all_chats(self):
        mid = self.send(answer())
        self.post(respond(mid), self.phone, dict(action="continue", id=uid(), text="More"))
        self.send(answer(session="z" * 32))
        review = self.action("review_project", **self.scope)
        self.action("delete_project", 409, revision=review["revision"], **self.scope)
        self.assertEqual(len(self.get(catalog=1)["catalog"]), 2)

    def test_summary_preserves_signs_and_omits_code(self):
        summary = self.package.push.summary
        self.assertEqual(summary("已完成：**-3.2%**，下降 4 例。"), "-3.2%，下降 4 例。")
        self.assertEqual(
            summary("已完成。\n```\n失败 12 项\n```\n[报告](https://example.org/private) 已生成。"),
            "报告 已生成。",
        )
        self.assertEqual(summary("ok\n令牌：sensitive\n请确认 3 个样本"), "请确认 3 个样本")
        self.assertLessEqual(len(summary("很长" * 8000, 120)), 120)

    def test_final_sections_and_retry_outcomes(self):
        summary = self.package.push.summary
        self.assertEqual(summary("可以。保持默认设置即可。"), "可以。保持默认设置即可。")
        self.assertEqual(
            summary("首次下载失败。第二次下载失败。最终 12 个文件通过校验。"),
            "最终 12 个文件通过校验。",
        )
        self.assertEqual(
            summary(
                "## 总结\n第一次失败。\n## 三、核心结论\n**全部通过**。\n## 下一步\n请确认文件。"
            ),
            "全部通过。",
        )
        self.assertEqual(
            summary("Error: 12 failed.\n**TL;DR:** All files passed.\n### Notes\nPlease confirm."),
            "All files passed.",
        )
        self.assertEqual(
            summary("请确认 3 件事。\n```\n## 最终结论\n虚构内容\n```\n**总结：** 2 项未通过。"),
            "2 项未通过。",
        )
        self.assertEqual(
            summary("## 总结\nAPI_KEY: sensitive\n> 请确认失败。\n下载速度为 3.5 MB/s。"),
            "下载速度为 3.5 MB/s。",
        )
        self.assertEqual(
            summary("可以直接读取现有结果。\n\n## 原理\n" + "第 2 步失败。" * 60),
            "可以直接读取现有结果。",
        )
        self.assertLessEqual(len(summary("总结：" + "好" * 119990)), 120)

    def test_shared_title_and_late_summary_for_each_turn(self):
        sub = subscription()
        sub["endpoint"] += "-turns"
        self.post("/api/subscribe", self.phone, sub)
        settings = self.c.get(PHONE + "?mobile=1", headers=self.phone).json()
        rule = dict(project="Study", levels=dict(stop="push"))
        self.action("mobile", **dict(settings, preview="summary", rules=[rule]))
        first = self.send(answer(body="下载检查"))
        self.action("organize", id=first, title="下载进度")
        text = "此前 2 个文件失败。\n" + "背景。" * 5000 + "\n## 总结\n12 个文件均已通过校验。"
        mid = uid()
        for i in range(0, len(text), 5000):
            self.post(
                AGENT,
                self.agent,
                dict(
                    action="chunk",
                    id=mid,
                    project="Study",
                    index=i // 5000,
                    text=text[i : i + 5000],
                ),
            )
        self.send(answer(id=mid, body=text[:179] + "…", full_text=None, chunks=4))
        expected = "Lab - Study - 下载进度"
        self.assertEqual(self.push.call_args.args[-1], (expected, "12 个文件均已通过校验。"))
        self.assertEqual(self.get(id=mid)["full_text"], text)
        latest = self.send(answer(body="总结：报告已保存。", full_text="总结：报告已保存。"))
        self.assertEqual(self.push.call_args.args[-1], (expected, "报告已保存。"))
        rows = {r["id"]: r for r in self.get()["items"]}
        self.assertEqual({r["notice_title"] for r in rows.values()}, {expected})
        self.assertEqual(rows[mid]["body"], "12 个文件均已通过校验。")
        self.assertEqual(rows[latest]["body"], "报告已保存。")
        self.action("organize", id=latest, title="更名后")
        self.assertEqual(self.get(id=first)["notice_title"], "Lab - Study - 更名后")
        other = self.send(answer(project="Elsewhere", body="独立主题"))
        self.assertEqual(self.get(id=other)["notice_title"], "Lab - Elsewhere - 独立主题")

    def test_notice_title_isolation_and_private_names(self):
        a = answer(source="A", body="A topic")
        b = answer(source="B", body="B topic")
        for item in [a, b]:
            self.post(AGENT, self.original, item)
        self.post(PHONE, self.owner, dict(action="organize", id=a["id"], title="安装"))
        owner = {x["id"]: x["notice_title"] for x in self.inbox(self.owner)}
        self.assertEqual(owner[a["id"]], "A - Study - 安装")
        self.assertEqual(owner[b["id"]], "B - Study - B topic")
        mid = self.send(answer(body="另一个账号", desktop_prompt="私人输入", prompt_allowed=True))
        self.assertEqual(self.get(id=mid)["notice_title"], "Lab - Study - 另一个账号")
        self.action("organize", id=mid, title="token: private")
        self.assertNotIn("private", self.get(id=mid)["notice_title"])

    def test_notification_summary_and_privacy(self):
        self.post("/api/subscribe", self.phone, subscription())
        settings = self.c.get(PHONE + "?mobile=1", headers=self.phone).json()
        rule = dict(project="Study", levels=dict(stop="push"))
        text = (
            "已完成。\n## 结果\n```bash\nrm sample\n```\n"
            + "这是一些背景。" * 32
            + "\n**12 个样本通过检查。**\n请确认剩余 2 个样本的名称。"
        )
        settings = self.action("mobile", **dict(settings, rules=[rule]))
        mid = self.send(answer(body=text[:179] + "…", full_text=text))
        self.assertIsNone(self.push.call_args.args[-1])
        body = self.get(id=mid)["body"]
        self.assertIn("12 个样本", body)
        self.assertTrue(body.startswith("请确认"))
        self.assertNotIn("已完成", body)
        self.assertEqual(self.get(id=mid)["full_text"], text)
        for preview in ("title", "summary"):
            settings = self.action("mobile", **dict(settings, preview=preview))
            self.send(answer(title="回合结束", body="已完成", full_text=text))
            banner = self.push.call_args.args[-1]
            if preview == "title":
                self.assertEqual(banner, "回合结束")
            else:
                self.assertEqual("Lab - Study - 请确认剩余 2 个样本的名称", banner[0])
                self.assertEqual(body, banner[1])
                self.assertIn("12 个样本", banner[1])
                self.assertNotIn("rm sample", str(banner))
        self.send(message("permission", body="hidden"))
        self.assertIsNone(self.push.call_args.args[-1])
        self.send(answer(body="已完成", full_text="Bearer " + "x" * 30))
        self.assertNotIn("xxxx", str(self.push.call_args))
        self.action("mobile", **dict(settings, sync=False))
        self.send(answer(body=text, full_text=text))
        self.assertNotIn("样本", str(self.push.call_args))

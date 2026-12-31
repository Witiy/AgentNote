"""Literal search, cross-device snapshots and explicit deletion, via the phone API."""

from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, SESSION, answer, respond, uid


class Search(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)

    def call(self, action, actor=None, status=200, **kwargs):
        return self.post(PHONE, actor or self.phone, dict(action=action, **kwargs), status)

    def get(self, **params):
        result = self.c.get(INBOX, headers=self.phone, params=params)
        self.assertEqual(result.status_code, 200, result.text[:200])
        return result.json()

    def scope(self):
        row = self.get(catalog=1)["catalog"][0]
        return {key: row[key] for key in ("device", "source", "project", "session")}

    def send(self, **kwargs):
        msg = answer(**kwargs)
        self.post(AGENT, self.agent, msg)
        return msg["id"]

    def test_literal_scope_titles_prompts_and_retention(self):
        mid = self.send(full_text="旧内容" * 3000 + "[SQL]_100% 关键字", source="Lab")
        scope = self.scope()
        self.call("organize", id=mid, title="统计报告")
        job = dict(action="continue", id=uid(), text="追加一个问题")
        self.post(respond(mid), self.phone, job)
        self.send(project="Other", session="x" * 32, full_text="关键字 another project")
        self.send(session="z" * 32, full_text="关键字 another chat")
        self.post(AGENT, self.pair(self.phone), answer(full_text="关键字 another machine"))
        self.post(AGENT, self.original, answer(full_text="关键字 another account"))
        self.assertEqual(len(self.call("find_text", query="关键字")["items"]), 4)
        (hit,) = self.call("find_text", query="关键字", days=1, **scope)["items"]
        self.assertEqual((hit["kind"], hit["id"], hit["title"]), ("answer", mid, "统计报告"))
        self.assertLess(len(hit["preview"]), 160)
        self.assertEqual(self.call("find_text", query="[sql]_100%")["items"][0]["id"], mid)
        self.assertEqual(self.call("find_text", query="报告")["items"][0]["kind"], "title")
        (follow,) = self.call("find_text", query="问题")["items"]
        self.assertEqual(
            (follow["kind"], follow["id"], follow["target"]), ("phone", mid, job["id"])
        )
        self.call("find_text", query="", status=422)
        self.call("find_text", query="x", days=2, status=422)
        self.call("find_text", actor=self.agent, query="问题", status=401)
        with patch.object(self.package, "now", return_value=self.package.now() + 366 * 86400):
            for query in ("关键字", "问题", "报告"):
                self.assertEqual(self.call("find_text", query=query)["items"], [])

    def test_favorites_are_independent_after_source_deletion(self):
        body = "开头\n\n" * 400 + "结束 [图片](image.png)"
        mid = self.send(full_text=body)
        self.call("add_favorite", id=mid, title="摘录", note="已读")
        self.call("add_favorite", id=mid, title="重复", status=409)
        self.call("add_favorite", id=mid, title="自带文本", full_text="伪造", status=422)
        self.call("add_favorite", id=mid, title="其他账户", actor=self.owner, status=404)
        self.call("favorite_detail", id=mid, actor=self.owner, status=404)
        self.assertFalse(self.call("list_favorites", actor=self.owner)["items"])
        scope = self.scope()
        self.assertTrue(self.get(chat=1, **scope)["items"][0]["favorite"])
        tablet = self.pair(self.phone, "phone")
        saved = self.call("favorite_detail", actor=tablet, id=mid)
        self.assertTrue(saved["linked"])
        self.assertEqual(saved["full_text"], body)
        self.call(
            "edit_favorite",
            actor=tablet,
            id=mid,
            title="图表",
            note="重点检查",
            revision=saved["revision"],
        )
        self.call("remove_favorite", id=mid, revision=saved["revision"], status=409)
        self.call(
            "erase",
            mode="delete",
            revision=self.get(catalog=1)["catalog"][0]["erase_revision"],
            **scope,
        )
        self.assertFalse(self.call("find_text", query="结束")["items"])
        for query in ("图表", "重点", "结束"):
            self.assertEqual(self.call("list_favorites", query=query)["items"][0]["id"], mid)
        saved = self.call("favorite_detail", id=mid)
        self.assertFalse(saved["linked"])
        self.assertEqual(saved["full_text"], body)
        self.call("remove_favorite", id=mid, revision=saved["revision"])
        self.assertFalse(self.call("list_favorites", actor=tablet)["items"])

    def test_explicit_erasure_has_revision_and_scope_checks(self):
        mid = self.send()
        scope = self.scope()
        project = {k: v for k, v in scope.items() if k != "session"}
        self.call("add_favorite", id=mid, title="一")
        review = self.call("review_favorites", **scope)
        self.assertEqual(review["count"], 1)
        second = self.send()
        self.call("add_favorite", id=second, title="二")
        scope["revision"] = self.get(catalog=1)["catalog"][0]["erase_revision"]
        self.call("erase", mode="delete", favorite_revision=review["revision"], status=409, **scope)
        self.assertEqual(len(self.get(chat=1, **scope)["items"]), 2)
        expected = scope.pop("revision")
        revision = self.call("review_favorites", **scope)["revision"]
        self.call("erase", mode="delete", revision=expected, favorite_revision=revision, **scope)
        self.assertFalse(self.call("list_favorites")["items"])
        for label in ("Study", "Other"):
            self.call("add_favorite", id=self.send(project=label), title=label)
        p = self.call("review_project", **project)
        self.call(
            "delete_project",
            revision=p["revision"],
            favorite_revision=self.call("review_favorites", **project)["revision"],
            **project,
        )
        (saved,) = self.call("list_favorites")["items"]
        self.assertEqual(saved["title"], "Other")

    def test_archived_results_respect_owner_sources_and_prompt_pause(self):
        scope = dict(device="owner", project="Project", session=SESSION)
        for name in ("Laptop", "Desktop"):
            msg = answer(
                project="Project",
                source=name,
                prompt_allowed=True,
                desktop_prompt="电脑输入 " + name,
                full_text="归档回答 " + name,
            )
            self.post(AGENT, self.original, msg)
            self.call("mark", actor=self.owner, id=msg["id"], archived=True)
        scope["source"] = "Desktop"
        (hit,) = self.call("find_text", actor=self.owner, query="电脑输入", **scope)["items"]
        self.assertEqual((hit["kind"], hit["id"]), ("desktop", msg["id"]))
        self.call("organize", actor=self.owner, id=msg["id"], prompt_sync=False)
        late = dict(msg, id=uid(), desktop_prompt="暂停后发来的输入")
        self.post(AGENT, self.original, late)
        self.assertFalse(self.call("find_text", actor=self.owner, query="暂停后", **scope)["items"])
        scope["source"] = "Laptop"
        (hit,) = self.call("find_text", actor=self.owner, query="归档回答", **scope)["items"]
        self.assertEqual(hit["preview"], "归档回答 Laptop")

    def test_imported_answers_and_prompt_expiry(self):
        def claim():
            return self.post(
                AGENT,
                self.agent,
                dict(
                    action="history_claim",
                    source="Lab",
                    projects=[dict(project="Study", prompts=True)],
                ),
            )["job"]

        self.assertIsNone(claim())
        self.send(source="Lab")
        scope = dict(
            project="Study",
            source="Lab",
            session=SESSION,
            device=self.get(catalog=1)["history_projects"][0]["device"],
        )
        jid = self.call("history_request", kind="sync", prompts=True, **scope)["id"]
        self.assertEqual(claim()["id"], jid)
        t = self.package.now()
        turn = dict(
            id=uid(), created_at=t - 31 * 86400, full_text="历史文本", desktop_prompt="原始问题"
        )
        self.post(AGENT, self.agent, dict(action="history_batch", id=jid, turns=[turn]))
        self.post(AGENT, self.agent, dict(action="history_finish", id=jid, status="completed"))
        self.assertFalse(self.call("find_text", query="历史", days=30)["items"])
        (hit,) = self.call("find_text", query="问题")["items"]
        self.assertEqual(hit["kind"], "desktop")
        self.assertEqual(self.call("find_text", query="历史")["items"][0]["id"], hit["id"])
        self.call("add_favorite", id=hit["id"], title="过往记录")
        with patch.object(self.package, "now", return_value=t + 2 * 86400):
            self.assertFalse(self.call("find_text", query="问题")["items"])
            self.assertFalse(self.call("find_text", query="历史")["items"])
            saved = self.call("favorite_detail", id=hit["id"])
            self.assertEqual(saved["full_text"], "历史文本")
            self.assertNotIn("原始问题", str(saved))
            self.assertFalse(saved["linked"])

    def test_upgrade_and_pagination(self):
        with self.package.connect(True) as db:
            db.execute("DROP TABLE an_favorites")
            self.package.setup(db)
            self.package.setup(db)
        for i in range(13):
            self.send(session=f"{i:032x}", body="去重", full_text="去重")
        page = self.call("find_text", query="去重")
        self.assertTrue(page["more"])
        tail = self.call("find_text", query="去重", offset=len(page["items"]))
        self.assertFalse(tail["more"])
        self.assertEqual(len({(r["id"], r["kind"]) for r in page["items"] + tail["items"]}), 26)

"""Local consent and read-only Codex history protocol, with a recording RPC peer."""

import argparse
import contextlib
import io
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import agentnote_common as common  # noqa: E402
import agentnote_hook as hook  # noqa: E402
import manage  # noqa: E402


def turn(n, **fields):
    items = [
        dict(
            type="userMessage",
            content=[
                dict(type="localImage", path="hidden-file"),
                dict(type="text", text=f"question {n}"),
            ],
        ),
        dict(type="reasoning", text="hidden reasoning"),
        dict(type="commandExecution", aggregatedOutput="hidden output"),
        dict(type="agentMessage", phase="commentary", text="hidden commentary"),
        dict(type="agentMessage", phase="final_answer", text=f"answer {n}"),
    ]
    return dict(
        dict(id=str(uuid4()), status="completed", startedAt=1000 + n, items=items), **fields
    )


class HistoryClient(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.enterContext(contextlib.chdir(self.cwd))
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        path = common.config_file()
        path.parent.mkdir(mode=0o700, parents=True)
        cfg = dict(
            url="https://example.org",
            token="an_agent_" + secrets.token_urlsafe(32),
            source="school",
        )
        manage.atomic(path, manage.encode(cfg))
        self.cfg = common.configuration()
        self.enable()
        self.thread = dict(
            id=str(uuid4()),
            source="vscode",
            cwd=str(self.cwd),
            ephemeral=False,
            name="hidden title",
            preview="hidden preview",
            path="hidden path",
            updatedAt=1050,
        )
        self.threads = [self.thread]
        self.turns = [turn(n) for n in range(12, 0, -1)]
        self.job = None
        self.calls = []
        self.messages = []
        self.policy = {"supports_prompts": True, "sync": True, "prompt_sync": True}
        self.enterContext(patch.object(manage, "desktop_policy", return_value=self.policy))
        self.enterContext(patch.object(manage, "post", side_effect=self.post))
        self.enterContext(
            patch.object(
                manage, "daemon", side_effect=lambda *, history=False: contextlib.nullcontext(self)
            )
        )

    def enable(self):
        with patch("builtins.input", return_value="ENABLE"):
            manage.mobile_project(
                argparse.Namespace(operation="enable", project="A", reply=False, steer=False)
            )

    def toggle(self, command="history", mode="on", confirm=None):
        with (
            patch.object(manage, "require_private_terminal"),
            patch("builtins.input", return_value=command.upper() if confirm is None else confirm),
        ):
            manage.mobile_project(argparse.Namespace(operation=command, mode=mode))

    def post(self, cfg, payload):
        self.assertEqual(cfg, self.cfg)
        self.messages.append(payload)
        if payload["action"] == "history_claim":
            return {"job": self.job}
        return {"ok": True}

    def send(self, request):
        msg = json.loads(request)
        self.calls.append(msg)
        self.request = msg

    def recv(self, timeout):
        msg = self.request
        args = msg["params"]
        if msg["method"] == "initialize":
            result = {}
        elif msg["method"] == "thread/list":
            self.assertEqual(args["cwd"], str(self.cwd))
            self.assertIs(args["currentAccountOnly"], True)
            result = dict(
                data=self.threads if not args["archived"] else getattr(self, "archived", [])
            )
        elif msg["method"] == "thread/read":
            self.assertFalse(args["includeTurns"])
            self.assertEqual(args["threadId"], self.thread["id"])
            result = dict(thread=getattr(self, "detail", self.thread))
        elif msg["method"] == "thread/turns/list":
            self.assertEqual(args["sortDirection"], "desc")
            self.assertEqual(args["itemsView"], "full" if self.job["prompts"] else "summary")
            self.assertLessEqual(args["limit"], 2)
            self.assertEqual(args["threadId"], self.thread["id"])
            start = int(args.get("cursor", "0"))
            end = start + args["limit"]
            result = dict(
                data=self.turns[start:end], nextCursor=str(end) if end < len(self.turns) else None
            )
        else:
            self.fail("Only read-only history RPCs are allowed")
        return json.dumps(dict(id=msg["id"], result=result))

    def request_job(self, kind="sync", **fields):
        row = common.grant(self.cfg, str(self.cwd))
        self.job = dict(id=str(uuid4()), project="A", kind=kind, limit=10, prompts=False)
        if kind == "sync":
            self.job["session"] = common.session_key(row["scope"], self.thread["id"])
        self.job.update(fields)
        self.messages.clear()
        self.calls.clear()
        manage.history_once(self.cfg)
        self.assertTrue(
            all(len(json.dumps(msg, ensure_ascii=False).encode()) <= 32768 for msg in self.messages)
        )
        self.assertEqual(self.messages[-1]["action"], "history_finish")
        body = json.dumps(self.messages)
        self.assertNotIn("hidden", body)
        self.assertNotIn(str(self.cwd), body)
        self.assertNotIn(self.thread["id"], body)
        return [record for m in self.messages for record in m.get("turns", [])]

    def test_explicit_consent_and_revoke_last_advertisement(self):
        with (
            patch.object(sys.stdin, "isatty", return_value=False),
            self.assertRaises(common.AgentNoteError),
        ):
            manage.mobile_project(argparse.Namespace(operation="history", mode="on"))
        self.toggle(confirm="no")
        manage.history_once(self.cfg)
        self.assertEqual(self.messages, [])
        self.toggle()
        manage.history_once(self.cfg)
        [ad] = self.messages[-1]["projects"]
        self.assertEqual((ad["project"], ad["prompts"]), ("A", False))
        self.assertFalse(self.calls)
        self.assertFalse(common.bindings(self.cfg))
        self.toggle(mode="off")
        manage.history_once(self.cfg)
        self.assertEqual(self.messages[-1]["projects"], [])
        manage.history_once(self.cfg)
        self.assertEqual(len(self.messages), 2)

    def test_grant_rotation_invalidates_unclaimed_requests(self):
        self.toggle()

        def generation():
            manage.history_once(self.cfg)
            [ad] = self.messages[-1]["projects"]
            value = ad["generation"]
            row = common.grant(self.cfg, str(self.cwd))
            self.assertRegex(value, "^[0-9a-f]{32}$")
            self.assertNotIn(value, (row["history_epoch"], row["epoch"], row["scope"]))
            return value

        g1 = generation()
        self.assertEqual(generation(), g1)
        self.toggle(mode="off")
        self.toggle()
        g2 = generation()
        self.assertNotEqual(g2, g1)
        self.toggle("prompts")
        g3 = generation()
        self.toggle("prompts", "off")
        self.toggle("prompts")
        self.assertNotEqual(generation(), g3)

    def test_history_only_bridge_check_and_once(self):
        self.toggle()
        with patch.object(manage, "api", side_effect=[(200, {"version": "0.7.0"}), (404, {})]):
            manage.bridge(check=True)
        self.assertFalse(self.messages)
        self.assertFalse(common.bindings(self.cfg))
        self.job = dict(kind="discover", project="A", id=str(uuid4()))
        self.archived = [self.thread] + [dict(self.thread, id=str(uuid4())) for _ in range(221)]
        manage.bridge(once=True)
        self.assertEqual(self.messages[-1]["status"], "completed")
        self.assertEqual(sum(len(m.get("entries", [])) for m in self.messages), 222)
        for message in self.messages:
            self.assertLessEqual(len(message.get("entries", [])), 200)
            self.assertLessEqual(len(json.dumps(message, ensure_ascii=False).encode()), 32768)
        self.assertFalse(common.bindings(self.cfg))

    def test_reauthorize_or_disable_drops_grants(self):
        for command in ("enable", "disable"):
            self.toggle()
            if command == "enable":
                self.enable()
            else:
                manage.mobile_project(argparse.Namespace(operation="disable"))
            manage.history_once(self.cfg)
            self.assertEqual(self.messages[-1]["projects"], [])

    def test_discovery_redacts_all_text_excludes_other_scopes_and_subagents(self):
        self.toggle()
        for invalid in (
            dict(cwd=str(self.cwd / "nested")),
            dict(ephemeral=True),
            dict(forkedFromId=str(uuid4())),
            dict(parentThreadId=str(uuid4())),
            dict(source={"subAgent": "review"}),
            dict(agentRole="child"),
        ):
            self.threads.append(dict(self.thread, id=str(uuid4()), **invalid))
        self.request_job("discover")
        self.assertEqual(self.messages[-1]["status"], "completed")
        [item] = self.messages[1]["entries"]
        self.assertEqual(set(item), {"session", "updated", "id"})
        self.assertEqual(len(item["session"]), 64)
        self.assertNotIn("thread/read", [r["method"] for r in self.calls])
        self.request_job("discover")
        self.assertEqual(self.messages[1]["entries"], [item])

    def test_codex_names_are_distinct_from_prompt_previews(self):
        self.toggle()
        self.thread.update(name="  真实\n对话标题  ", preview="private input")
        self.threads += [
            dict(self.thread, id=str(uuid4()), name=None),
            dict(self.thread, id=str(uuid4()), name="A" * 70),
            dict(self.thread, id=str(uuid4()), name="sensitive sk-" + "x" * 32),
            dict(self.thread, id=str(uuid4()), name=None, preview="Bearer " + "x" * 24),
        ]
        self.request_job("discover", titles=True)
        named, unnamed, long, secret, _ = self.messages[1]["entries"]
        self.assertEqual(named["title"], "真实 对话标题")
        self.assertNotIn("title", unnamed)
        self.assertEqual(long["title"], "A" * 47 + "…")
        self.assertNotIn("title", secret)
        self.assertNotIn("private input", str(self.messages))
        self.request_job("discover", titles=True, prompts=True)
        self.assertEqual(self.messages[-1]["error"], "access")
        self.assertFalse(self.calls)
        self.toggle("prompts")
        self.request_job("discover", titles=True, prompts=True)
        named, unnamed, long, secret, sensitive_input = self.messages[1]["entries"]
        self.assertEqual(named["title"], "真实 对话标题")
        self.assertNotIn("preview", named)
        self.assertEqual(unnamed["preview"], "private input")
        self.assertNotIn("preview", secret)
        self.assertNotIn("preview", sensitive_input)
        self.assertNotIn("thread/read", [r["method"] for r in self.calls])
        self.assertNotIn("thread/turns/list", [r["method"] for r in self.calls])
        self.policy["prompt_sync"] = False
        self.request_job("discover", titles=True, prompts=True)
        self.assertFalse(self.calls)
        self.assertNotIn("private input", str(self.messages))

    def test_discovery_names_fit_gateway_in_large_projects(self):
        self.toggle()
        self.threads = [
            dict(self.thread, id=str(uuid4()), name=str(i) + "文本" * 25) for i in range(130)
        ]
        self.request_job("discover", titles=True)
        self.assertGreater(len(self.messages), 3)
        rows = [r for m in self.messages for r in m.get("entries", [])]
        self.assertEqual(len(rows), 130)
        self.assertEqual(len({r["title"] for r in rows}), 130)

    def test_no_foreign_session_or_moved_thread_can_be_read(self):
        self.toggle()
        for spec in (dict(session=self.thread["id"]), dict(project="B"), dict(session="z" * 64)):
            self.assertFalse(self.request_job(**spec))
            self.assertEqual(self.messages[-1]["status"], "failed")
        self.detail = dict(self.thread, cwd=str(self.root))
        self.assertFalse(self.request_job())
        self.assertEqual(self.messages[-1]["status"], "failed")
        self.assertNotIn("thread/turns/list", [r["method"] for r in self.calls])

    def test_exact_canonical_directory_for_list_and_read(self):
        self.toggle()
        alias = self.root / "alias"
        alias.symlink_to(self.cwd)
        self.threads = [dict(self.thread, cwd=str(alias))]
        self.assertEqual(len(self.request_job()), 10)
        alias.unlink()
        alias.symlink_to(self.root)
        self.assertFalse(self.request_job())
        self.assertEqual(self.messages[-1]["error"], "not_found")
        self.threads = [self.thread]
        for path in (str(alias), str(self.cwd / "missing"), ".", None):
            self.detail = dict(self.thread, cwd=path)
            self.assertFalse(self.request_job())
            self.assertEqual(self.messages[-1]["error"], "changed")

    def test_prompt_filter_checks_later_input(self):
        self.toggle()
        self.toggle("prompts")
        self.turns = [turn(1)]
        part = dict(type="text", text="additional input")
        self.turns[0]["items"].insert(2, dict(type="userMessage", content=[part]))
        [row] = self.request_job(prompts=True)
        self.assertEqual(row["desktop_prompt"], "question 1\nadditional input")
        part["text"] = "sk-" + "s" * 30
        [row] = self.request_job(prompts=True)
        self.assertNotIn("desktop_prompt", row)

    def test_fixed_failure_codes_do_not_expose_private_diagnostics(self):
        self.toggle()
        self.request_job(session="a" * 64)
        self.assertEqual(self.messages[-1]["error"], "not_found")
        self.detail = dict(self.thread, cwd=str(self.root))
        self.request_job()
        self.assertEqual(self.messages[-1]["error"], "changed")
        del self.detail
        private = "hidden diagnostic /home/private"
        original = manage.LocalCodex.call
        for failing, code in (
            ("initialize", "daemon"),
            ("thread/list", "list"),
            ("thread/read", "read"),
            ("thread/turns/list", "turns"),
        ):

            def local_call(agent, method, **params):
                if method == failing:
                    raise RuntimeError(private)
                return original(agent, method, **params)

            with patch.object(manage.LocalCodex, "call", local_call):
                self.request_job()
                self.assertEqual(self.messages[-1]["error"], code)
        with patch.object(manage, "desktop_policy", side_effect=OSError(private)):
            self.request_job()
            self.assertEqual(self.messages[-1]["error"], "policy")
        self.policy["sync"] = False
        self.request_job()
        self.assertEqual(self.messages[-1]["error"], "access")
        self.policy["sync"] = True

        def failed_upload(cfg, payload):
            if payload["action"] == "history_batch":
                raise OSError(private)
            return self.post(cfg, payload)

        with patch.object(manage, "post", side_effect=failed_upload):
            self.request_job()
            self.assertEqual(self.messages[-1]["error"], "upload")

    def test_local_large_image_never_appears_in_upload(self):
        self.toggle()
        self.toggle("prompts")
        self.turns = [turn(1)]
        self.turns[0]["items"][0]["content"].append(
            dict(type="image", url="data:image/png;base64,hidden" + "a" * (9 * 1024 * 1024))
        )
        [record] = self.request_job(prompts=True)
        self.assertEqual(record["full_text"], "answer 1")
        self.assertEqual(record["desktop_prompt"], "question 1")
        self.assertEqual(self.messages[-1]["status"], "completed")

    def test_order_pagination_range_ids_and_prompt_consent(self):
        self.toggle()
        self.turns.insert(0, turn(13, status="inProgress"))
        rows = self.request_job()
        self.assertEqual([r["created_at"] for r in rows], list(range(1012, 1002, -1)))
        self.assertNotIn("question", json.dumps(rows))
        self.assertEqual(
            rows[0]["id"],
            hook.event_id(
                dict(
                    hook_event_name="Stop",
                    session_id=self.thread["id"],
                    turn_id=self.turns[1]["id"],
                ),
                self.cfg[1],
                self.cfg[2],
            ),
        )
        self.assertFalse(self.request_job(prompts=True))
        self.toggle("prompts")
        self.assertNotIn("question", json.dumps(self.request_job()))
        rows = self.request_job(prompts=True, limit=0, from_ts=1003, to_ts=1007)
        self.assertEqual(
            [r["desktop_prompt"] for r in rows], [f"question {n}" for n in (6, 5, 4, 3)]
        )
        self.assertEqual(self.messages[-1]["status"], "completed")
        self.assertEqual(len(self.request_job(limit=0)), 12)
        self.policy["prompt_sync"] = False
        self.assertFalse(self.request_job(prompts=True))
        self.assertEqual(self.messages[-1]["status"], "failed")
        self.assertFalse(self.calls)
        self.assertEqual(len(self.request_job()), 10)
        self.policy["sync"] = False
        self.assertFalse(self.request_job())
        self.assertFalse(self.calls)

    def test_no_secrets_partial_hidden_or_nonfinal_answers(self):
        secret = "an_phone_" + "s" * 43
        body = turn(1)["items"]
        body[0]["content"][1]["text"] = secret
        self.assertNotIn("desktop_prompt", manage.history_text(body, True))
        for fields in (
            dict(phase="commentary"),
            dict(phase="partial_answer"),
            dict(text=secret),
            dict(moderation={"moderated": True}),
            dict(moderation={"display": {"mode": "hide"}}),
        ):
            self.assertIsNone(manage.history_text([*body[:-1], dict(body[-1], **fields)], True))
        self.assertIsNone(manage.history_text(body[:-1], True))
        self.assertEqual(
            manage.history_text([dict(type="agentMessage", text="legacy")], True)["full_text"],
            "legacy",
        )

    def test_chunks_fit_gateway_and_mid_transfer_revocation(self):
        self.toggle()
        self.toggle("prompts")
        self.turns = [turn(1)]
        self.turns[0]["items"][-1]["text"] = "长" * 23000
        self.turns[0]["items"][0]["content"][1]["text"] = "问" * 4300
        [row] = self.request_job(prompts=True)
        parts = [m["text"] for m in self.messages if m["action"] == "history_part"]
        self.assertEqual("".join(parts), "长" * 23000)
        self.assertEqual(row["chunks"], len(parts))
        self.assertTrue(row["prompt_truncated"])
        self.assertEqual(len(row["desktop_prompt"]), 4000)

        def revoke(cfg, payload):
            result = self.post(cfg, payload)
            if payload["action"] == "history_part":
                self.toggle(mode="off")
                self.toggle()
            return result

        with patch.object(manage, "post", side_effect=revoke):
            self.assertFalse(self.request_job(prompts=True))
        self.assertEqual(
            [m["action"] for m in self.messages],
            ["history_claim", "history_part", "history_finish"],
        )
        self.assertEqual(self.messages[-1]["status"], "failed")

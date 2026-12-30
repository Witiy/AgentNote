"""Reconnect by a fresh explicit action only. Never replay imported text."""

import json
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_history_client as history
import test_mobile_client as mobile
import test_resume_bridge as resume

common, manage = history.common, history.manage


def uid():
    return str(uuid4())


class HistoryConnectClient(unittest.TestCase):
    def setUp(self):
        fx = self.fx = history.HistoryClient("test_explicit_consent_and_revoke_last_advertisement")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.cfg = fx.cfg
        fx.toggle()
        fx.policy["reply"] = True
        with common.mobile_db() as db:
            db.execute("UPDATE projects SET reply=1")
        self.row = common.grant(fx.cfg, str(fx.cwd))
        fx.thread["status"] = {"type": "idle"}
        self.thread = fx.thread["id"]
        self.session = common.session_key(self.row["scope"], self.thread)
        self.tid = fx.turns[0]["id"]
        self.latest = manage.stop_id(fx.cfg, self.thread, self.tid)
        self.job = fx.job = dict(
            id=uid(),
            kind="connect",
            session=self.session,
            project="A",
            prompts=False,
            latest_id=self.latest,
        )
        self.reply = dict(ok=True, connected_id=self.job["id"])
        self.on_upload = lambda: None
        self.recorded = fx.recv
        self.enterContext(patch.object(fx, "recv", side_effect=self.recv))
        self.enterContext(patch.object(manage, "post", side_effect=self.post))

    def recv(self, timeout):
        req = self.fx.request
        if req["method"] == "thread/turns/list" and req["params"]["itemsView"] == "notLoaded":
            self.assertEqual(req["params"]["threadId"], self.thread)
            self.assertEqual(req["params"]["limit"], 1)
            return json.dumps(dict(id=req["id"], result=dict(data=self.fx.turns[:1])))
        return self.recorded(timeout)

    def post(self, cfg, payload):
        status = self.fx.post(cfg, payload)
        if payload["action"] == "history_connect":
            self.on_upload()
            return self.reply
        if payload["action"] == "history_connect_status":
            self.assertEqual(
                payload, dict(action="history_connect_status", id=self.job["id"], source=cfg[2])
            )
            return self.reply
        return status

    def connect(self, error=None):
        fx = self.fx
        fx.messages.clear()
        fx.calls.clear()
        manage.history_once(self.cfg)
        self.assertLessEqual(
            {c["method"] for c in fx.calls},
            {"initialize", "initialized", "thread/list", "thread/read", "thread/turns/list"},
        )
        for private in (self.thread, self.tid, str(fx.cwd), "hidden", "answer 12", "question"):
            self.assertNotIn(private, str(fx.messages))
        last = fx.messages[-1]
        if error:
            self.assertEqual((last["action"], last.get("error")), ("history_finish", error))
            self.assertFalse(any(m["action"] == "history_connect" for m in fx.messages))
        else:
            self.assertEqual(last["action"], "history_connect")
        return last

    def bound(self):
        return common.bindings(self.cfg).get(self.session)

    def test_connect_confirmed_latest_never_replays_or_promotes_history(self):
        self.assertEqual(
            self.connect(),
            dict(
                action="history_connect",
                id=self.job["id"],
                latest_id=self.latest,
                source=self.cfg[2],
                permission_mode="readonly",
            ),
        )
        row = self.bound()
        self.assertEqual(
            (row["thread"], row["turn"], row["mid"]), (self.thread, self.tid, self.job["id"])
        )
        self.assertFalse(
            common.remember_turn(self.row, self.latest, self.thread, self.tid, replyable=True)
        )
        self.assertEqual(self.bound(), row)
        with common.mobile_db() as db:
            for table in ("runs", "media_refs", "connection_receipts"):
                self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)

    def test_inheritance_sends_only_key_id_and_does_not_trust_remote_alias(self):
        secret = "anp_" + "q" * 24
        self.fx.policy.update(supports_inherit=True)
        with common.mobile_db() as db:
            db.execute("INSERT INTO inherited_grants VALUES(?,?)", (self.row["scope"], secret))
        self.job["latest_id"] = uid()
        payload = self.connect()
        self.assertEqual(payload["latest_id"], self.latest)
        self.assertEqual(payload["permission_mode"], "inherit")
        self.assertEqual(payload["key_id"], manage.digest(secret.encode())[:24])
        self.assertNotIn(secret, str(self.fx.messages))
        self.assertEqual(self.bound()["mid"], self.job["id"])

    def test_missing_grants_untrusted_scope_busy_archive_and_moved_original(self):
        self.fx.policy.update(reply=False)
        self.connect("connect_access")
        self.fx.policy.update(reply=True)
        with common.mobile_db() as db:
            db.execute("UPDATE projects SET reply=0")
        self.connect("connect_access")
        with common.mobile_db() as db:
            db.execute("UPDATE projects SET reply=1")
        self.job["session"] = "a" * 64
        self.connect("not_found")
        self.job["session"] = self.session
        self.job["text"] = "ignored"
        self.connect("connect_changed")
        self.job.pop("text")
        self.fx.threads = []
        self.fx.archived = [self.fx.thread]
        self.connect("connect_archived")
        self.fx.threads = [self.fx.thread]
        self.fx.detail = dict(self.fx.thread, cwd=str(self.fx.root))
        self.connect("changed")
        del self.fx.detail
        for status, code in (("active", "connect_busy"), ("notLoaded", "connect_resume")):
            self.fx.thread["status"] = {"type": status}
            self.connect(code)
        self.fx.thread["status"] = {"type": "idle"}
        self.fx.turns[0]["status"] = "failed"
        self.connect("connect_latest")
        self.assertIsNone(self.bound())

    def test_cold_must_match_original_node_and_resume_generation(self):
        self.fx.thread["status"] = {"type": "notLoaded"}
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO resume_grants VALUES(?,?,?,?)",
                (self.row["scope"], uid(), "different", "readonly"),
            )
        self.connect("connect_resume")
        with common.mobile_db() as db:
            db.execute("UPDATE resume_grants SET resume_node=?", (manage.node_label(),))

        def revoke():
            with common.mobile_db() as db:
                db.execute("UPDATE resume_grants SET resume_epoch=?", (uid(),))

        self.on_upload = revoke
        self.connect()
        self.assertIsNone(self.bound())

    def test_latest_changes_between_local_checks_or_policy_closes(self):
        turn = history.turn(20)
        initial = self.fx.policy.copy()
        with patch.object(
            manage,
            "desktop_policy",
            side_effect=[initial, dict(initial, reply=False)],
        ):
            self.connect("connect_access")
        real = manage.LocalCodex.check_latest

        def changed(agent, row):
            self.fx.turns.insert(0, turn)
            real(agent, row)

        with patch.object(manage.LocalCodex, "check_latest", changed):
            self.connect("connect_latest")
        self.assertIsNone(self.bound())

    def test_late_receipt_cannot_override_newer_stop_or_revoke(self):
        newer = uid()
        self.on_upload = lambda: common.remember_turn(
            self.row, newer, self.thread, uid(), replyable=True
        )
        self.connect()
        self.assertEqual(self.bound()["mid"], newer)
        self.on_upload = lambda: self.fx.toggle("history", "off")
        self.connect()
        self.assertEqual(self.bound()["mid"], newer)

    def test_tracking_or_recovery_cannot_be_replaced(self):
        mid, rid = uid(), uid()
        common.remember_turn(self.row, mid, self.thread, self.tid, replyable=True)
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?)", (rid, self.session, uid(), int(time.time()))
            )
            db.execute("INSERT INTO tracking VALUES(?,?,?)", (rid, self.row["scope"], mid))
        self.connect("connect_busy")
        with common.mobile_db() as db:
            db.execute("DELETE FROM tracking")
            db.execute(
                "INSERT INTO recovery_receipts VALUES(?,?,?,?,?,?)",
                (rid, self.row["scope"], self.session, mid, self.tid, uid()),
            )
        with patch.object(manage, "resolve_receipt"):
            self.connect("connect_busy")
        self.assertEqual(self.bound()["mid"], mid)

    def test_delayed_confirmation_only_queries_status_and_rejection_never_binds(self):
        self.reply.update(connected_id=None, error="connect_latest")
        self.connect()
        self.assertIsNone(self.bound())
        self.reply.update(connected_id=self.job["id"])

        def lost():
            raise ConnectionError

        self.on_upload = lost
        self.connect()
        self.assertIsNone(self.bound())
        self.fx.job = None
        self.fx.messages.clear()
        with patch.object(manage, "daemon") as daemon:
            manage.history_once(self.cfg)
            manage.history_once(self.cfg)
            daemon.assert_not_called()
        self.assertEqual(
            [m["action"] for m in self.fx.messages],
            ["history_connect_status", "history_claim", "history_claim"],
        )
        self.assertEqual(self.bound()["mid"], self.job["id"])

    def test_downgrade_does_not_block_history_or_resurrect_expired_receipt(self):
        def lost():
            raise ConnectionError

        self.on_upload = lost
        self.connect()
        self.fx.job = None
        calls = []

        def old(cfg, payload):
            calls.append(payload["action"])
            if payload["action"] == "history_connect_status":
                raise common.AgentNoteError("HTTP 422")
            return self.post(cfg, payload)

        with patch.object(manage, "post", side_effect=old):
            manage.history_once(self.cfg)
            with common.mobile_db() as db:
                self.assertEqual(db.execute("UPDATE connection_receipts SET stamp=0").rowcount, 1)
            manage.history_once(self.cfg)
        self.assertEqual(calls, ["history_connect_status", "history_claim", "history_claim"])
        with common.mobile_db() as db:
            self.assertIsNone(db.execute("SELECT * FROM connection_receipts").fetchone())
        self.assertIsNone(self.bound())


class ConnectLoopback(unittest.TestCase):
    def test_import_connect_cold_session_and_send_new_signed_question_once(self):
        fx = resume.ResumeBridge("test_offline_and_manual_then_authorize_and_retry_once")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        case = fx.case
        phone = case.server()
        case.enable(inherit=True)
        case.mobile("history", "on", confirm="HISTORY")
        fx.grant()
        cfg = case.cfg
        clock = int(time.time())
        turn = history.turn(1, id=case.turn, startedAt=clock - 24 * 3600)
        original = manage.LocalCodex.call

        def history_call(agent, method, **args):
            if method == "thread/list":
                self.assertTrue(args["currentAccountOnly"])
                self.assertEqual(args["cwd"], str(case.cwd))
                return dict(data=[] if args["archived"] else [dict(fx.read, updatedAt=clock)])
            if method == "thread/turns/list" and args["itemsView"] == "summary":
                self.assertEqual(args["threadId"], case.thread)
                return dict(data=[turn])
            return original(agent, method, **args)

        def post(**data):
            return phone.post("/api/preferences", json=data).raise_for_status().json()

        manage.history_once(cfg)
        scope = dict(device="owner", source=cfg[2], project="Study")

        def history_job(kind, **params):
            jid = post(action="history_request", kind=kind, **scope, **params)["id"]
            manage.history_once(cfg)
            status = post(action="history_status", id=jid)
            self.assertEqual(status["status"], "completed", status)
            return status

        with patch.object(manage.LocalCodex, "call", history_call):
            result = history_job("discover")
            scope["session"] = result["entries"][0]["session"]
            history_job("sync")
            self.assertFalse(common.bindings(cfg))
            chat = phone.get("/api/inbox", params=dict(chat=1, **scope)).raise_for_status().json()
            (entry,) = chat["items"]
            self.assertFalse(entry["can_reply"])
            self.assertTrue(entry["history"])
            original_post = manage.post

            def lost_ack(cfg, payload):
                result = original_post(cfg, payload)
                if payload["action"] == "history_connect":
                    raise ConnectionError
                return result

            with patch.object(manage, "post", side_effect=lost_ack):
                anchor = history_job("connect", latest_id=entry["id"])["id"]
        self.assertFalse(common.bindings(cfg))
        self.assertEqual(fx.rpc("thread/resume"), [])
        self.assertEqual(fx.rpc("turn/start"), [])
        self.assertEqual(fx.rpc("thread/start"), [])
        project = common.grant(cfg, str(case.cwd))
        signed = dict(project, session=scope["session"], mid=anchor)
        payload = dict(case.event, permission_mode="inherit", proof=mobile.sign(signed, case.event))
        route = f"/api/questions/{anchor}/reply"
        phone.post(route, json=payload).raise_for_status()
        manage.history_once(cfg)
        self.assertEqual(common.bindings(cfg)[scope["session"]]["mid"], anchor)
        workers = manage.BridgeWorkers(cfg)
        self.assertTrue(workers.poll(once=True))
        self.assertFalse(workers.poll(once=True))
        self.assertEqual(len(fx.rpc("thread/resume")), 1)
        (call,) = fx.rpc("turn/start")
        self.assertEqual(call["clientUserMessageId"], case.event["id"])
        self.assertEqual(call["threadId"], case.thread)
        self.assertEqual(call["sandboxPolicy"], dict(type="readOnly", networkAccess=False))
        self.assertEqual(common.bindings(cfg)[scope["session"]]["turn"], case.next)

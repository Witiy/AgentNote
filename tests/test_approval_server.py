"""Signed once-only decisions stay ephemeral and scoped to the live permission."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, KEY_ID, PROOF, SESSION, answer, uid


class ApprovalRelay(AccountFixture):
    def setUp(self):
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.req = dict(
            action="approval_request",
            id=uid(),
            source="Lab",
            project="Study",
            session=SESSION,
            tool="Bash",
            command="printf 'private-test-operation'",
            reason="核对生成的结果",
            key_id=KEY_ID,
        )
        self.poll = dict(action="approval_poll", id=self.req["id"], source="Lab")
        self.vote = dict(action="approval_decide", id=self.req["id"], decision="allow", proof=PROOF)
        self.close = dict(self.poll, action="approval_close", handled=True)

    def issue_approval(self):
        reply = self.post(AGENT, self.agent, self.req)
        self.assertEqual(reply["state"], "waiting")
        self.assertEqual(self.post(AGENT, self.agent, self.poll), {"state": "waiting"})
        self.assertNotIn(self.req["command"], str(self.inbox(self.phone)))
        self.assertNotIn(
            self.req["command"],
            str(self.c.get(INBOX, headers=self.phone, params={"catalog": 1}).json()),
        )
        return reply["expires_at"]

    def chat(self):
        display = self.inbox(self.phone)
        return self.c.get(
            INBOX,
            headers=self.phone,
            params=dict(chat=1, device=display[0]["device"], project="Study", session=SESSION),
        ).json()["items"]

    def test_one_decision_and_no_plaintext_in_database(self):
        self.issue_approval()
        (card,) = self.chat()
        self.assertEqual(card["approval"]["command"], self.req["command"])
        self.assertEqual(card["approval"]["key_id"], KEY_ID)
        self.assertFalse(card["can_reply"])
        self.post(PHONE, self.phone, self.vote)
        self.post(PHONE, self.phone, dict(self.vote, decision="deny"), 409)
        self.assertEqual(self.chat()[0]["approval"]["state"], "decided")
        self.assertNotIn(PROOF, str(self.chat()))
        self.assertEqual(
            self.post(AGENT, self.agent, self.poll),
            dict(state="decided", decision="allow", proof=PROOF),
        )
        self.post(AGENT, self.agent, self.close)
        self.post(AGENT, self.agent, self.close, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["state"], "expired")
        self.post(AGENT, self.agent, self.req, 409)
        (done,) = self.chat()
        self.assertEqual(done["approval_handled"], "allow")
        self.assertNotIn("approval", done)
        with self.package.connect(uid="owner") as db:
            dump = "".join(db.iterdump())
            for s in (self.req["command"], self.req["reason"], PROOF):
                self.assertNotIn(s, dump)

    def test_foreign_accounts_wrong_device_unsigned_and_replayed_choices(self):
        self.issue_approval()
        other = self.pair(self.phone)
        self.post(AGENT, other, self.poll, 404)
        self.post(AGENT, self.agent, dict(self.poll, source="Elsewhere"), 404)
        self.post(PHONE, self.owner, self.vote, 409)
        self.post(PHONE, self.phone, dict(self.vote, decision="always"), 422)
        self.post(PHONE, self.phone, dict(self.vote, proof=""), 422)
        self.post(PHONE, self.phone, dict(self.vote, command="replace"), 422)
        self.post(AGENT, self.agent, self.vote, 422)
        self.post(PHONE, self.phone, dict(self.vote, decision="deny"))
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["decision"], "deny")
        self.post(AGENT, self.agent, dict(self.close, handled=False))
        self.assertNotIn("approval_handled", self.chat()[0])

    def test_timeout_and_revocation_are_terminal(self):
        expires = self.issue_approval()
        with patch.object(self.package, "now", return_value=expires):
            self.assertNotIn("approval", self.chat()[0])
            self.post(PHONE, self.phone, self.vote, 409)
        self.assertEqual(self.post(AGENT, self.agent, self.poll)["state"], "expired")
        self.post(AGENT, self.agent, dict(self.req, id=uid(), tool="apply_patch"))
        newest = self.chat()[0]["id"]
        self.post(PHONE, self.phone, dict(self.vote, id=newest))
        self.post(PHONE, self.phone, dict(action="mobile", reply=False))
        self.post(AGENT, self.agent, dict(self.close, id=newest), 409)
        self.assertNotIn("approval", self.chat()[0])
        self.post(AGENT, self.agent, dict(self.req, id=uid()), 409)

    def test_close_and_latest_stop(self):
        self.issue_approval()
        self.post(AGENT, self.agent, answer())
        self.assertNotIn("approval", self.chat()[-1])
        self.post(PHONE, self.phone, self.vote, 409)
        self.post(AGENT, self.agent, self.close, 409)

    def test_full_display_and_single_winner(self):
        for fields in (
            dict(command=" "),
            dict(command="abcdef\u202eghi"),
            dict(command="x" * 6001),
            dict(tool="other"),
        ):
            self.post(AGENT, self.agent, dict(self.req, **fields), 422)
        self.issue_approval()

        def send(decision):
            return self.c.post(
                PHONE, headers=self.phone, json=dict(self.vote, decision=decision)
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(send, ("allow", "deny"))), [200, 409])
        self.post(AGENT, self.agent, self.close)

"""E2E transport through real loopback HTTP; no production endpoints or credentials."""

import base64
import hashlib
import json
import re
import secrets
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_accounts as accounts
import test_mobile_client as mobile

manage = mobile.manage


class FileTransport(unittest.TestCase):
    def setUp(self):
        case = self.case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.phone = case.server()
        self.cfg = case.cfg
        case.enable()
        (case.cwd / "reports").mkdir(mode=0o700)
        (case.cwd / "incoming").mkdir(mode=0o700)
        screen = case.mobile(
            "files", "upload", "--allow", "reports", "--inbox", "incoming", confirm="FILES"
        )
        code = re.search(r"anf_([0-9a-f]{32})([0-9a-f]{64})", screen)
        self.peer, self.key = code.groups()
        self.credential = self.phone.headers["authorization"][7:]
        self.device = dict(device="owner", project="Study", source=self.cfg[2])
        self.secret = secrets.token_hex(32)

    def post(self, action, status=200, auth=None, **data):
        request = dict(action=action, **data)
        self.assertLess(len(json.dumps(request).encode()), 32768)
        result = self.phone.post("/api/preferences", json=request, headers=auth or {})
        self.assertEqual(result.status_code, status, result.text[:160])
        self.assertEqual(result.headers["cache-control"], "no-store")
        return result.json()

    def encrypt(self, payload, *, enroll=False, when=None):
        credential = hashlib.sha256(("agentnote:file:" + self.credential).encode()).hexdigest()
        job = dict(**self.device, id=str(uuid4()), peer=self.peer, credential=credential)
        cipher, aad = manage.file_context(job, self.key if enroll else self.secret, "request")
        iv = secrets.token_bytes(12)
        request = dict(time=when or int(time.time()), payload=payload)
        if enroll:
            request["enroll"] = self.secret
        wire = iv + cipher.encrypt(iv, json.dumps(request).encode(), aad)
        return job, wire

    def submit(self, job, wire, *, auth=None, duplicate=False):
        rid = job["id"]
        self.post("file_open", **self.device, id=rid, peer=self.peer, size=len(wire), auth=auth)
        width = manage.FILE_CHUNK
        for i, start in enumerate(range(0, len(wire), width)):
            block = dict(
                id=rid,
                index=i,
                size=len(wire),
                data=base64.b64encode(wire[start : start + width]).decode(),
            )
            self.post("file_put", auth=auth, **block)
            if duplicate and not i:
                self.post("file_put", status=409, auth=auth, **block)

    def receive(self, job):
        rid = job["id"]
        status = self.post("file_status", id=rid)
        self.assertEqual(status["state"], "ready")
        packets = []
        for i in reversed(range(status["parts"])):
            part = self.post("file_get", id=rid, index=i)["data"]
            packets.append(base64.b64decode(part, validate=True))
        self.post("file_status", id=rid, status=404)
        wire = b"".join(reversed(packets))
        self.assertEqual(len(wire), status["size"])
        self.assertNotIn(b"unreleased-report", wire)
        cipher, aad = manage.file_context(job, self.secret, "response")
        return json.loads(cipher.decrypt(wire[:12], wire[12:], aad))["value"]

    def run_call(self, payload, *, enroll=False):
        job, wire = self.encrypt(payload, enroll=enroll)
        self.assertNotIn(b"unreleased-report", wire)
        self.submit(job, wire, duplicate=True)
        self.assertTrue(manage.file_once(self.cfg))
        return self.receive(job)

    def pair(self):
        status = self.run_call({"op": "status"}, enroll=True)
        self.assertEqual(status["peer"], self.peer)
        self.assertEqual(status["roots"], ["reports"])
        return status

    def test_transfer_and_one_time_receipt(self):
        self.pair()
        directory = self.run_call(dict(op="list"))
        name = "unreleased-report.csv"
        content = b"sample,score\n" + b"S01,32\n" * 17000
        encoded = base64.b64encode(content).decode()
        upload = dict(
            op="upload",
            id=directory["uploadDir"]["id"],
            requestId=uuid4().hex,
            data=encoded,
            name=name,
        )
        job, wire = self.encrypt(upload)
        self.submit(job, wire)
        self.assertTrue(manage.file_once(self.cfg))
        item = self.receive(job)["item"]
        self.assertEqual((self.case.cwd / "incoming" / name).read_bytes(), content)
        received = self.run_call(dict(op="download", id=item["id"], version=item["version"]))
        self.assertEqual(received["data"], encoded)
        # No relay restart or repeated request can execute a consumed envelope twice.
        self.submit(job, wire)
        with patch.object(manage, "file_dispatch") as dispatch:
            self.assertTrue(manage.file_once(self.cfg))
            dispatch.assert_not_called()
        self.post("file_status", id=job["id"], status=403)
        for path in (self.case.home / "data").glob("*.sqlite*"):
            data = path.read_bytes()
            for marker in (
                name.encode(),
                encoded[:100].encode(),
                self.key.encode(),
                self.secret.encode(),
            ):
                self.assertNotIn(marker, data)

    def test_key_rotation_authenticated_ciphertext_and_expiry(self):
        self.pair()
        with manage.mobile_db() as db:
            stored = db.execute("SELECT * FROM file_peers").fetchone()
        self.assertEqual(stored["secret"], self.secret)
        self.assertNotEqual(stored["secret"], self.key)
        # Old pairing material, corruption, wrong context and stale requests are rejected.
        for case in ("used-code", "changed-tag", "mismatched-id", "expired"):
            with self.subTest(case=case):
                job, wire = self.encrypt(
                    {"op": "status"},
                    enroll=case == "used-code",
                    when=int(time.time()) - 721 if case == "expired" else None,
                )
                if case == "changed-tag":
                    wire = wire[:-1] + bytes([wire[-1] ^ 1])
                if case == "mismatched-id":
                    job["id"] = str(uuid4())
                self.submit(job, wire)
                with patch.object(manage, "file_dispatch") as dispatch:
                    self.assertTrue(manage.file_once(self.cfg))
                    dispatch.assert_not_called()
                self.post("file_status", id=job["id"], status=403)
        with patch.object(manage, "listener_node", return_value="other-node"):
            self.assertFalse(manage.file_once(self.cfg))

    def test_device_isolation_revocation_and_limits(self):
        self.pair()
        code = self.post("pair", role="phone", name="Tablet")["code"]
        second = self.post("exchange", auth={"Authorization": "Bearer " + code})["token"]
        other = {"Authorization": "Bearer " + second}
        job, wire = self.encrypt(dict(op="status"))
        self.submit(job, wire)
        for action in ("file_status", "file_cancel"):
            self.post(action, id=job["id"], auth=other, status=404)
        # A peer is bound to its first authenticated login.
        other_job, other_wire = self.encrypt(dict(op="status"))
        self.submit(other_job, other_wire, auth=other)
        self.post("file_open", **self.device, id=str(uuid4()), size=64, peer=self.peer, status=429)
        self.post(
            "file_open",
            **self.device,
            id=str(uuid4()),
            size=manage.FILE_LIMIT + 1,
            peer=self.peer,
            status=422,
        )
        self.post("file_cancel", id=job["id"])
        with patch.object(manage, "file_dispatch") as dispatch:
            self.assertTrue(manage.file_once(self.cfg))
            dispatch.assert_not_called()
        self.post("file_status", id=other_job["id"], auth=other, status=403)
        job, wire = self.encrypt(dict(op="list"))
        self.submit(job, wire)
        self.assertTrue(manage.file_once(self.cfg))
        self.case.mobile("files", "revoke", "--peer", self.peer)
        self.post("file_status", id=job["id"], status=404)
        with manage.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM file_peers").fetchone())
            self.assertFalse(db.execute("SELECT 1 FROM file_receipts").fetchone())
        self.assertFalse(manage.file_once(self.cfg))


class RelayLifetime(accounts.AccountFixture):
    def test_expiration_account_isolation_and_cancel_before_commit(self):
        peer = secrets.token_hex(16)

        def queue():
            rid = str(uuid4())
            self.post(
                accounts.PHONE,
                self.owner,
                dict(
                    action="file_open",
                    id=rid,
                    peer=peer,
                    size=36,
                    device="owner",
                    project="Study",
                    source="Lab",
                ),
            )
            self.post(
                accounts.PHONE,
                self.owner,
                dict(
                    action="file_put",
                    id=rid,
                    index=0,
                    size=36,
                    data=base64.b64encode(bytes(36)).decode(),
                ),
            )
            return rid

        stale = queue()
        active = queue()
        guest = self.guest()
        self.post(accounts.PHONE, guest, dict(action="file_status", id=active), status=404)
        self.post(accounts.PHONE, self.original, dict(action="file_status", id=active), status=401)
        self.post(
            accounts.AGENT, self.original, dict(action="file_claim", source="Other", peers=[peer])
        )
        with self.package.media_lock:
            expired = self.package.file_queue[stale]
            expired.deadline = time.monotonic() - 1
            self.assertEqual(self.package.file_queue[active].status, "queued")
        pending = queue()
        self.assertFalse(expired.parts)
        self.assertIsNone(expired.timer)
        self.post(accounts.PHONE, self.owner, dict(action="file_status", id=stale), status=404)
        self.post(accounts.PHONE, self.owner, dict(action="file_cancel", id=pending))
        claimed = self.post(
            accounts.AGENT, self.original, dict(action="file_claim", source="Lab", peers=[peer])
        )
        self.assertEqual(claimed["job"]["id"], active)
        self.post(accounts.AGENT, self.original, dict(action="file_read", id=active, index=0))
        self.post(accounts.PHONE, self.owner, dict(action="file_cancel", id=active))
        self.post(accounts.AGENT, self.original, dict(action="file_commit", id=active), status=404)
        self.assertFalse(self.package.file_queue)

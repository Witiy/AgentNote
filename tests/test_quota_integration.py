"""Simulated Codex socket → real Bridge presence → temporary API → phone."""

import json
import unittest
from unittest.mock import patch

import test_mobile_client as mobile

manage = mobile.manage


class QuotaIntegration(unittest.TestCase):
    def test_real_presence_and_revocation(self):
        case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        phone = case.server()
        case.enable()
        requests = []

        def codex(conn):
            for line in conn:
                msg = json.loads(line)
                method = msg["method"]
                requests.append(method)
                if method == "initialized":
                    continue
                result = {}
                if method == "account/read":
                    self.assertEqual(msg["params"], {"refreshToken": False})
                    result = dict(
                        account=dict(type="chatgpt", planType="pro", email="alice@example.org")
                    )
                if method == "account/rateLimits/read":
                    self.assertNotIn("params", msg)
                    result = dict(
                        rateLimits=dict(
                            primary=dict(usedPercent=24, windowDurationMins=300),
                            secondary=dict(usedPercent=91, windowDurationMins=10080),
                            credits=dict(balance="private-balance"),
                        )
                    )
                conn.send(json.dumps(dict(id=msg["id"], result=result)))

        self.enterContext(patch.object(mobile, "handle_connection", codex))
        workers = manage.BridgeWorkers(case.cfg, advertise=True)

        def report(t):
            presence = workers.presence(t, {})
            self.assertNotIn("alice", json.dumps(presence))
            self.assertNotIn("private-balance", json.dumps(presence))
            manage.post(case.cfg, dict(action="claim", sessions=[], presence=presence))
            return phone.get("/api/inbox?catalog=1").raise_for_status().json()["bridges"][0]

        self.assertNotIn("quota", report(1))
        self.assertNotIn("account/read", requests)
        flag = manage.quota_file(case.cfg)
        manage.atomic(flag, b"1")
        report(18)
        workers.quota_reader.worker.join(8)
        q = report(36)["quota"]
        self.assertEqual(q["initial"], "a")
        self.assertEqual(q["primary"], dict(remaining=76, minutes=300))
        self.assertEqual(q["secondary"], dict(remaining=9, minutes=10080))
        flag.unlink()
        self.assertNotIn("quota", report(54))
        self.assertEqual(requests.count("account/read"), 1)

"""Web Push over real application routes, with an isolated HTTP transport."""

from unittest.mock import patch

import requests
from test_accounts import AGENT, PHONE, AccountFixture
from test_server import message, subscription


class DesktopPush(AccountFixture):
    def setUp(self):
        self.original_deliver = self.package.push.deliver
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.edge = dict(
            subscription(),
            platform="Windows",
            endpoint="https://wns2-db5p.notify.windows.com/w/?token=X%2F+lab%3D%3D"
            + self._testMethodName,
        )
        self.here = dict(self.edge, action="push_devices")

    def test_edge_subscription_and_actual_webpush_request(self):
        self.post("/api/subscribe", self.phone, self.edge)
        self.assertTrue(self.post(PHONE, self.phone, self.here)["registered"])
        with patch.object(requests.Session, "request", autospec=True) as transport:
            result = requests.Response()
            result.status_code = 200
            transport.return_value = result
            self.push.side_effect = self.original_deliver
            self.post("/api/test-push", self.phone, {"endpoint": self.edge["endpoint"]})
            first = transport.call_args
            self.assertEqual(first.args[2], self.edge["endpoint"])
            self.assertFalse(first.kwargs["allow_redirects"])
            self.assertFalse(first.args[0].trust_env)
            self.assertNotIn(b"AgentNote", first.kwargs["data"])
            self.assertEqual(first.kwargs["headers"]["content-encoding"], "aes128gcm")
            self.post(AGENT, self.agent, message("ask"))
            self.assertEqual(transport.call_count, 2)
        status = self.post(PHONE, self.phone, self.here)
        (device,) = status["devices"]
        self.assertEqual((device["provider"], device["status"]), ("Microsoft WNS", "accepted"))
        self.assertNotIn("token=", str(status))
        self.assertNotIn(self.edge["keys"]["auth"], str(status))

    def test_untrusted_hosts_redirects_and_expiry(self):
        for url in [
            "http://wns2-db5p.notify.windows.com/w/?token=x",
            "https://wns2-db5p.notify.windows.com.example.org/w/",
            "https://wns2-db5p.notify.windows.com@host.invalid/w/",
            "https://wns2-db5p.notify.windows.com:443/w/",
            "https://evilnotify.windows.com/w/",
            "https://wns2-db5p.notify.windows.com/w/#fragment",
            "https://notify.windows.com/w/",
        ]:
            self.post("/api/subscribe", self.phone, dict(self.edge, endpoint=url), 422)
        self.post("/api/subscribe", self.phone, self.edge)
        self.push.return_value = 403
        self.post(AGENT, self.agent, message("ask"))
        self.assertEqual(self.post(PHONE, self.phone, self.here)["devices"][0]["status"], "auth")
        self.push.return_value = 410
        self.post(AGENT, self.agent, message("ask"))
        self.assertEqual(
            self.post(PHONE, self.phone, self.here), dict(registered=False, devices=[])
        )
        with self.package.connect(uid="owner") as db:
            self.assertFalse(
                db.execute(
                    "SELECT * FROM an_push_info WHERE endpoint=?", (self.edge["endpoint"],)
                ).fetchall()
            )

    def test_inventory_isolated_and_detects_stale_keys(self):
        other = self.pair(self.phone, "phone")
        self.post("/api/subscribe", self.phone, self.edge)
        self.post("/api/subscribe", other, dict(subscription(), platform="iPad"))
        self.assertFalse(self.post(PHONE, other, self.here)["registered"])
        self.assertFalse(
            self.post(PHONE, self.phone, dict(self.here, keys=subscription()["keys"]))["registered"]
        )
        self.assertEqual(self.post(PHONE, self.owner, self.here)["devices"], [])
        state = self.post(PHONE, self.phone, self.here)
        self.assertEqual({d["platform"] for d in state["devices"]}, {"Windows", "iPad"})
        self.assertEqual(sum(d["current"] for d in state["devices"]), 1)
        self.assertNotIn("endpoint", str(state))
        self.post("/api/subscribe", other, self.edge, 404)
        self.post("/api/unsubscribe", other, dict(endpoint=self.edge["endpoint"]), 404)

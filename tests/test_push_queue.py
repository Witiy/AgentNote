"""Durability, isolation and failure handling using simulated push services."""

import threading
from unittest.mock import patch

import requests
from test_accounts import AGENT, PHONE, AccountFixture
from test_server import message, subscription


class PushQueue(AccountFixture):
    def setUp(self):
        self.transport = self.package.push.deliver
        super().setUp()
        self.phone = self.guest()
        self.agent = self.pair(self.phone)
        self.sub = subscription()
        self.sub["endpoint"] += self._testMethodName
        self.post("/api/subscribe", self.phone, self.sub)
        self.uid = self.info(self.phone)["uid"]

    def devices(self):
        return self.post(PHONE, self.phone, dict(action="push_devices", **self.sub))["devices"]

    def due(self, **changes):
        with self.package.connect(True) as db:
            db.execute(
                "UPDATE an_push_jobs SET retry_at=1 WHERE uid=? AND status='retry'", (self.uid,)
            )
            if changes.get("expired"):
                db.execute("UPDATE an_push_jobs SET expires_at=1 WHERE uid=?", (self.uid,))
        self.package.drain_pushes()

    def test_slow_failed_phone_does_not_delay_another_or_replay_success(self):
        second = threading.Event()
        slow = self.sub["endpoint"]
        self.post("/api/subscribe", self.phone, dict(subscription(), endpoint=slow + "2"))
        waited = []

        def deliver(sub, *_):
            if sub["endpoint"] == slow:
                waited.append(second.wait(1))
                return 503
            second.set()
            return 201

        self.push.side_effect = deliver
        msg = message("ask")
        self.post(AGENT, self.agent, msg)
        self.assertEqual(waited, [True])
        self.post(AGENT, self.agent, msg)
        self.assertEqual(self.push.call_count, 2)
        self.assertCountEqual(
            [r["recent"][0]["status"] for r in self.devices()], ["retry", "accepted"]
        )
        self.push.side_effect = None
        self.due()
        self.due()
        self.assertEqual(self.push.call_count, 3)
        self.assertEqual(self.push.call_args.args[0]["endpoint"], slow)
        self.assertCountEqual([r["recent"][0]["attempts"] for r in self.devices()], [1, 2])

    def test_retry_rechecks_pause_and_expiry(self):
        self.push.return_value = 502
        self.post(AGENT, self.agent, message("ask"))
        self.due(expired=True)
        self.assertEqual(self.devices()[0]["recent"][0]["status"], "expired")
        self.post(AGENT, self.agent, message("ask"))
        prefs = self.c.get(PHONE, headers=self.phone).json()
        prefs.pop("server_time")
        self.post(PHONE, self.phone, dict(prefs, enabled=False))
        self.due()
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.devices()[0]["recent"][0]["status"], "suppressed")

    def test_subscription_replacement_cancels_retry(self):
        self.push.return_value = 429
        self.post(AGENT, self.agent, message("ask"))
        self.post("/api/subscribe", self.phone, dict(self.sub, keys=subscription()["keys"]))
        self.due()
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.devices()[0]["recent"], [])

    def test_receipts_idempotent_and_scoped(self):
        msg = message("ask")
        self.post(AGENT, self.agent, msg)
        receipt = dict(
            action="push_receipt", id=msg["id"], endpoint=self.sub["endpoint"], state="clicked"
        )
        self.post(PHONE, self.pair(self.phone, "phone"), receipt, 404)
        self.post(PHONE, self.owner, receipt, 404)
        self.post(PHONE, self.phone, receipt)
        first = self.devices()[0]["recent"][0]
        self.assertTrue(first["clicked_at"])
        self.post(PHONE, self.phone, receipt)
        self.post(PHONE, self.phone, dict(receipt, state="received"))
        row = self.devices()[0]["recent"][0]
        self.assertEqual(first["clicked_at"], row["clicked_at"])
        self.assertTrue(row["received_at"])
        self.assertNotIn(self.sub["endpoint"], str(row))
        self.assertNotIn(msg["body"], str(row))

    def test_atomic_enqueue_recovers_after_lifespan_restart(self):
        # Simulate the process stopping after commit but before the HTTP
        # background task. The next startup uses the same on-disk database.
        import asyncio

        with patch.object(self.package, "fanout"):
            self.post(AGENT, self.agent, message("ask"))
        self.assertEqual(self.devices()[0]["recent"][0]["status"], "pending")

        async def restart():
            async with self.package.database.lifespan(self.package.app):
                await asyncio.to_thread(self.package.drain_pushes)
                await asyncio.to_thread(self.package.drain_pushes)

        asyncio.run(restart())
        self.assertEqual(self.push.call_count, 1)
        self.assertEqual(self.devices()[0]["recent"][0]["status"], "accepted")

    def test_retry_rechecks_source_revocation_and_summary_mode(self):
        self.push.return_value = 503
        self.post(PHONE, self.phone, dict(action="mobile", preview="summary"))
        self.post(AGENT, self.agent, message("ask"))
        self.assertIsNotNone(self.push.call_args.args[5])
        self.post(PHONE, self.phone, dict(action="mobile", revision=1, preview="generic"))
        self.due()
        self.assertIsNone(self.push.call_args.args[5])
        device = self.inbox(self.phone)[0]["device"]
        self.post(PHONE, self.phone, dict(action="revoke", id=device))
        self.due()
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.devices()[0]["recent"][0]["status"], "suppressed")

    def test_deleted_phone_reenrolled_during_send_rejects_stale_expiry(self):
        def replace(*_):
            self.post("/api/unsubscribe", self.phone, {"endpoint": self.sub["endpoint"]})
            self.post("/api/subscribe", self.phone, self.sub)
            return 410

        self.push.side_effect = replace
        self.post(AGENT, self.agent, message("ask"))
        self.assertEqual(self.devices()[0]["recent"], [])

    def test_provider_retry_after(self):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "63"
        from pywebpush import WebPushException

        with patch.object(
            self.package.push,
            "webpush",
            side_effect=WebPushException("overload", response=response),
        ):
            self.push.side_effect = self.transport
            self.post(AGENT, self.agent, message("ask"))
        row = self.devices()[0]["recent"][0]
        self.assertEqual(row["status"], "retry")
        self.assertGreaterEqual(row["retry_at"] - row["last_at"], 63)

"""Private foreground invalidation channel. Read-only, bounded and account scoped."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, answer


class InboxWatch(AccountFixture):
    def catalog(self, headers):
        return (
            self.c.get(INBOX + "?catalog=1", headers={**headers, "X-AgentNote-View": "v1;;"})
            .raise_for_status()
            .json()
        )

    def watch(self, headers, value):
        return self.c.get(INBOX, params={"watch": value}, headers=headers)

    def test_change_is_account_local_and_no_lost_wakeup(self):
        guest = self.guest("Lab Guest")
        agent = self.pair(guest)
        owner = self.catalog(self.owner)["cursor"]
        cursor = self.catalog(guest)["cursor"]
        with patch.object(self.package, "WATCH_SECONDS", 0.6):
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(self.watch, guest, cursor)
                self.post(AGENT, agent, answer())
                update = pending.result(timeout=2).raise_for_status().json()
            self.assertEqual(set(update), {"cursor", "changed"})
            self.assertTrue(update["changed"])
            self.assertNotEqual(cursor, update["cursor"])
            self.assertEqual(self.watch(guest, cursor).json(), update)
            self.assertEqual(
                self.watch(self.owner, owner).json(), {"cursor": owner, "changed": False}
            )
            self.assertEqual(self.watch(agent, cursor).status_code, 401)
            self.assertEqual(self.watch(guest, "invalid").status_code, 422)
            self.assertEqual(
                self.c.get(INBOX + "?catalog=1&watch=" + cursor, headers=guest).status_code, 422
            )
            self.assertFalse(self.watch(guest, update["cursor"]).json()["changed"])

    def test_stable_locator_and_refresh(self):
        self.post(AGENT, self.original, answer())
        first = self.catalog(self.owner)
        row = first["catalog"][0]
        self.assertRegex(row["route"], "^[0-9a-f]{32}$")
        self.post(PHONE, self.owner, dict(action="organize", id=row["id"], title="Revised"))
        self.post(AGENT, self.original, answer(body="Second"))
        self.assertTrue(self.watch(self.owner, first["cursor"]).json()["changed"])
        self.assertEqual(self.catalog(self.owner)["catalog"][0]["route"], row["route"])
        result = self.c.get(
            INBOX,
            headers=self.owner,
            params={k: row[k] for k in ("session", "project", "device")} | {"chat": 1},
        )
        self.assertEqual(result.json()["conversation"]["route"], row["route"])

    def test_math_engine_preserves_standalone_distribution(self):
        def asset(name):
            return (
                self.c.get("/api/version", params={"web": name, "v": self.package.VERSION})
                .raise_for_status()
                .content
            )

        core = asset("core.js")
        self.assertLess(len(core), len(asset("app.js")))
        self.assertEqual(core + asset("katex.js"), asset("app.js"))

"""Only explicit, authenticated stable-version lookups may leave this server."""

import io
from unittest.mock import patch

import requests
from test_accounts import AGENT, PHONE, AccountFixture


class Versions(AccountFixture):
    def setUp(self):
        super().setUp()
        self.package.release_check.clear()
        self.enterContext(patch.dict(self.package.BRIDGES, clear=True))

    def test_quota_scoped_expiring_strict_and_revocable(self):
        guest = self.guest()
        sender = self.pair(guest)
        t = self.package.now()
        quota = dict(kind="chatgpt", sampled=t, initial="a", primary=dict(remaining=0))
        report = dict(source="Work", node="a" * 12, daemon=True, sessions={}, quota=quota)

        def submit(status=200):
            self.post(AGENT, sender, dict(action="claim", sessions=[], presence=report), status)

        def nodes(phone):
            return self.c.get("/api/inbox?catalog=1", headers=phone).json()["bridges"]

        submit()
        self.assertEqual(nodes(guest)[0]["quota"], quota)
        self.assertEqual(nodes(self.owner), [])
        for invalid in [
            dict(email="test@example.org"),
            dict(initial="abc"),
            dict(primary=dict(remaining=101)),
        ]:
            report["quota"] = dict(quota, **invalid)
            submit(422)
        report["quota"] = dict(quota, sampled=t - 160)
        submit()
        self.assertNotIn("quota", nodes(guest)[0])
        report["quota"] = quota
        submit()
        del report["quota"]
        submit()
        self.assertNotIn("quota", nodes(guest)[0])

    def test_catalog_includes_only_own_nodes_and_can_mix_versions(self):
        phone = self.guest()
        sender = self.pair(phone)
        for who, version, node in [
            (sender, "0.9.9", "a"),
            (sender, "", "b"),
            (self.original, "0.9.7", "c"),
        ]:
            report = dict(source="Work", node=node * 12, daemon=True, sessions={})
            if version:
                report["version"] = version
            self.post(AGENT, who, dict(action="claim", sessions=[], presence=report))
        with patch.object(requests.Session, "get") as net:
            result = self.c.get("/api/inbox?catalog=1", headers=phone).json()
            self.assertTrue(result["supports_versions"])
            self.assertEqual({b.get("version") for b in result["bridges"]}, {"0.9.9", None})
            net.assert_not_called()

    def test_fixed_lookup_and_cache(self):
        with patch.object(requests.Session, "get", autospec=True) as net:
            query = dict(action="check_version")
            self.post(PHONE, self.owner, dict(query, url="https://example.org"), 422)
            net.assert_not_called()
            response = requests.Response()
            response.status_code = 200
            response.raw = io.BytesIO(b"0.10.0\n")
            net.return_value = response
            for _ in range(2):
                self.assertEqual(self.post(PHONE, self.owner, query), {"stable": "0.10.0"})
            net.assert_called_once()
            self.assertFalse(net.call_args.args[0].trust_env)
            self.assertFalse(net.call_args.kwargs["allow_redirects"])
            self.assertEqual(
                net.call_args.args[1],
                "https://raw.githubusercontent.com/Witiy/AgentNote/stable/VERSION",
            )

    def test_reject_redirects_malformed_and_offline(self):
        for code, raw in [(301, b"1.0.0"), (200, b"unsafe"), (200, b"0.9.9\nmore"), (0, b"")]:
            self.package.release_check.clear()
            with patch.object(requests.Session, "get") as net:
                response = requests.Response()
                response.status_code = code
                response.raw = io.BytesIO(raw)
                net.return_value = response
                if not code:
                    net.side_effect = requests.Timeout
                for _ in range(2):
                    self.post(PHONE, self.owner, {"action": "check_version"}, 503)
                net.assert_called_once()

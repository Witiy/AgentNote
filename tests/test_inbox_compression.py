"""Exercise negotiated inbox transfer with temporary accounts and the HTTP stack."""

from unittest.mock import patch

from test_accounts import AGENT, PHONE, AccountFixture
from test_conversations import INBOX, answer


class InboxCompression(AccountFixture):
    def fill(self):
        for i in range(4):
            self.post(
                AGENT,
                self.original,
                answer(body=f"Report {i}", full_text=f"第 {i} 轮完整回答。" * 250),
            )

    def fetch(self, encoding, **params):
        headers = {**self.owner, "Accept-Encoding": encoding}
        response = self.c.get(INBOX, headers=headers, params=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["vary"], "Accept-Encoding")
        self.assertEqual(response.headers["cache-control"], "no-store")
        return response

    def test_catalog_and_chat_keep_exact_json(self):
        self.fill()
        with patch.object(self.package, "now", return_value=self.package.now()):
            catalog = self.fetch("identity", catalog=1)
            item = catalog.json()["catalog"][0]
            chat = {key: item[key] for key in ("device", "project", "session")}
            for params in (dict(catalog=1), dict(chat=1, **chat), dict(id=item["id"])):
                with self.subTest(params=params):
                    plain = self.fetch("identity", **params)
                    packed = self.fetch("br, GZip; q=0.8", **params)
                    self.assertEqual(packed.headers["content-encoding"], "gzip")
                    # TestClient decodes the body but leaves the on-wire length intact.
                    self.assertEqual(packed.content, plain.content)
                    self.assertLess(int(packed.headers["content-length"]), len(plain.content))

    def test_negotiation_and_small_body(self):
        self.assertNotIn("content-encoding", self.fetch("gzip").headers)
        required = self.fetch("gzip, identity;q=0")
        self.assertEqual(required.headers["content-encoding"], "gzip")
        self.fill()
        for encoding in ("", "br", "notgzip", "gzip;q=0, *", "identity, gzip;q=0.1", "gzip;q=x"):
            with self.subTest(encoding=encoding):
                plain = self.fetch(encoding)
                self.assertNotIn("content-encoding", plain.headers)
                self.assertEqual(int(plain.headers["content-length"]), len(plain.content))
        for encoding in ("*", "*;q=0, gzip"):
            self.assertEqual(self.fetch(encoding).headers["content-encoding"], "gzip")

    def test_missing_or_conflicting_encoding_headers_use_plain_json(self):
        self.fill()
        # Drop TestClient's built-in gzip advertisement to simulate old clients.
        del self.c.headers["accept-encoding"]
        for encodings in ([], ["gzip", "gzip;q=0.000"]):
            headers = list(self.owner.items()) + [("Accept-Encoding", v) for v in encodings]
            response = self.c.get(INBOX, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("content-encoding", response.headers)
            self.assertEqual(len(response.json()["items"]), 4)

    def test_auth_errors_and_other_routes_are_unchanged(self):
        headers = {**self.owner, "Accept-Encoding": "gzip"}
        for url, auth, status in (
            (INBOX, self.original, 401),
            (INBOX + "?chat=1", headers, 422),
            (PHONE, headers, 200),
        ):
            with self.subTest(url=url):
                response = self.c.get(url, headers=auth)
                self.assertEqual(response.status_code, status)
                self.assertNotIn("content-encoding", response.headers)
                self.assertNotIn("vary", response.headers)
                self.assertEqual(response.headers["cache-control"], "no-store")

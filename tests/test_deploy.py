"""Validate host and allowlist input without changing any service or firewall."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import render


class DeploymentTests(unittest.TestCase):
    def test_templates(self):
        for host in ("notes.example.org", "203.0.113.4"):
            for port in (443, 8443):
                with self.subTest(host=host, port=port):
                    text = render.caddyfile(host, port)
                    self.assertIn(f"https://{host}:{port}", text)
                    self.assertIn("header_up X-AgentNote-Peer {http.request.remote.host}", text)
                    self.assertEqual("profile shortlived" in text, host == "203.0.113.4")
                    self.assertNotIn("__", text)

    def test_invalid_host(self):
        for host in (
            "agent.org:8443",
            "https://example.org",
            "not.valid\n",
            "203.0.999.2",
            "{env.X}",
            "localhost",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                render.caddyfile(host)

    def test_senders(self):
        for bad in (
            "",
            "127.0.0.1,",
            "0.0.0.0/0",
            "192.0.2.5\nAGENTNOTE_PROXY=0",
            "::/0",
            "*,192.0.2.1",
        ):
            with self.subTest(value=bad), self.assertRaises(ValueError):
                render.environment(bad)
        self.assertEqual(
            render.environment("127.0.0.1,2001:db8:1::/48"),
            "AGENTNOTE_SENDERS=127.0.0.1/32,2001:db8:1::/48\n",
        )
        self.assertEqual(render.environment("*"), "AGENTNOTE_SENDERS=*\n")

"""Bridge media transport selection on old services and old IP gateways."""

import json
import unittest
from unittest.mock import patch

import test_media as media

manage = media.manage
CAPABILITIES = "/api/version?media=1"


class ClientMediaCompatibility(unittest.TestCase):
    def test_sender_gateway_allows_only_original_messages_path(self):
        case = media.MediaTransfer("test_desktop_round_trip_and_separate_rate_budget")
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.enable()
        case.deliver()
        relay = manage.MediaRelay(case.cfg)
        real_api = manage.api
        seen = []

        def gateway(url, path, token=None, payload=None):
            self.assertEqual(url, case.cfg[0])
            if path == CAPABILITIES:
                self.assertIsNone(token)
                self.assertIsNone(payload)
                seen.append(("probe", None))
            else:
                self.assertEqual(path, "/api/messages")
                self.assertEqual(token, case.cfg[1])
                self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False).encode()), 32768)
                seen.append((payload["action"], payload.get("index", payload.get("error"))))
            return real_api(url, path, token, payload)

        with patch.object(manage, "api", gateway):
            manage.media_once(case.cfg, relay)
            path = case.ticket("图 one.pdf")
            manage.media_once(case.cfg, relay)
            self.assertEqual(case.phone.get(path).raise_for_status().content, media.PDF)
            self.assertEqual(seen.count(("probe", None)), 1)
            self.assertEqual(seen.count(("media_claim", None)), 2)
            self.assertCountEqual(
                [index for action, index in seen if action == "media_upload"],
                range((len(media.PDF) + manage.MEDIA_CHUNK - 1) // manage.MEDIA_CHUNK),
            )
            path = case.ticket()
            case.case.mobile("media", "off")
            self.assertEqual(seen[-1], ("media_revoke", None))
            self.assertEqual(case.phone.get(path).status_code, 404)
            case.enable()
            path = case.ticket()
            with patch.object(manage, "media_file", side_effect=AssertionError):
                manage.media_once(case.cfg, relay)
            self.assertEqual(seen[-1], ("media_upload", "denied"))
            self.assertEqual(case.phone.get(path).status_code, 409)

    def test_legacy_server_preserves_payload_and_periodically_rechecks(self):
        cfg = ("https://example.org", "agent", "demo")
        relay = manage.MediaRelay(cfg)
        with (
            patch.object(manage, "api", return_value=(200, {"version": "0.8.1"})) as api,
            patch.object(manage.time, "monotonic", return_value=1) as now,
        ):
            for action in ("claim", "upload", "revoke"):
                relay.post(action, {"test": 1})
                api.assert_called_with(cfg[0], "/api/media/" + action, cfg[1], {"test": 1})
            self.assertEqual(api.call_count, 4)
            now.return_value = 302
            api.return_value = 200, {"media_actions": True}
            relay.post("upload", {"test": 2})
            api.assert_called_with(cfg[0], "/api/media/upload", cfg[1], {"test": 2})
            relay.post("claim", {"source": cfg[2]})
            api.assert_called_with(
                cfg[0], "/api/messages", cfg[1], {"action": "media_claim", "source": cfg[2]}
            )

    def test_denials_and_rollback_never_replay_an_authenticated_request(self):
        cfg = ("https://example.org", "agent", "demo")
        for status in (403, 404, 405, 422):
            relay = manage.MediaRelay(cfg)
            answers = [
                (200, {"media_actions": True}),
                (status, {}),
                (200, {"version": "0.8.1"}),
                (200, {"job": None}),
            ]
            with (
                self.subTest(status=status),
                patch.object(manage, "api", side_effect=answers) as api,
            ):
                self.assertEqual(relay.post("claim", {"source": "demo"}), (status, {}))
                self.assertEqual(api.call_count, 2)
                self.assertEqual(relay.post("claim", {"source": "demo"}), (200, {"job": None}))
                self.assertEqual(
                    [call.args[1] for call in api.call_args_list],
                    [CAPABILITIES, "/api/messages", CAPABILITIES, "/api/media/claim"],
                )

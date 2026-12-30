"""Only a delivered, opt-in Markdown link can authorize a one-shot media read."""

import base64
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import test_mobile_client as mobile

manage = mobile.manage
common = mobile.common
hook = mobile.hook
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
PDF = b"%PDF-1.7\n" + bytes(range(256)) * 10000 + b"\n%%EOF\n"


class MediaSafety(unittest.TestCase):
    def test_links(self):
        sample = (
            "![panel](./figure.png) [report](<图 one.PDF>)\n"
            '![panel](./figure.png "title")\n'
            "    [indented](no.pdf)\n"
            "\x60[example](no.pdf)\x60\n"
            "\x60\x60[example](no.pdf) \x60 [example](no.png)\x60\x60\n"
            "\x60\x60\x60markdown\n[x](a.jpg)\n\x60\x60\x60\n"
            "~~~\n[x](b.jpg)\n~~~\n"
            "[ignore](a.txt)\n"
        )
        self.assertEqual(
            hook.media_links(sample),
            {hashlib.sha256(name.encode()).hexdigest() for name in ["./figure.png", "图 one.PDF"]},
        )
        self.assertEqual(len(hook.media_links("[x](p.jpg)" * 10000)), 1)
        self.assertEqual(len(hook.media_links("".join(f"[x]({i}.png)" for i in range(100)))), 64)

    def test_file_boundaries(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cwd = root / "study"
        cwd.mkdir()
        outside = root / "other.png"
        outside.write_bytes(PNG)
        (cwd / "one.png").symlink_to(outside)
        (cwd / "linked").symlink_to(root, target_is_directory=True)
        (cwd / "hard.png").hardlink_to(outside)
        (cwd / ".keys").mkdir()
        (cwd / ".keys" / "secret.png").write_bytes(PNG)
        os.mkfifo(cwd / "fifo.png")
        (cwd / "fake.png").write_bytes(b"<svg/>")
        (cwd / "example.pdf").write_bytes(b"<html>%%EOF")
        (cwd / "large.png").write_bytes(PNG[:16] + b"\x7f\xff\xff\xff" + PNG[20:])
        (cwd / "huge.pdf").write_bytes(PDF * 4)
        (cwd / "figure 1.png").write_bytes(PNG)
        for ref in (
            "../other.png",
            "%2e%2e%2fother.png",
            str(outside),
            "one.png",
            "linked/other.png",
            "hard.png",
            ".keys/secret.png",
            "fifo.png",
            "fake.png",
            "large.png",
            "huge.pdf",
            "example.pdf",
            "data:image/png;x",
            "https://example.org/a.jpg",
            "file://" + str(outside),
        ):
            with (
                self.subTest(ref=ref),
                self.assertRaises((OSError, ValueError, manage.MediaFailure)),
            ):
                manage.media_file(str(cwd), ref)
        self.assertEqual(manage.media_file(str(cwd), "./figure%201.png"), PNG)
        self.assertEqual(manage.media_file(str(cwd), str(cwd / "figure 1.png")), PNG)

    def test_headers(self):
        jpeg = b"\xff\xd8\xff\xe0\x00\x04\x00\x00\xff\xc2\x00\x08\x08\x00\x05\x00\x09\x00"
        webp = (
            b"RIFF\x18\x00\x00\x00WEBPVP8X\x0a\x00\x00\x00\x00\x00\x00\x00\x08\x00\x00\x04\x00\x00"
        )
        self.assertEqual(manage.media_dimensions(PNG, ".png"), (1, 1))
        self.assertEqual(manage.media_dimensions(jpeg, ".jpeg"), (9, 5))
        self.assertEqual(manage.media_dimensions(webp, ".webp"), (9, 5))
        with self.assertRaises(manage.MediaFailure):
            manage.media_dimensions(jpeg[:-5], ".jpg")
        with self.assertRaises(manage.MediaFailure):
            manage.media_dimensions(webp[:20] + b"\x02" + webp[21:], ".webp")


class MediaTransfer(unittest.TestCase):
    def setUp(self):
        case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.case = case
        self.phone = case.server()
        self.cfg = case.cfg
        case.enable()
        (case.cwd / "plot.png").write_bytes(PNG)
        (case.cwd / "图 one.pdf").write_bytes(PDF)
        self.agent = {"Authorization": "Bearer " + self.cfg[1]}

    def enable(self):
        self.case.mobile("media", "on", confirm="MEDIA")

    def deliver(self, text="![图](plot.png) [报告](<图 one.pdf>)"):
        self.case.trigger(last_assistant_message=text)
        self.item = self.phone.get("/api/inbox").raise_for_status().json()["items"][0]
        self.mid = self.item["id"]

    def ticket(self, ref="plot.png"):
        result = self.phone.post("/api/media", json=dict(mid=self.mid, ref=ref))
        self.assertEqual(result.status_code, 200, result.text)
        return "/api/media/" + result.json()["id"]

    def read(self, ref, mime, content):
        path = self.ticket(ref)
        self.assertEqual(self.phone.get(path).status_code, 202)
        manage.media_once(self.cfg)
        result = self.phone.get(path)
        self.assertEqual(result.status_code, 200, str(result.content[:160]))
        self.assertEqual(result.headers["content-type"], mime)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(result.headers["x-content-type-options"], "nosniff")
        self.assertEqual(result.content, content)
        self.assertEqual(self.phone.get(path).status_code, 404)

    def test_desktop_round_trip_and_separate_rate_budget(self):
        self.enable()
        with patch.object(manage, "media_file", side_effect=AssertionError):
            self.deliver()
            manage.media_once(self.cfg)
        self.read("plot.png", "image/png", PNG)
        # More than 90 authenticated parts, each constrained by the original gateway.
        self.read("图 one.pdf", "application/pdf", PDF)
        self.assertEqual(self.phone.get("/api/inbox").status_code, 200)
        self.assertFalse((self.case.home / "proxy.log").exists())

    def test_gateway_actions_share_authorization_and_single_use(self):
        self.enable()
        self.deliver()
        self.assertIs(self.phone.get("/api/inbox").json()["media_actions"], True)
        self.assertIs(self.phone.get("/api/version?media=1").json()["media_actions"], True)

        def phone(action, **fields):
            return self.phone.post("/api/preferences", json=dict(action=action, **fields))

        def bridge(action, **fields):
            return self.phone.post(
                "/api/messages", headers=self.agent, json=dict(action=action, **fields)
            )

        request = dict(mid=self.mid, ref="plot.png")
        self.assertEqual(phone("media_request", **request, extra=True).status_code, 422)
        self.assertEqual(phone("media_request", mid=self.mid, ref="other.png").status_code, 404)
        self.assertEqual(phone("media_claim", source="school").status_code, 422)
        self.assertEqual(bridge("media_request", **request).status_code, 422)
        ticket = phone("media_request", **request).raise_for_status().json()["id"]
        self.assertEqual(phone("media_fetch", id=ticket).status_code, 202)
        self.assertEqual(phone("media_fetch", id=ticket, source="school").status_code, 422)
        self.assertIsNone(bridge("media_claim", source="other").json()["job"])
        self.assertEqual(bridge("media_claim", source="school").json()["job"]["id"], ticket)
        part = dict(id=ticket, data=base64.b64encode(PNG).decode(), size=len(PNG), index=0)
        self.assertEqual(bridge("media_upload", **part, error="transfer").status_code, 422)
        bridge("media_upload", **part).raise_for_status()
        result = phone("media_fetch", id=ticket).raise_for_status()
        self.assertEqual(result.content, PNG)
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(self.phone.get("/api/media/" + ticket).status_code, 404)
        ticket = self.ticket().split("/")[-1]
        phone("media_cancel", id=ticket).raise_for_status()
        self.assertEqual(phone("media_fetch", id=ticket).status_code, 404)
        ticket = phone("media_request", **request).json()["id"]
        bridge("media_revoke", source="school", project="Study").raise_for_status()
        self.assertEqual(phone("media_fetch", id=ticket).status_code, 404)
        phone("mobile", sync=False).raise_for_status()
        blocked = phone("media_request", **request)
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("同步", blocked.json()["detail"])

    def test_gateway_reader_modules_match_the_original_assets(self):
        for asset in ("pdf.min.mjs", "pdf.worker.min.mjs", "LICENSE"):
            original = self.phone.get("/api/pdfjs/5.6.205/" + asset).raise_for_status()
            result = self.phone.get("/api/version?pdfjs=5.6.205&asset=" + asset)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.headers["content-type"], original.headers["content-type"])
            self.assertEqual(result.headers["content-encoding"], "gzip")
            self.assertEqual(result.content, original.content)
        for query in ("pdfjs=5.6.205&asset=other", "pdfjs=latest&asset=pdf.min.mjs"):
            self.assertEqual(self.phone.get("/api/version?" + query).status_code, 404)

    def test_followup_without_new_turn_on_preview(self):
        self.enable()
        self.deliver("initial")
        self.phone.post(
            "/api/questions/" + self.mid + "/reply", json=self.case.event
        ).raise_for_status()
        with patch.dict(os.environ, TEST_ANSWER="[图](plot.png)"):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        result = self.phone.get("/api/inbox").json()["items"][0]
        self.assertEqual(result["parent_id"], self.mid)
        self.mid = result["id"]
        self.read("plot.png", "image/png", PNG)
        self.assertEqual((self.case.home / "proxy.log").read_text().count("turn/start"), 1)

    def lose_answer_receipt(self):
        self.enable()
        self.deliver("initial")
        self.phone.post(
            "/api/questions/" + self.mid + "/reply", json=self.case.event
        ).raise_for_status()
        notify = hook.notify

        def interrupted(cfg, payload):
            notify(cfg, payload)
            raise ConnectionError()

        with (
            patch.dict(os.environ, TEST_ANSWER="[图](plot.png)"),
            patch.object(hook, "notify", side_effect=interrupted),
        ):
            manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertTrue(manage.pending_tasks(self.cfg))
        self.mid = self.phone.get("/api/inbox").json()["items"][0]["id"]
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM media_refs").fetchone())
            row = db.execute("SELECT * FROM pending_media").fetchone()
            self.assertEqual(row["mid"], self.mid)
            self.assertNotIn("plot.png", str(tuple(row)))

    def test_lost_receipt_restores_original_media_without_resending(self):
        self.lose_answer_receipt()
        manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertFalse(manage.pending_tasks(self.cfg))
        self.read("plot.png", "image/png", PNG)
        self.assertEqual((self.case.home / "proxy.log").read_text().count("turn/start"), 1)
        with common.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM pending_media").fetchone())

    def test_lost_receipt_cannot_reuse_a_replaced_media_grant(self):
        self.lose_answer_receipt()
        self.case.mobile("media", "off")
        self.enable()
        manage.BridgeWorkers(self.cfg).poll(once=True)
        self.assertFalse(manage.pending_tasks(self.cfg))
        path = self.ticket()
        with patch.object(manage, "media_file", side_effect=AssertionError):
            manage.media_once(self.cfg)
        self.assertEqual(self.phone.get(path).status_code, 409)

    def test_grant_epoch_and_local_manifest(self):
        self.case.mobile("media", "on", confirm="NO")
        self.deliver()
        with patch.object(manage, "api", side_effect=AssertionError):
            manage.media_once(self.cfg)
        self.assertIn("图片和 PDF 关闭", self.case.mobile("list"))
        self.enable()
        with patch.object(manage, "api", return_value=(405, {})):
            self.assertEqual(manage.media_once(self.cfg), 120)
        path = self.ticket()
        with patch.object(manage, "media_file", side_effect=AssertionError):
            manage.media_once(self.cfg)
        self.assertEqual(self.phone.get(path).status_code, 409)
        self.case.turn = self.case.hook["turn_id"] = str(uuid4())
        self.deliver()
        job = dict(mid=self.mid, session=self.item["session"], project="Study", ref="plot.png")
        manage.media_grant(self.cfg, job)
        for changes in (
            dict(mid=str(uuid4())),
            dict(project="Other"),
            dict(session="x"),
            dict(ref="a.pdf"),
        ):
            with self.assertRaises(manage.MediaFailure):
                manage.media_grant(self.cfg, {**job, **changes})
        path = self.ticket()
        manage.media_once(self.cfg)
        self.case.mobile("media", "off")
        self.assertEqual(self.phone.get(path).status_code, 404)
        self.enable()
        path = self.ticket()
        manage.media_once(self.cfg)
        result = self.phone.get(path)
        self.assertEqual(result.status_code, 409)
        self.assertNotIn(str(self.case.cwd), result.text)
        self.assertIn(self.item["session"], common.bindings(self.cfg))

    def test_wrong_roles_cancel_and_phone_isolation(self):
        self.enable()
        self.deliver()
        for ref, code in (
            ("other.png", 404),
            ("https://example.org/file.png", 422),
            ("x.svg", 422),
        ):
            self.assertEqual(
                self.phone.post("/api/media", json=dict(mid=self.mid, ref=ref)).status_code, code
            )
        self.assertEqual(
            self.phone.post("/api/media/claim", json={"source": "school"}).status_code, 401
        )
        path = self.ticket()
        pair = self.phone.post(
            "/api/preferences", json=dict(action="pair", role="phone", name="other")
        ).json()
        other = self.phone.post(
            "/api/preferences",
            headers={"Authorization": "Bearer " + pair["code"]},
            json={"action": "exchange"},
        ).json()
        headers = {"Authorization": "Bearer " + other["token"]}
        self.assertEqual(self.phone.get(path, headers=headers).status_code, 404)
        self.assertEqual(self.phone.post(path, headers=headers, json={}).status_code, 404)
        self.assertEqual(self.phone.get(path, headers=self.agent).status_code, 401)
        wrong = self.phone.post("/api/media/claim", headers=self.agent, json={"source": "other"})
        self.assertIsNone(wrong.json()["job"])
        self.assertEqual(self.phone.post(path, json={}).status_code, 200)
        self.assertEqual(self.phone.get(path).status_code, 404)

    def test_duplicate_parts_and_revoked_policy(self):
        self.enable()
        self.deliver()
        path = self.ticket()
        job = self.phone.post(
            "/api/media/claim", headers=self.agent, json={"source": "school"}
        ).json()["job"]
        part = dict(
            id=job["id"],
            index=0,
            size=len(PDF),
            data=base64.b64encode(PDF[: manage.MEDIA_CHUNK]).decode(),
        )

        def send():
            return self.phone.post("/api/media/upload", headers=self.agent, json=part)

        self.assertEqual(send().status_code, 200)
        self.assertEqual(send().status_code, 409)
        self.assertEqual(self.phone.get(path).json()["received"], manage.MEDIA_CHUNK)
        self.phone.post(
            "/api/preferences", json=dict(action="mobile", sync=False)
        ).raise_for_status()
        self.assertEqual(self.phone.get(path).status_code, 403)
        self.assertEqual(send().status_code, 404)

    def test_no_cross_account_or_recalled_ticket(self):
        self.enable()
        self.deliver()
        path = self.ticket()
        invite = self.phone.post(
            "/api/preferences", json=dict(action="invite", name="Guest")
        ).json()
        guest = self.phone.post(
            "/api/preferences",
            headers={"Authorization": "Bearer " + invite["code"]},
            json={"action": "exchange"},
        ).json()
        headers = {"Authorization": "Bearer " + guest["token"]}
        self.assertEqual(self.phone.get(path, headers=headers).status_code, 404)
        self.assertEqual(
            self.phone.post(
                "/api/media", headers=headers, json=dict(mid=self.mid, ref="plot.png")
            ).status_code,
            404,
        )
        job = self.phone.post(
            "/api/media/claim", headers=self.agent, json={"source": "school"}
        ).json()["job"]
        fake = b"<svg/>"
        part = dict(id=job["id"], index=0, size=len(fake), data=base64.b64encode(fake).decode())
        self.phone.post("/api/media/upload", headers=self.agent, json=part).raise_for_status()
        result = self.phone.get(path)
        self.assertEqual(result.status_code, 409)
        self.assertNotIn("<svg", result.text)
        path = self.ticket()
        self.case.mobile("disable")
        self.assertEqual(self.phone.get(path).status_code, 404)

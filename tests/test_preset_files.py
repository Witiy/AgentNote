"""Run permission presets against a temporary project, SQLite and a paired file client."""

import base64
import json
import os
import re
import secrets
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_mobile_manage as menus

common, manage = menus.common, menus.manage
FULL = ("p", "3", "s", "results", "uploads", "WRITE", "LIVE", "STOP", "APPROVE", "FILES")
DAILY = ("p", "2", "s", "results", "SAVE", "FILES")


class PresetFiles(unittest.TestCase):
    def setUp(self):
        fx = self.fx = menus.ManageTests("test_runtime_status_checks_only_saved_permissions")
        self.addCleanup(fx.doCleanups)
        fx.setUp()
        self.enterContext(patch.dict(os.environ, CODEX_HOME=str(fx.home / "codex")))
        self.revoke = self.enterContext(patch.object(manage, "file_revoke"))
        self.cli, self.row = fx.cli, fx.row
        self.results, self.uploads = fx.cwd / "results", fx.cwd / "uploads"
        for directory in (self.results, self.uploads):
            directory.mkdir(mode=0o700)
        (self.results / "notes.txt").write_text("sample")
        (fx.cwd / "outside.txt").write_text("private")

    def pair(self, output):
        # Enroll a real file peer using only the one-time code shown by the preset.
        codes = re.findall(r"anf_([0-9a-f]{32})([0-9a-f]{64})", output)
        self.assertEqual(len(codes), 1)
        peer, secret = codes[0]
        job = dict(
            device="owner",
            project=self.row()["project"],
            id=str(uuid4()),
            credential=secrets.token_hex(32),
            peer=peer,
        )
        row = manage.file_peer(self.fx.cfg, job)
        request = dict(
            time=int(time.time()), payload={"op": "status"}, enroll=secrets.token_hex(32)
        )
        cipher, aad = manage.file_context(job, secret, "request")
        nonce = secrets.token_bytes(12)
        wire = nonce + cipher.encrypt(nonce, json.dumps(request).encode(), aad)
        grant, _, _ = manage.file_accept(self.fx.cfg, job, row, wire)
        return grant

    def upload(self, grant, folder):
        manage.file_rpc(
            grant,
            dict(
                op="upload",
                id=manage.file_entry(grant, folder)["id"],
                name="new.txt",
                requestId=uuid4().hex,
                data=base64.b64encode(b"new").decode(),
            ),
        )

    def test_daily_pair_reads_only_selected_roots_then_notifications_revoke_access(self):
        grant = self.pair(self.cli(*DAILY, "q"))
        self.assertEqual(manage.permission_settings(self.row())["files"], "readonly")
        self.assertIsNone(self.row()["desktop_steer_epoch"])
        self.assertEqual(grant["roots"], ["results"])
        entry = manage.file_entry(grant, "results/notes.txt")
        ref = dict(id=entry["id"], version=entry["version"])
        self.assertEqual(manage.file_rpc(grant, dict(op="preview", **ref))["text"], "sample")
        with self.assertRaises(common.AgentNoteError):
            manage.file_entry(grant, "outside.txt")
        with self.assertRaises(common.AgentNoteError):
            self.upload(grant, "results")
        self.cli("p", "1", "s", "SAVE", "q")
        self.assertIsNone(manage.permission_settings(self.row())["files"])
        self.assertFalse(self.row()["reply"])
        self.assertIsNone(manage.file_grant(grant["scope"], grant["peer"]))
        with self.assertRaises(common.AgentNoteError):
            manage.file_rpc(grant, dict(op="preview", **ref))
        self.assertIn(grant["peer"], self.revoke.call_args.args[1])

    def test_full_upload_is_add_only_and_reapplying_preserves_bound_peer(self):
        grant = self.pair(self.cli(*FULL, "q"))
        before = self.row()
        self.assertEqual(manage.permission_settings(before)["files"], "upload")
        self.assertTrue(before["desktop_steer_epoch"])
        self.assertIsNone(before["prefix_epoch"])
        self.assertFalse(manage.quota_file(self.fx.cfg).exists())
        self.upload(grant, "uploads")
        self.assertEqual((self.uploads / "new.txt").read_bytes(), b"new")
        for folder in ("results", "uploads"):
            with self.subTest(folder=folder), self.assertRaises(common.AgentNoteError):
                self.upload(grant, folder)
        output = self.cli("p", "3", "s", "q")
        self.assertNotIn("anf_", output)
        self.assertEqual(before, self.row())
        self.assertEqual(manage.file_grant(grant["scope"], grant["peer"]), grant)
        self.assertNotIn(before["project_key"], output)
        self.cli("l", "s", "SAVE", "q")
        self.assertIsNone(self.row()["desktop_steer_epoch"])
        output = self.cli("p", "3", "s", "SAVE", "LIVE", "q")
        self.assertNotIn("anf_", output)
        self.assertTrue(self.row()["desktop_steer_epoch"])
        self.assertEqual(manage.file_grant(grant["scope"], grant["peer"]), grant)

    def test_independent_file_and_desktop_overrides_before_and_after_save(self):
        self.cli("p", "3", "g", "4", "s", "WRITE", "LIVE", "STOP", "APPROVE", "q")
        before = self.row()
        self.assertTrue(before["desktop_steer_epoch"])
        self.assertIsNone(manage.file_grant(before["scope"]))
        grant = self.pair(self.cli("g", "1", "results", "FILES", "q"))
        self.assertEqual(before["desktop_steer_epoch"], self.row()["desktop_steer_epoch"])
        self.cli("l", "s", "SAVE", "q")
        self.assertIsNone(self.row()["desktop_steer_epoch"])
        self.assertEqual(manage.file_grant(grant["scope"], grant["peer"]), grant)
        self.assertIsNone(manage.matched_preset(manage.permission_settings(self.row())))

    def test_full_draft_can_disable_desktop_and_keep_readonly_files(self):
        grant = self.pair(
            self.cli(
                "p", "3", "l", "g", "1", "s", "results", "WRITE", "STOP", "APPROVE", "FILES", "q"
            )
        )
        self.assertIsNone(self.row()["desktop_steer_epoch"])
        self.assertTrue(self.row()["project_key"])
        self.assertFalse(grant["upload"])
        with self.assertRaises(common.AgentNoteError):
            self.upload(grant, "results")

    def test_cancel_preserves_previous_permission_epochs_and_enrollment(self):
        grant = self.pair(self.cli(*DAILY, "q"))
        before = self.row()
        for gate in ("WRITE", "LIVE", "STOP", "APPROVE", "FILES"):
            with self.subTest(gate=gate):
                output = self.cli(*FULL[: FULL.index(gate)], "no", "q")
                self.assertNotIn("anf_", output)
                self.assertEqual(self.row(), before)
                self.assertEqual(manage.file_grant(grant["scope"], grant["peer"]), grant)
        self.revoke.assert_not_called()

    def test_rotation_updates_pairing_and_keeps_unshared_files_inaccessible(self):
        grant = self.pair(self.cli(*DAILY, "q"))
        current = self.pair(self.cli(*FULL, "q"))
        self.assertNotEqual(grant["scope"], current["scope"])
        self.assertNotEqual(grant["epoch"], current["epoch"])
        self.assertIsNone(manage.file_grant(grant["scope"], grant["peer"]))
        self.assertIn(grant["peer"], self.revoke.call_args.args[1])
        with self.assertRaises(common.AgentNoteError):
            manage.file_entry(current, "outside.txt")
        self.upload(current, "uploads")

    def test_legacy_media_is_disabled_only_after_successful_enrollment(self):
        self.cli("18", "s", "SAVE", "q")
        before = self.row()
        self.assertTrue(before["media_epoch"])
        self.cli(*DAILY[:-1], "no", "q")
        self.assertEqual(self.row(), before)
        self.fx.stop_media.assert_not_called()
        self.pair(self.cli(*DAILY, "q"))
        self.assertIsNone(self.row()["media_epoch"])
        self.fx.stop_media.assert_called_once_with(self.fx.cfg, before)
        self.cli("g", "4", "q")
        self.assertIsNone(self.row()["media_epoch"])

    def test_bad_roots_or_abandoned_input_never_grant_desktop_control(self):
        self.cli("p", "3", "s", "", "q")
        self.cli("p", "3", "s", "results", "", "q")
        self.assertIsNone(self.row())
        (self.fx.cwd / "link").symlink_to(self.results)
        for roots, upload in (("link", "uploads"), ("results", "results"), ("results", "..")):
            with self.subTest(roots=roots, upload=upload):
                output = self.cli("p", "3", "s", roots, upload, "q")
                self.assertIn("未修改授权", output)
                self.assertIsNone(self.row())

    def test_error_during_enrollment_rolls_back_all_changes(self):
        grant = self.pair(self.cli(*DAILY, "q"))
        before = self.row()
        with (
            patch.object(manage, "file_pair_code", side_effect=common.AgentNoteError("fail")),
            self.assertRaisesRegex(common.AgentNoteError, "fail"),
        ):
            self.cli(*FULL, "q")
        self.assertEqual(self.row(), before)
        self.assertEqual(manage.file_grant(grant["scope"], grant["peer"]), grant)
        self.revoke.assert_not_called()

    def reject_stale_plan(self, change):
        choices = iter((*FULL, "q"))
        self.fx.output.seek(0)
        self.fx.output.truncate()

        def change_on_confirm(prompt):
            answer = next(choices)
            if answer == "FILES":
                change()
            return answer

        with (
            patch("builtins.input", side_effect=change_on_confirm),
            self.assertRaises(common.AgentNoteError),
        ):
            manage.manage_permissions()
        self.assertFalse("anf_" in self.fx.output.getvalue())

    def test_directory_replaced_during_confirmation_cannot_be_silently_granted(self):
        def replace_directory():
            self.uploads.rename(self.fx.cwd / "old")
            self.uploads.mkdir(mode=0o700)

        self.reject_stale_plan(replace_directory)
        self.assertIsNone(self.row())

    def test_concurrent_revocation_cannot_be_overwritten_by_stale_draft(self):
        grant = self.pair(self.cli(*DAILY, "q"))

        def revoke():
            with common.mobile_db() as db:
                db.execute("DELETE FROM file_grants WHERE scope=?", (grant["scope"],))

        self.reject_stale_plan(revoke)
        self.assertEqual(self.row()["scope"], grant["scope"])
        self.assertIsNone(self.row()["desktop_steer_epoch"])
        self.assertIsNone(manage.file_grant(grant["scope"]))

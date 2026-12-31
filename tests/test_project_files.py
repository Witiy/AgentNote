"""Computer-side file grants, bounded readers and atomic publication under a private HOME."""

import base64
import io
import json
import os
import secrets
import sys
import tempfile
import time
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))
import agentnote_common as common
import manage as bridge

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
DENIED = common.AgentNoteError


def workbook(extra=None):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types><Override ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/></Types>',
        )
        z.writestr(
            "xl/workbook.xml",
            '<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="表一" r:id="s1"/><sheet name="B" r:id="s2"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<rels><r Id="s1" Type="r/worksheet" Target="worksheets/sheet1.xml"/><r Id="s2" Type="r/worksheet" Target="/xl/worksheets/sheet2.xml"/></rels>',
        )
        z.writestr("xl/sharedStrings.xml", "<sst><si><t>foo</t></si></sst>")
        z.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet><sheetData><row><c r="A1" t="s"><v>0</v></c><c r="C1"><f>2+3</f><v>1</v></c></row></sheetData></worksheet>',
        )
        z.writestr(
            "xl/worksheets/sheet2.xml",
            '<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>结果</t></is></c></row></sheetData></worksheet>',
        )
        if extra:
            z.writestr(*extra)
    return raw.getvalue()


class FileManagerTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / "codex"))
        )
        config = common.config_file()
        config.parent.mkdir(mode=0o700, parents=True)
        bridge.atomic(
            config,
            bridge.encode(
                dict(
                    url="https://example.org",
                    token="an_agent_" + secrets.token_urlsafe(32),
                    source="Demo",
                )
            ),
        )
        self.scope = uuid4().hex
        self.profile = common.profile_id(common.configuration())
        self.cwd = self.home / "科研项目"
        self.fig = self.cwd / "results" / "figures"
        self.fig.mkdir(parents=True)
        self.upload = self.cwd / "uploads"
        self.upload.mkdir()
        self.node = bridge.listener_node()
        with common.mobile_db(create=True) as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,0,0)",
                (self.scope, self.profile, str(self.cwd), "demo"),
            )
        self.grant = self.allow(["results/figures"], "uploads")

    def allow(self, roots, upload=""):
        cwd = str(self.cwd)
        bridge.file_validate_roots(cwd, roots, upload)
        with common.mobile_db() as db:
            db.execute("DELETE FROM file_grants")
            db.execute(
                "INSERT INTO file_grants VALUES(?,?,?,?,?)",
                (self.scope, secrets.token_hex(32), self.node, json.dumps(roots), upload),
            )
            bridge.file_pin_roots(db, self.scope, cwd, roots, upload)
        return bridge.file_grant(self.scope)

    def rpc(self, op, **args):
        return bridge.file_rpc(self.grant, dict(op=op, **args))

    def entry(self, path):
        return bridge.file_entry(self.grant, str(path.relative_to(self.cwd)))

    def ref(self, p):
        entry = self.entry(p)
        return dict(id=entry["id"], version=entry["version"])

    def upload_args(self, data=b"content", name="file.txt"):
        return dict(
            id=self.entry(self.upload)["id"],
            name=name,
            requestId=uuid4().hex,
            data=base64.b64encode(data).decode("ascii"),
        )

    def test_explicit_roots_and_opaque_handles(self):
        p = self.fig / "图 1.png"
        p.write_bytes(PNG)
        (self.cwd / "results" / "raw.csv").write_text("A,B")
        (self.cwd / "outside.txt").write_text("unshared")
        self.assertEqual({i["name"] for i in self.rpc("list")["items"]}, {"results", "uploads"})
        found = self.rpc("search", q=".PNG")["items"]
        self.assertEqual([x["name"] for x in found], ["图 1.png"])
        order = self.rpc("list", id=found[0]["parent"])
        self.assertEqual([r["name"] for r in order["parents"]], ["demo", "results"])
        self.assertEqual(order["items"], found)
        self.assertEqual([r["name"] for r in self.rpc("recent")["items"]], ["图 1.png"])
        self.assertEqual(self.rpc("recent", until=1)["items"], [])
        self.assertEqual(self.rpc("recent", since=int(time.time()) + 100)["items"], [])
        self.assertNotIn("raw.csv", str(self.rpc("search")))
        self.assertNotIn(str(self.cwd), str(order))
        self.assertNotIn("图", found[0]["id"])
        self.assertEqual(self.rpc("stat", id=found[0]["id"])["item"], found[0])
        self.assertEqual(
            bridge.file_check_reference(self.grant, **self.ref(p)), "results/figures/图 1.png"
        )
        for name in [
            "../unshared.txt",
            "outside.txt",
            "results/raw.csv",
            str(p),
            "%2e%2e/x",
            "results//figures",
            "results/figures/./图 1.png",
        ]:
            with self.subTest(name=name), self.assertRaises(DENIED):
                bridge.file_entry(self.grant, name)
        with self.assertRaises(DENIED):
            self.rpc("preview", id="results/figures/图 1.png")
        with self.assertRaises(DENIED):
            self.rpc("list", id="../secret")
        self.assertEqual(self.rpc("audit")["items"][0]["name"], "")

    def test_nested_and_untrusted_entries(self):
        outside = self.cwd / "outside.txt"
        outside.write_text("private data")
        (self.fig / "fake.txt").symlink_to(outside)
        (self.fig / "untrusted").symlink_to(self.cwd, target_is_directory=True)
        (self.fig / "linked.txt").hardlink_to(outside)
        os.mkfifo(self.fig / "pipe.txt")
        for name in (
            ".env",
            "token.txt",
            "credentials.json",
            "server.pem",
            "id_rsa",
            "secret-key.txt",
            "api_key.yaml",
            ".hidden.txt",
        ):
            (self.fig / name).write_text("private")
        nested = self.fig / "isolated"
        nested.mkdir()
        p = nested / "note.txt"
        p.write_text("private")
        ref = self.ref(p)
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,0,0)",
                (uuid4().hex, "other", str(nested), "other"),
            )
        self.assertEqual(self.rpc("search", id=self.entry(self.fig)["id"])["items"], [])
        with self.assertRaises(DENIED):
            self.rpc("stat", **ref)
        with self.assertRaises(DENIED):
            self.entry(p)
        with self.assertRaises(DENIED):
            self.allow(["results/figures/isolated"])
        for p in self.fig.iterdir():
            with self.subTest(p=p), self.assertRaises(DENIED):
                self.entry(p)

    def test_pin_and_version(self):
        p = self.fig / "x.txt"
        p.write_text("test")
        ref = self.ref(p)
        with self.assertRaises(DENIED):
            bridge.file_entry(self.grant, "results/figures/x.txt", as_of=1)
        q = self.fig / "new"
        q.write_text("diff")
        q.replace(p)
        for op in ["preview", "download", "stat"]:
            with self.assertRaises(DENIED):
                self.rpc(op, **ref)
        self.assertEqual(self.rpc("preview", **self.ref(p))["text"], "diff")
        self.fig.rename(self.fig.with_name("old"))
        self.fig.mkdir()
        p.write_text("altered")
        with self.assertRaises(DENIED):
            self.entry(p)
        with self.assertRaises(DENIED):
            self.rpc("stat", id=ref["id"])

    def test_grant_and_node_lifecycle(self):
        p = self.fig / "figure.png"
        p.write_bytes(PNG)
        ref = self.ref(p)
        old = self.grant
        with patch.object(bridge, "listener_node", return_value="different"):
            with self.assertRaises(DENIED):
                self.rpc("stat", **ref)
        with self.assertRaises(DENIED):
            bridge.file_rpc(dict(old, profile="unrelated"), dict(op="list"))
        self.grant = self.allow(["results/figures"])
        with self.assertRaises(DENIED):
            self.rpc("stat", **ref)
        with self.assertRaises(DENIED):
            bridge.file_rpc(old, dict(op="list"))
        with self.assertRaises(DENIED):
            self.rpc("upload", id="", name="a.txt", data="QQ==")
        with common.mobile_db() as db:
            db.execute("DELETE FROM file_grants")
            for table in ("file_roots", "file_audit", "file_writes", "file_handles"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        with self.assertRaises(DENIED):
            self.rpc("list")

    def test_directory_restrictions(self):
        (self.cwd / "link").symlink_to(self.fig)
        for folder in (
            ".",
            "link",
            "..",
            "/",
            "results/figures",
            "./results",
            "no-such-dir",
            ".ssh",
        ):
            with self.subTest(folder=folder), self.assertRaises(DENIED):
                bridge.file_validate_roots(str(self.cwd), ["results/figures"], folder)
        self.upload.chmod(0o777)
        with self.assertRaises(DENIED):
            self.allow(["results/figures"], "uploads")
        with self.assertRaises(DENIED):
            bridge.file_validate_roots(str(self.cwd), ["link"])

    def test_upload_commit_conflict_retry_cleanup(self):
        args = self.upload_args()
        result = self.rpc("upload", **args)["item"]
        p = self.upload / "file.txt"
        self.assertEqual(result, self.entry(p))
        self.assertEqual(p.read_bytes(), b"content")
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.rpc("upload", **args)["item"], result)
        with self.assertRaises(DENIED):
            self.rpc("upload", **dict(args, name="conflict.txt"))
        with self.assertRaisesRegex(DENIED, "同名"):
            self.rpc("upload", **self.upload_args(b"changed"))
        with patch.object(os, "fsync", side_effect=OSError("mock disk full")):
            with self.assertRaises(DENIED):
                self.rpc("upload", **self.upload_args(name="other.txt"))
        self.assertEqual([x.name for x in self.upload.iterdir()], ["file.txt"])
        self.assertEqual(p.read_bytes(), b"content")
        self.assertTrue(
            any(e["name"] == "file.txt" and e["ok"] for e in self.rpc("audit")["items"])
        )
        with common.mobile_db() as db:
            db.execute("UPDATE file_writes SET size=?", (64 * 1024 * 1024,))
        with self.assertRaisesRegex(DENIED, "限额"):
            self.rpc("upload", **self.upload_args(name="other.txt"))

    def test_concurrent_upload(self):
        def put(args):
            try:
                self.rpc("upload", **args)
                return True
            except DENIED:
                return False

        args = [self.upload_args(data=d) for d in (b"one", b"two")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(put, args)), [False, True])
        self.assertIn((self.upload / "file.txt").read_bytes(), (b"one", b"two"))
        self.assertEqual(len(list(self.upload.iterdir())), 1)

    def test_upload_types(self):
        for name in (
            "x.exe",
            "x.py",
            "x.py.txt",
            "../y.txt",
            "foo/bar.txt",
            "a.zip",
            "x.xlsm",
            "AGENTS.md",
            "x.png",
            "x.pdf",
            "x.xlsx",
            "key.pem",
            "client.json",
            ".hidden.csv",
        ):
            with self.subTest(name=name), self.assertRaises(DENIED):
                self.rpc("upload", **self.upload_args(name=name))
        for body in (b"#!/usr/bin/env sh", b"password=test", b"\x00\x01"):
            with self.assertRaises(DENIED):
                self.rpc("upload", **self.upload_args(body))
        with self.assertRaises(DENIED):
            self.rpc("upload", **dict(self.upload_args(), id=self.entry(self.fig)["id"]))
        self.assertEqual(list(self.upload.iterdir()), [])

    def test_image_and_pdf_bounds(self):
        p = self.fig / "p.png"
        p.write_bytes(PNG)
        self.assertEqual(base64.b64decode(self.rpc("preview", **self.ref(p))["data"]), PNG)
        image = self.rpc("thumb", **self.ref(p))
        self.assertLessEqual(len(base64.b64decode(image["data"])), 96 * 1024)
        self.assertIn(image["mime"], ("image/jpeg", "image/png"))
        p.write_bytes(PNG[:16] + b"\xff" * 8 + PNG[24:])
        with self.assertRaises(DENIED):
            self.rpc("download", **self.ref(p))
        p = self.fig / "r.pdf"
        p.write_bytes(b"%PDF-1.7\nreport\n%%EOF")
        self.assertEqual(self.rpc("preview", **self.ref(p))["mime"], "application/pdf")
        p.write_bytes(b"not a PDF")
        with self.assertRaises(DENIED):
            self.rpc("download", **self.ref(p))
        with p.open("wb") as stream:
            stream.truncate(bridge.MEDIA_BYTES + 1)
        self.assertFalse(self.entry(p)["download"])
        with self.assertRaises(DENIED):
            self.rpc("download", **self.ref(p))

    def test_live_log_follow_and_rotation(self):
        p = self.fig / "run.log"
        p.write_text("row\n" * 4000)
        item = self.ref(p)
        tail = self.rpc("preview", **item)
        self.assertEqual(tail["text"], "row\n" * 200)
        with p.open("a") as f:
            f.write("new\n")
        request = dict(id=item["id"], offset=tail["next"], cursor=tail["cursor"])
        self.assertEqual(self.rpc("preview", **request)["text"], "new\n")
        p.rename(p.with_suffix(".old"))
        p.write_text("other\n" * 4000)
        with self.assertRaises(DENIED):
            self.rpc("preview", **request)

    def test_tables_and_utf8(self):
        p = self.fig / "data.csv"
        p.write_text('\ufeffa,b\n"one\ntwo",3\n' + "a,1\n" * 150)
        ref = self.ref(p)
        page = self.rpc("preview", **ref)
        self.assertTrue(page["more"])
        self.assertEqual(page["rows"][:2], [["a", "b"], ["one\ntwo", "3"]])
        nxt = self.rpc("preview", offset=page["next"], **ref)
        self.assertFalse(nxt["more"])
        self.assertEqual(len(nxt["rows"]), 52)
        p = self.fig / "wide.tsv"
        p.write_text("\t".join(map(str, range(55))))
        self.assertEqual(self.rpc("preview", **self.ref(p), column=50)["rows"][0][0], "50")
        p = self.fig / "notes.md"
        p.write_text("世界" * 50000)
        first = self.rpc("preview", **self.ref(p))
        second = self.rpc("preview", **self.ref(p), offset=first["next"])
        self.assertEqual(first["text"] + second["text"], p.read_text())

    def test_xlsx(self):
        p = self.fig / "test.xlsx"
        p.write_bytes(workbook())
        sheet = self.rpc("preview", **self.ref(p))
        self.assertEqual(sheet["sheets"], ["表一", "B"])
        self.assertEqual(sheet["rows"], [["foo", "", "1"]])
        self.assertEqual(self.rpc("preview", sheet=1, **self.ref(p))["rows"], [["结果"]])
        for extra in [
            ("xl/vbaProject.bin", b"rejected"),
            ("xl/unsafe.xml", b"<!DOCTYPE foo>"),
            ("../test", b"x"),
        ]:
            p.write_bytes(workbook(extra))
            with self.assertRaises(DENIED):
                self.rpc("preview", **self.ref(p))

    def test_revoke_during_staging_blocks_publication(self):
        args = self.upload_args()

        def revoke(_):
            with common.mobile_db() as db:
                db.execute("DELETE FROM file_grants")

        with patch.object(os, "fsync", side_effect=revoke), self.assertRaises(DENIED):
            self.rpc("upload", **args)
        self.assertEqual(list(self.upload.iterdir()), [])

    def test_explicit_root_avoids_unapproved_mutable_siblings(self):
        self.grant = self.allow(["."])
        p = self.cwd / "item.txt"
        p.write_text("visible")
        self.assertEqual(self.rpc("preview", **self.ref(p))["text"], "visible")
        self.grant = self.allow(["results/figures"])
        with self.assertRaises(DENIED):
            self.entry(p)
        (self.cwd / "startup").mkdir()
        with self.assertRaises(DENIED):
            self.allow(["results/figures"], "startup")

    def test_peer_revocation_blocks_active_read(self):
        p = self.fig / "figure.png"
        p.write_bytes(PNG)
        peer = uuid4().hex
        with common.mobile_db() as db:
            db.execute(
                "INSERT INTO file_peers VALUES(?,?,?,?,?)",
                (peer, self.grant["epoch"], secrets.token_hex(32), "phone", int(time.time())),
            )
        self.grant = bridge.file_grant(self.scope, peer)
        ref = self.ref(p)
        content = bridge._file_content

        def revoke(*args):
            with common.mobile_db() as db:
                db.execute("DELETE FROM file_peers WHERE peer=?", (peer,))
            return content(*args)

        with patch.object(bridge, "_file_content", side_effect=revoke), self.assertRaises(DENIED):
            self.rpc("preview", **ref)
        self.assertIsNotNone(bridge.file_grant(self.scope))
        self.assertIsNone(bridge.file_grant(self.scope, peer))

    def test_large_upload_and_unavailable_component(self):
        p = self.upload / "size.txt"
        self.rpc("upload", **self.upload_args(b"x" * bridge.MEDIA_BYTES, p.name))
        self.assertEqual(p.stat().st_size, bridge.MEDIA_BYTES)
        with self.assertRaises(DENIED):
            self.rpc("upload", **self.upload_args(b"x" * (bridge.MEDIA_BYTES + 1), "big.txt"))
        self.assertFalse((self.upload / "big.txt").exists())
        with patch.dict(sys.modules, {"PIL": None}), self.assertRaisesRegex(DENIED, "Pillow"):
            self.rpc("upload", **self.upload_args(PNG, "missing.png"))
        self.assertFalse((self.upload / "missing.png").exists())

    def test_filtered_batch_provenance(self):
        p = self.fig / "x.txt"
        p.write_text("alpha")
        path = "results/figures/x.txt"
        m = bridge.file_entry_map(
            self.grant, [path, "../denied", "outside.txt"], as_of=time.time_ns()
        )
        self.assertEqual(list(m), [path])
        ref = m[path]
        old = bridge.file_reference_map(self.grant, [ref, {"id": "bad", "version": 1}])
        self.assertEqual(old, {ref["id"]: ref})
        p.write_text("beta")
        self.assertFalse(bridge.file_reference_map(self.grant, [ref]))
        self.assertFalse(bridge.file_entry_map(self.grant, [path], as_of=1))

    def test_search_filters_and_fallback(self):
        for i in range(55):
            (self.fig / f"A{i:03}.csv").write_text("A\n" + str(i))
        p = self.fig / "Bad.tsv"
        p.write_text('a\tb\n"broken')
        page = self.rpc("search", q="a0", kind="table")
        self.assertTrue(page["more"])
        self.assertEqual(len(page["items"]), 50)
        page2 = self.rpc("search", q="a0", kind="table", offset=50)
        self.assertFalse(page2["more"])
        self.assertEqual(page2["items"][0]["name"], "A050.csv")
        self.assertIn("仅显示文本", self.rpc("preview", **self.ref(p))["text"])

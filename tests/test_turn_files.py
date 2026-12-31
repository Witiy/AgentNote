"""Per-turn output evidence and path-only submission in a temporary HOME."""

import hashlib
import re
import unittest
from unittest.mock import patch
from uuid import uuid4

import test_media as media
import test_mobile_client as mobile

m, hook = mobile.manage, mobile.hook


def event(turn, *changes, status="completed"):
    return dict(
        turnId=turn,
        item=dict(
            type="fileChange",
            status=status,
            changes=[dict(path=path, kind=dict(type=kind)) for kind, path in changes],
        ),
    )


def fixture(case, text):
    # This is the real isolated Stop hook. The daemon response below is a fixture.
    case.trigger(last_assistant_message=text)
    with m.mobile_db() as db:
        record = db.execute(
            "SELECT * FROM file_turns WHERE confirmed=1 ORDER BY stamp DESC"
        ).fetchone()
        assert record is not None
        scope = db.execute("SELECT scope FROM projects").fetchone()[0]
    grant = m.file_grant(scope)
    writes = [
        event(case.turn, ("add", "results/pca.png"), ("update", "results/qc.tsv")),
        event(case.turn, ("add", "results/report.pdf")),
        event(case.turn, ("update", "results/pca.png")),
        event(case.next, ("add", "results/other.png")),
        event(case.turn, ("add", "results/bad.png"), status="failed"),
    ]
    original = m.LocalCodex.call

    def responses(self, method, **kw):
        if method == "thread/items/list":
            assert self.thread == case.thread and kw["turnId"] == case.turn
            return {"data": list(reversed(writes))}
        return original(self, method, **kw)

    with patch.object(m.LocalCodex, "call", responses):
        m.file_collect(grant, record)
    return grant, record["mid"]


def files(case):
    root = case.cwd / "results"
    root.mkdir()
    (case.cwd / "private.png").write_bytes(media.PNG)
    for f in ("other.png", "pca.png", "bad.png", "old.png"):
        (root / f).write_bytes(media.PNG)
    (root / "qc.tsv").write_text("ID\tcount\nA\t123\n")
    (root / "report.pdf").write_bytes(media.PDF)
    return root


class Recognition(unittest.TestCase):
    def test_explicit_and_ordinary_paths(self):
        answer = """图在 results/first.PNG。报告 [报告](<reports/a b.pdf>)。
![图](results/first.PNG) 与 reports/c%20d.pdf
`results/图 1.webp`、"/project/results/b.jpg"
示例
```bash
ls results/c.png
```
    unsafe.png
../other.png https://example.org/plot.png [外部](https://example.org/also.png)
~/x.png file:///data/aa.png sandbox:/project/a.png /outside/no.png
*.png %2e%2e/%2e/secret.png .ssh/a.png
python test.py x.png
"""
        self.assertEqual(
            hook.answer_paths(answer, "/project"),
            [
                "results/first.PNG",
                "reports/a b.pdf",
                "reports/c d.pdf",
                "results/图 1.webp",
                "results/b.jpg",
            ],
        )
        self.assertEqual(len(hook.answer_paths(" ".join(f"{i}.png" for i in range(1000)), "/")), 64)

    def test_exact_turn_only_and_no_command_inference(self):
        tid = str(uuid4())
        changes, complete = m.file_changes(
            [
                event(
                    tid,
                    ("add", "a.png"),
                    ("update", "b.tsv"),
                    ("add", "c.csv"),
                    ("delete", "c.csv"),
                ),
                event(tid, ("update", "a.png"), ("add", "/dir/ok.csv"), ("add", "/dir2/no.csv")),
                event(tid, ("add", "pending.txt"), status="inProgress"),
                dict(turnId=tid, item=dict(type="commandExecution", command="touch x.png")),
                event(str(uuid4()), ("add", "wrong.md")),
            ],
            tid,
            "/dir",
        )
        self.assertEqual(changes, {"a.png": "new", "b.tsv": "modified", "ok.csv": "new"})
        self.assertFalse(complete)


class TurnFiles(unittest.TestCase):
    def setUp(self):
        c = self.case = mobile.MobileTests("test_roundtrip")
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.phone = c.server()
        c.enable()
        self.root = files(c)
        c.mobile("media", "on", confirm="MEDIA")
        code = c.mobile("files", "readonly", "--allow", "results", confirm="FILES")
        self.peer = re.search("anf_([0-9a-f]{32})", code)[1]
        with m.mobile_db() as db:
            db.execute("UPDATE file_peers SET phone='paired' WHERE peer=?", (self.peer,))
            self.scope = db.execute("SELECT scope FROM projects").fetchone()[0]
        self.grant = m.file_grant(self.scope, self.peer)

    def test_turn_attribution_and_changed_files(self):
        c = self.case
        grant, mid = fixture(
            c, "输出如图 results/pca.png。参见 `results/old.png` 与 ![a](private.png)。"
        )
        rows = m.file_results(grant, [mid])["turns"][mid]
        self.assertEqual(
            {e["name"]: e["relation"] for e in rows["items"]},
            {"pca.png": "new", "report.pdf": "new", "qc.tsv": "modified", "old.png": "reference"},
        )
        self.assertEqual(len(rows["items"]), 4)
        self.assertFalse(rows["complete"])
        for e in rows["items"]:
            self.assertEqual(
                m.file_origin(grant, e)["mid"], None if e["name"] == "old.png" else mid
            )
        (self.root / "pca.png").write_bytes(media.PNG + b"different")
        new = m.file_results(grant, [mid])["turns"][mid]
        self.assertTrue(new["changed"])
        self.assertNotIn("pca.png", [e["name"] for e in new["items"]])
        self.assertFalse(hook.media_epoch(self.scope))
        with self.assertRaises(m.AgentNoteError):
            c.mobile("media", "on", confirm="MEDIA")
        c.mobile("files", "off")
        with m.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM file_turns").fetchone())

    def test_stale_stop_metadata_unknown_script_and_replaced_after_answer(self):
        c = self.case
        c.trigger(last_assistant_message="比较 results/old.png 和 results/pca.png。")
        with m.mobile_db() as db:
            record = db.execute("SELECT * FROM file_turns WHERE confirmed=1").fetchone()
        (self.root / "old.png").write_bytes(media.PNG + b"new")
        with patch.object(m, "read_file_changes", side_effect=m.AgentNoteError("offline")):
            m.file_collect(self.grant, record)
        data = m.file_results(self.grant, [record["mid"]])["turns"][record["mid"]]
        self.assertFalse(data["complete"])
        self.assertEqual(
            [(e["name"], e["relation"]) for e in data["items"]], [("pca.png", "reference")]
        )

    def test_binding_expiry_device_and_version_checked_before_submit(self):
        g = self.grant
        entry = m.file_entry(g, "results/qc.tsv")
        text = "请检查" + m.FILE_MARKER + "1 项]"

        def prepare(parent):
            return dict(
                id=str(uuid4()),
                parent=parent,
                body=hashlib.sha256(text.encode()).hexdigest(),
                refs=[dict(id=entry["id"], version=entry["version"])],
            )

        req = prepare(str(uuid4()))
        row = dict(scope=self.scope, mid=req["parent"])
        job = dict(id=req["id"], text=text)
        self.assertTrue(m.file_prepare(g, req)["ready"])
        self.assertIn("results/qc.tsv", m.file_prompt(row, job))
        self.assertNotIn(str(self.case.cwd), m.file_prompt(row, job))
        for bad in (dict(row, scope="foreign"), dict(row, mid="wrong")):
            with self.assertRaises(m.AgentNoteError):
                m.file_prompt(bad, job)
        with self.assertRaises(m.AgentNoteError):
            m.file_prompt(row, dict(job, text="side effect" + text))
        new = prepare("new")
        m.file_prepare(g, new)
        self.assertIn("qc.tsv", m.file_prompt(row, dict(job, id=new["id"]), creating=True))
        with m.mobile_db() as db:
            db.execute("UPDATE file_drafts SET stamp=0 WHERE id=?", (new["id"],))
        with self.assertRaises(m.AgentNoteError):
            m.file_prompt(row, dict(job, id=new["id"]), creating=True)
        (self.root / "qc.tsv").write_text("changed")
        self.assertEqual(m.file_prepare(g, req)["changed"], 0)
        with self.assertRaises(m.AgentNoteError):
            m.file_prompt(row, job)
        self.case.mobile("files", "revoke", "--peer", self.peer)
        self.assertIsNone(m.file_grant(self.scope, self.peer))
        with m.mobile_db() as db:
            self.assertFalse(db.execute("SELECT 1 FROM file_drafts").fetchone())

"""AgentNote v0.5. All inbox and conversation operations use authenticated account scope.

The existing HTTPS gateway accepts a narrow list of paths. Actions share those paths
and their original phone/agent role boundaries, including on migrated installations.
"""

import json
import os
from pathlib import Path

import database
import models as wire
import prefs
import push
from access import Access, account_action, account_info, device_enabled, guard, identity
from admin import digest, load
from database import connect, lifespan, now, verify_endpoint
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from models import Endpoint, Message, Reply, Sub
from pydantic import UUID4, ValidationError

os.umask(0o077)
config = load()
ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
VERSION = (ROOT / "VERSION").read_text(encoding="ascii").strip()
access = Access(config)
AGENT = access.require("agent")
PHONE = access.require("phone")
app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
app.middleware("http")(guard)


@app.exception_handler(RequestValidationError)
async def bad_data(request, exc):
    return JSONResponse({"detail": "格式有误，请检查字段类型、选项和长度。"}, status_code=422)


def parse(model, data):
    try:
        return model.model_validate(data)
    except ValidationError:
        raise HTTPException(422, "请核对操作、字段、长度及选项。") from None


def setup(db):
    # No changes to the v0.2/v0.3 tables. A rollback cannot make guest data visible.
    db.executescript("""
    CREATE TABLE IF NOT EXISTS an_mobile(uid TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS an_notes(
      seq INTEGER PRIMARY KEY AUTOINCREMENT, uid TEXT NOT NULL, mid TEXT NOT NULL,
      device TEXT NOT NULL, project TEXT, session TEXT, parent_id TEXT, full_text TEXT,
      truncated INTEGER DEFAULT 0, can_reply INTEGER DEFAULT 0, seen INTEGER DEFAULT 0,
      archived INTEGER DEFAULT 0, received_at INTEGER, UNIQUE(uid,mid));
    CREATE INDEX IF NOT EXISTS an_session ON an_notes(uid,device,session,seq);
    CREATE TABLE IF NOT EXISTS an_chunks(
      uid TEXT NOT NULL, device TEXT NOT NULL, mid TEXT NOT NULL,
      idx INTEGER NOT NULL, body TEXT NOT NULL, stamp INTEGER NOT NULL,
      PRIMARY KEY(uid,device,mid,idx));
    CREATE TABLE IF NOT EXISTS an_jobs(
      uid TEXT NOT NULL, id TEXT NOT NULL, device TEXT NOT NULL, mid TEXT NOT NULL,
      session TEXT NOT NULL, project TEXT NOT NULL, mode TEXT NOT NULL, running_id TEXT,
      text TEXT NOT NULL, created_at INTEGER NOT NULL, status TEXT NOT NULL,
      phone TEXT NOT NULL DEFAULT 'owner', updated INTEGER NOT NULL, steerable INTEGER DEFAULT 0, result_id TEXT, error TEXT,
      PRIMARY KEY(uid,id));
    CREATE UNIQUE INDEX IF NOT EXISTS an_reply ON an_jobs(uid,mid) WHERE mode='reply';
    CREATE INDEX IF NOT EXISTS an_queue ON an_jobs(uid,device,status,mode,created_at);
    CREATE INDEX IF NOT EXISTS an_replies ON an_jobs(uid,mid);
    """)
    # v0.4 inserts name their columns. This keeps both old rows and any rows written
    # during a rollback read-only. Jobs record what the phone actually confirmed.
    with db:
        db.execute("BEGIN IMMEDIATE")
        for table, field in (("an_notes", "key_id"), ("an_jobs", "proof")):
            columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if "permission_mode" not in columns:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN permission_mode TEXT NOT NULL "
                    "DEFAULT 'readonly' CHECK(permission_mode IN ('readonly','inherit'))"
                )
            if field not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {field} TEXT")


def mobile_settings(db, uid):
    row = db.execute("SELECT value FROM an_mobile WHERE uid=?", (uid,)).fetchone()
    return wire.Mobile.model_validate_json(row[0]) if row else wire.Mobile()


def expire(db, uid, t):
    # Never re-lease a claimed turn. A lost acknowledgement may mean it already ran.
    db.execute(
        """UPDATE an_jobs SET status='expired',steerable=0,
      error=CASE WHEN status='queued' THEN '设备未及时领取，消息已过期。'
        ELSE '回执超时，请在原会话核对，未自动重发。' END
      WHERE uid=? AND ((status='queued' AND created_at<=?) OR
        (status='received' AND updated<=?) OR (status='running' AND updated<=?))""",
        (uid, t - 900, t - 300, t - 86400),
    )


def cleanup(db, t, uid):
    life = mobile_settings(db, uid).retention * 86400
    db.execute("DELETE FROM messages WHERE created_at<=?", (t - life,))
    db.execute("DELETE FROM an_chunks WHERE uid=? AND stamp<=?", (uid, t - 600))
    for table in ("an_jobs", "an_notes"):
        db.execute(
            f"DELETE FROM {table} WHERE uid=? AND mid NOT IN (SELECT id FROM messages)", (uid,)
        )
    expire(db, uid, t)


database.EXTENSIONS.append(setup)
database.CLEANUPS.append(cleanup)


def send_push(row, kind, mid, ttl, preview=None):
    code = push.deliver(json.loads(row["payload"]), config["email"], kind, mid, ttl, preview)
    if code in (404, 410):
        with connect(True) as db:
            db.execute(
                "DELETE FROM subs WHERE endpoint=? AND payload=?", (row["endpoint"], row["payload"])
            )
    return code


def fanout(uid, kind, mid, ttl, project):
    # Recheck rules and the exact phone subscription after the commit.
    with connect(uid=uid) as db:
        cfg = mobile_settings(db, uid)
        if cfg.override(prefs.read(db), project).delivery(kind, now()) != "push":
            return
        msg = db.execute("SELECT title,body FROM messages WHERE id=?", (mid,)).fetchone()
        if not msg:
            return
        preview = None
        if cfg.preview != "generic" and kind != "permission":
            preview = msg["title"][:80]
            if cfg.preview == "summary" and cfg.allowed(project)["sync"]:
                preview += " · " + " ".join(msg["body"].split())[:120]
        rows = db.execute(
            """SELECT s.endpoint,s.payload,e.device FROM subs s
            JOIN an_endpoints e ON e.endpoint=s.endpoint AND e.uid=?""",
            (uid,),
        ).fetchall()
    for row in rows:
        if device_enabled(uid, row["device"]):
            code = send_push(row, kind, mid, ttl, preview)
            if code not in (200, 201, 202):
                print("Web Push failed, status:", code, flush=True)


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/api/version")
def version():
    return {"version": VERSION}


@app.get("/api/preferences", dependencies=PHONE)
def preferences(account: bool = False, mobile: bool = False):
    if account:
        return account_info()
    with connect() as db:
        if mobile:
            return mobile_settings(db, identity().uid).model_dump()
        return prefs.read(db).export(now())


def save_mobile(db, new, uid):
    current = mobile_settings(db, uid)
    if current.revision != new.revision:
        raise HTTPException(409, "会话设置已被更改，请刷新后重试。")
    cfg = wire.Mobile(**new.model_dump(exclude={"action", "revision"}), revision=new.revision + 1)
    db.execute("INSERT OR REPLACE INTO an_mobile VALUES(?,?)", (uid, cfg.model_dump_json()))
    for row in db.execute(
        "SELECT DISTINCT project FROM an_jobs WHERE uid=? AND status='queued'", (uid,)
    ).fetchall():
        if not cfg.allowed(row[0])["reply"]:
            db.execute(
                """UPDATE an_jobs SET status='failed',error='已关闭手机续聊'
               WHERE uid=? AND project=? AND status='queued'""",
                (uid, row[0]),
            )
    if cfg.retention < current.retention:
        cleanup(db, now(), uid)
    return cfg.model_dump()


def mark(db, data, uid):
    mid = str(data.id)
    if data.read is None and data.archived is None:
        raise HTTPException(422, "请指定操作。")
    if not db.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone():
        raise HTTPException(404, "消息已清理。")
    db.execute("INSERT OR IGNORE INTO an_notes(uid,mid,device) VALUES(?,?,'owner')", (uid, mid))
    db.execute(
        """UPDATE an_notes SET seen=coalesce(?,seen),archived=coalesce(?,archived)
        WHERE uid=? AND mid=?""",
        (data.read, data.archived, uid, mid),
    )
    return {"ok": True}


@app.post("/api/preferences", dependencies=PHONE)
def update_preferences(request: Request, data: dict):
    if hasattr(request.state, "exchange"):
        return request.state.exchange
    action = data.get("action")
    if action in ("invite", "pair", "user", "rename", "revoke"):
        return account_action(data)
    with connect(True) as db:
        uid = identity().uid
        if action == "mobile":
            return save_mobile(db, parse(wire.MobileUpdate, data), uid)
        if action == "mark":
            return mark(db, parse(wire.Mark, data), uid)
        t = now()
        settings = parse(prefs.Preferences, data)
        if settings.snooze_until > t + 2 * 86400:
            raise HTTPException(422, "临时暂停不能超过两天。")
        result = prefs.write(db, settings, t)
        if result is None:
            raise HTTPException(409, "设置已在其他设备上更新，请重新加载后再保存。")
        return result.export(t)


# Subscription requests, reply polling, list results and message receipts all use
# the same projection. Fetch long text separately to keep inbox refreshes bounded.
WITH_DELIVERY = """SELECT m.*,d.category,d.mode,d.times,n.device,n.session,n.project,
 n.parent_id,n.seen,n.archived,n.received_at,n.truncated,n.can_reply,
 n.full_text IS NOT NULL AS has_full,n.seq,n.key_id,
 coalesce(n.permission_mode,'readonly') AS permission_mode
 FROM messages m LEFT JOIN an_delivery d ON m.id=d.mid
 LEFT JOIN an_notes n ON n.uid=? AND n.mid=m.id """


def lookup(db, mid):
    return db.execute(WITH_DELIVERY + "WHERE m.id=?", (identity().uid, mid)).fetchone()


def view(row):
    if row["kind"] == "notify":
        status = "notice"
    elif row["answer"] is not None:
        status = "answered"
    else:
        status = "expired" if row["expires_at"] <= now() else "pending"
    return dict(
        id=row["id"],
        status=status,
        answer=row["answer"],
        expires_at=row["expires_at"],
        delivery=row["mode"] or "legacy",
    )


def latest(db, uid, row):
    return not db.execute(
        """SELECT 1 FROM an_notes WHERE uid=? AND device=? AND session=?
            AND seq>? AND EXISTS(SELECT 1 FROM an_delivery WHERE mid=an_notes.mid AND category='stop') LIMIT 1""",
        (uid, row["device"], row["session"], row["seq"]),
    ).fetchone()


def followup(db, uid, mid):
    jobs = db.execute(
        """SELECT id,mode,status,text,error,created_at,result_id,steerable FROM an_jobs
         WHERE uid=? AND mid=? ORDER BY rowid""",
        (uid, mid),
    ).fetchall()
    if not jobs:
        return None
    result = dict(jobs[0])
    result["steerable"] = bool(result["steerable"] and result["status"] == "running")
    result["steers"] = [dict(row) for row in jobs[1:]]
    return result


def card(db, row, cfg, uid, detail=False):
    data = view(row)
    mid = row["id"]
    data.update(
        {
            k: row[k]
            for k in ("kind", "source", "title", "body", "created_at", "parent_id", "received_at")
        }
    )
    job = followup(db, uid, mid) if row["session"] else None
    data.update(
        category=row["category"] or row["kind"],
        count=row["times"] or 1,
        options=json.loads(row["options"]),
        project=row["project"] or "",
        session=row["session"] or "",
        device=row["device"] or "owner",
        read=bool(row["seen"]),
        archived=bool(row["archived"]),
        truncated=bool(row["truncated"]),
        has_full=bool(row["has_full"]),
        permission_mode=row["permission_mode"],
        key_id=row["key_id"],
        followup=job,
        can_reply=bool(
            row["can_reply"]
            and not job
            and cfg.allowed(row["project"])["reply"]
            and latest(db, uid, row)
            and device_enabled(uid, row["device"], db)
        ),
    )
    if detail:
        item = db.execute(
            "SELECT full_text FROM an_notes WHERE uid=? AND mid=?", (uid, mid)
        ).fetchone()
        data["full_text"] = item[0] if item else None
    return data


@app.get("/api/inbox", dependencies=PHONE)
def inbox(
    id: UUID4 | None = None,
    session: wire.Session | None = None,
    device: str | None = None,
    archived: bool = False,
):
    uid = identity().uid
    t = now()
    with connect() as db:
        if db.execute(
            """SELECT 1 FROM an_jobs WHERE uid=? AND status IN ('queued','received','running')
                     AND updated<=? LIMIT 1""",
            (uid, t - 300),
        ).fetchone():
            expire(db, uid, t)
        cfg = mobile_settings(db, uid)
        cutoff = t - cfg.retention * 86400
        if id:
            row = lookup(db, str(id))
            if not row or row["created_at"] <= cutoff:
                raise HTTPException(404, "消息不存在或已清理。")
            return card(db, row, cfg, uid, True)
        if session:
            condition = "n.session=? AND n.device=?"
            args = (session, device)
        else:
            condition = "coalesce(n.archived,0)=?"
            args = (archived,)
        rows = db.execute(
            WITH_DELIVERY
            + "WHERE m.created_at>? AND "
            + condition
            + """ ORDER BY (answer IS NULL AND expires_at IS NOT NULL AND expires_at>?) DESC,
            m.created_at DESC,m.rowid DESC LIMIT 200""",
            (uid, cutoff, *args, t),
        ).fetchall()
        return {
            "items": [card(db, row, cfg, uid) for row in rows],
            "vapid_key": config["vapid_key"],
            "version": VERSION,
            "settings_revision": prefs.read(db).revision,
            "mobile": {"expanded": cfg.expanded, "reply": cfg.reply, "revision": cfg.revision},
        }


def finish(db, uid, job, status, error=None, result_id=None):
    db.execute(
        """UPDATE an_jobs SET status=?,updated=?,error=?,result_id=?,steerable=0
        WHERE uid=? AND id=?""",
        (status, now(), error, result_id, uid, job),
    )
    db.execute(
        """UPDATE an_jobs SET status='failed',error='本轮已结束，未确认追加。'
        WHERE uid=? AND running_id=? AND status IN ('received','queued')""",
        (uid, job),
    )


def job_for(db, actor, jid):
    row = db.execute(
        "SELECT * FROM an_jobs WHERE uid=? AND device=? AND id=?",
        (actor.uid, actor.device, str(jid)),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "未找到本机追问。")
    return row


def job_valid(db, actor, request, cfg):
    """Recheck a received inherited request after connecting to the local daemon."""
    t = now()
    expire(db, actor.uid, t)
    job = job_for(db, actor, request.job_id)
    if (
        job["status"] != "received"
        or job["permission_mode"] != "inherit"
        or not job["proof"]
        or job["project"] != request.project
        or not cfg.allowed(request.project)["reply"]
        or not device_enabled(actor.uid, job["phone"], db)
    ):
        return False
    if job["mode"] == "steer":
        parent = job_for(db, actor, job["running_id"])
        if (
            parent["status"] != "running"
            or not parent["steerable"]
            or parent["mid"] != job["mid"]
            or parent["permission_mode"] != "inherit"
            or not device_enabled(actor.uid, parent["phone"], db)
        ):
            return False
    note = lookup(db, job["mid"])
    return bool(
        note
        and note["can_reply"]
        and note["key_id"]
        and note["permission_mode"] == "inherit"
        and note["project"] == request.project
        and note["session"] == job["session"]
        and note["device"] == actor.device
        and note["created_at"] > t - cfg.retention * 86400
        and latest(db, actor.uid, note)
    )


def enqueue(db, row, data, actor, t):
    mid = row["id"]
    uid = actor.uid
    mode = "reply" if data.action == "continue" else "steer"
    jid = str(data.id)
    running = str(data.running_id) if data.running_id else None
    if (mode == "steer") != bool(running):
        raise HTTPException(422, "请核对要补充的轮次。")
    if row["permission_mode"] != data.permission_mode:
        raise HTTPException(409, "权限模式不匹配，请刷新收件箱并核对原消息。")
    existing = db.execute("SELECT * FROM an_jobs WHERE uid=? AND id=?", (uid, jid)).fetchone()
    if existing:
        if (
            existing["mid"] != mid
            or existing["text"] != data.text
            or existing["mode"] != mode
            or existing["running_id"] != running
            or existing["permission_mode"] != data.permission_mode
            or existing["proof"] != data.proof
        ):
            raise HTTPException(409, "该追问编号已用于其他内容。")
        return {"ok": True, "status": existing["status"]}
    cfg = mobile_settings(db, uid)
    if (
        not row["can_reply"]
        or not cfg.allowed(row["project"])["reply"]
        or not device_enabled(uid, row["device"], db)
        or not latest(db, uid, row)
        or row["created_at"] <= t - cfg.retention * 86400
    ):
        raise HTTPException(409, "原设备不可用、续聊已关闭或已有新回复，请刷新。")
    expire(db, uid, t)
    previous = db.execute(
        "SELECT * FROM an_jobs WHERE uid=? AND mid=? AND mode='reply'", (uid, mid)
    ).fetchone()
    if mode == "reply" and previous:
        raise HTTPException(409, "已经发出追问，请查看回复状态。")
    if mode == "steer":
        if not (
            previous
            and previous["id"] == running
            and previous["permission_mode"] == row["permission_mode"]
            and previous["status"] == "running"
            and previous["steerable"]
        ):
            raise HTTPException(409, "当前轮次无法接收补充。")
        if (
            db.execute(
                "SELECT count(*) FROM an_jobs WHERE uid=? AND running_id=?", (uid, running)
            ).fetchone()[0]
            >= 8
        ):
            raise HTTPException(429, "每轮最多补充八次。")
    db.execute(
        """INSERT INTO an_jobs(uid,id,device,mid,session,project,mode,running_id,text,
         created_at,status,updated,phone,permission_mode,proof)
         VALUES(?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)""",
        (
            uid,
            jid,
            row["device"],
            mid,
            row["session"],
            row["project"],
            mode,
            running,
            data.text,
            t,
            t,
            actor.device,
            row["permission_mode"],
            data.proof,
        ),
    )
    db.execute("UPDATE an_notes SET seen=1 WHERE uid=? AND mid=?", (uid, mid))
    return {"ok": True, "status": "queued"}


def claim(db, actor, data):
    # Transactions use BEGIN IMMEDIATE. One worker, one delivery even on simultaneous polls.
    t = now()
    uid = actor.uid
    expire(db, uid, t)
    running = str(data.running_id) if data.running_id else None
    if running:
        primary = job_for(db, actor, running)
        if primary["status"] != "running" or not primary["steerable"]:
            return {"job": None}
    cfg = mobile_settings(db, uid)
    marks = ",".join("?" for _ in data.sessions)
    rows = db.execute(
        f"""SELECT * FROM an_jobs WHERE uid=? AND device=? AND status='queued'
        AND running_id IS ? AND session IN ({marks}) ORDER BY rowid LIMIT 20""",
        (uid, actor.device, running, *data.sessions),
    ).fetchall()
    for row in rows:
        note = lookup(db, row["mid"])
        if (
            not note
            or row["permission_mode"] != note["permission_mode"]
            or (row["permission_mode"] == "inherit" and not (row["proof"] and note["key_id"]))
            or note["created_at"] <= t - cfg.retention * 86400
            or not latest(db, uid, note)
            or not cfg.allowed(row["project"])["reply"]
        ):
            finish(db, uid, row["id"], "failed", "原会话已更新或续聊已关闭。")
            continue
        db.execute(
            "UPDATE an_jobs SET status='received',updated=? WHERE uid=? AND id=?",
            (t, uid, row["id"]),
        )
        return {
            "job": {
                "id": row["id"],
                "mode": row["mode"],
                "session": row["session"],
                "parent_id": row["mid"],
                "text": row["text"],
                "project": row["project"],
                "permission_mode": row["permission_mode"],
                "proof": row["proof"],
                "running_id": row["running_id"],
            }
        }
    return {"job": None}


def receipt(db, actor, data):
    expire(db, actor.uid, now())
    row = job_for(db, actor, data.id)
    if row["status"] == data.status:
        return {"ok": True}
    if row["status"] not in ("received", "running"):
        raise HTTPException(409, "当前追问无法更新。")
    if data.status == "failed":
        finish(db, actor.uid, row["id"], "failed", data.error or "未得到答复，请查看原会话。")
    elif data.status == "running" and row["mode"] == "reply":
        db.execute(
            "UPDATE an_jobs SET status='running',updated=?,steerable=? WHERE uid=? AND id=?",
            (now(), data.steerable, actor.uid, row["id"]),
        )
    elif data.status == "completed" and row["mode"] == "steer":
        finish(db, actor.uid, row["id"], "completed")
    else:
        raise HTTPException(409, "请通过新回复完成这一轮。")
    return {"ok": True}


@app.post("/api/questions/{mid}/reply", dependencies=PHONE)
def reply(mid: UUID4, data: Reply | wire.Followup):
    with connect(True) as db:
        row = lookup(db, str(mid))
        if not row:
            raise HTTPException(404, "问题不存在。")
        if isinstance(data, wire.Followup):
            return enqueue(db, row, data, identity(), now())
        if row["kind"] != "ask":
            raise HTTPException(404, "问题不存在。")
        if row["answer"] is not None:
            raise HTTPException(409, "这条问题已被回复。")
        if row["expires_at"] <= now():
            raise HTTPException(410, "这条问题已过期。")
        db.execute("UPDATE messages SET answer=? WHERE id=?", (data.answer, str(mid)))
    return {"ok": True}


@app.get("/api/questions/{mid}", dependencies=AGENT)
def read_answer(mid: UUID4):
    actor = identity()
    with connect(True) as db:
        row = lookup(db, str(mid))
        if not row or row["kind"] != "ask" or (row["device"] or "owner") != actor.device:
            raise HTTPException(404, "问题不存在或已清理。")
        if row["answer"] is not None and row["received_at"] is None:
            db.execute(
                """INSERT INTO an_notes(uid,mid,device,received_at) VALUES(?,?,?,?)
                ON CONFLICT(uid,mid) DO UPDATE SET received_at=excluded.received_at""",
                (actor.uid, str(mid), actor.device, now()),
            )
        return view(row)


def chunk(db, actor, data):
    uid = actor.uid
    if not mobile_settings(db, uid).allowed(data.project)["sync"]:
        raise HTTPException(409, "已关闭全文同步。")
    key = (uid, actor.device, str(data.id))
    db.execute("DELETE FROM an_chunks WHERE uid=? AND stamp<=?", (uid, now() - 600))
    if lookup(db, key[2]):
        return {"ok": True}
    existing = db.execute(
        "SELECT body FROM an_chunks WHERE uid=? AND device=? AND mid=? AND idx=?",
        (*key, data.index),
    ).fetchone()
    if existing:
        if existing[0] != data.text:
            raise HTTPException(409, "分段内容冲突。")
        return {"ok": True}
    # Staging is deliberately bounded per account, not per request or user-controlled ID.
    if db.execute("SELECT count(*) FROM an_chunks WHERE uid=?", (uid,)).fetchone()[0] >= 256:
        raise HTTPException(429, "待组装的分段过多，请稍后重试。")
    db.execute("INSERT INTO an_chunks VALUES(?,?,?,?,?,?)", (*key, data.index, data.text, now()))
    return {"ok": True}


def whole(db, actor, msg):
    if not msg.chunks:
        return msg.full_text
    key = (actor.uid, actor.device, str(msg.id))
    parts = db.execute(
        """SELECT idx,body FROM an_chunks WHERE uid=? AND device=? AND mid=?
                    AND stamp>? ORDER BY idx""",
        (*key, now() - 600),
    ).fetchall()
    if [p[0] for p in parts] != list(range(msg.chunks)):
        raise HTTPException(409, "全文分段不完整。")
    text = "".join(p[1] for p in parts)
    if len(text) > wire.MAX_TEXT:
        raise HTTPException(413, "超过全文上限。")
    db.execute("DELETE FROM an_chunks WHERE uid=? AND device=? AND mid=?", key)
    return text


def publish(db, actor, msg, tasks):
    uid = actor.uid
    mid = str(msg.id)
    t = now()
    category = msg.category or msg.kind
    # Preserve v0.4 idempotency hashes for both implicit and explicit read-only.
    omit = {"permission_mode"} if msg.permission_mode == "readonly" else None
    fingerprint = digest(msg.model_dump_json(exclude_none=True, exclude=omit))
    previous = lookup(db, mid)
    if previous:
        if (previous["device"] or "owner") != actor.device or previous[
            "request_hash"
        ] != fingerprint:
            raise HTTPException(409, "编号已被使用。")
        return view(previous)
    retry = prefs.suppressed(mid, t)
    if retry:
        return retry
    parent = None
    if msg.job_id:
        job = job_for(db, actor, msg.job_id)
        if (
            job["status"] not in ("received", "running")
            or job["mode"] != "reply"
            or (job["session"], job["project"]) != (msg.session, msg.project)
        ):
            raise HTTPException(409, "会话或轮次不匹配。")
        parent = job["mid"]
        if msg.can_reply:
            original = lookup(db, parent)
            if (
                not original
                or msg.permission_mode != job["permission_mode"]
                or msg.permission_mode != original["permission_mode"]
                or msg.key_id != original["key_id"]
            ):
                raise HTTPException(409, "本轮项目授权已变化，请从电脑发起新一轮。")
    cfg = mobile_settings(db, uid)
    policy = cfg.override(prefs.read(db), msg.project)
    mode = policy.delivery(category, t)
    if mode == "off":
        if msg.job_id:
            finish(db, uid, str(msg.job_id), "completed", "本轮结果被通知设置过滤。")
        db.execute(
            "DELETE FROM an_chunks WHERE uid=? AND device=? AND mid=?", (uid, actor.device, mid)
        )
        return prefs.remember(mid, "off", t)
    sig = prefs.signature(msg, category, policy, mode)
    # A distinct final answer is never a duplicate. Scope other events to the
    # actual sending credential even if two devices share a display name.
    if msg.session and category == "stop":
        sig = None
    elif sig:
        sig = digest(json.dumps([actor.device, msg.project, msg.session, sig]))
    if prefs.combine(db, sig, t):
        return prefs.remember(mid, "duplicate", t)
    if (
        db.execute("SELECT COUNT(*) FROM messages WHERE created_at>?", (t - 60,)).fetchone()[0]
        >= 20
    ):
        raise HTTPException(429, "每分钟最多 20 条。")
    expires = t + msg.ttl_seconds if msg.kind == "ask" else None
    allowed = cfg.allowed(msg.project)
    text = whole(db, actor, msg)
    body = msg.body
    if not allowed["sync"] and category == "stop" and msg.session:
        text = None
        body = "本轮已结束，全文同步已关闭。"
    db.execute(
        """INSERT INTO messages(id,source,kind,title,body,options,created_at,
                expires_at,answer,request_hash) VALUES(?,?,?,?,?,?,?,?,NULL,?)""",
        (
            mid,
            actor.name or msg.source,
            msg.kind,
            msg.title,
            body,
            json.dumps(msg.options),
            t,
            expires,
            fingerprint,
        ),
    )
    db.execute(
        "INSERT INTO an_delivery(mid,category,mode,sig,first_at) VALUES(?,?,?,?,?)",
        (mid, category, mode, sig, t),
    )
    db.execute(
        """INSERT INTO an_notes(uid,mid,device,project,session,parent_id,full_text,
                truncated,can_reply,permission_mode,key_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            uid,
            mid,
            actor.device,
            msg.project,
            msg.session,
            parent,
            text,
            bool(msg.truncated),
            bool(msg.can_reply and allowed["reply"]),
            msg.permission_mode,
            msg.key_id,
        ),
    )
    if msg.job_id:
        finish(db, uid, str(msg.job_id), "completed", result_id=mid)
    if mode == "push" and config["vapid_key"]:
        tasks.add_task(fanout, uid, category, mid, min(300, msg.ttl_seconds), msg.project)
    return view(lookup(db, mid))


@app.post("/api/messages", dependencies=AGENT)
def dispatch(request: Request, data: dict, tasks: BackgroundTasks):
    if hasattr(request.state, "exchange"):
        return request.state.exchange
    actor = identity()
    action = data.get("action")
    if action == "policy":
        query = parse(wire.Policy, data)
        with connect(write=query.job_id is not None) as db:
            cfg = mobile_settings(db, actor.uid)
            result = {**cfg.allowed(query.project), "supports_inherit": True}
            if query.job_id is not None:
                result["job_valid"] = job_valid(db, actor, query, cfg)
            return result
    with connect(True) as db:
        if action == "chunk":
            return chunk(db, actor, parse(wire.Chunk, data))
        if action == "claim":
            return claim(db, actor, parse(wire.Claim, data))
        if action == "receipt":
            return receipt(db, actor, parse(wire.Receipt, data))
        return publish(db, actor, parse(Message, data), tasks)


@app.post("/api/subscribe", dependencies=PHONE)
def subscribe(data: Sub):
    sub = {"endpoint": data.endpoint, "keys": {k: data.keys.get(k, "") for k in ("auth", "p256dh")}}
    if not config["vapid_key"] or not push.valid(sub):
        raise HTTPException(422, "订阅无效或推送服务不在允许列表内。")
    with connect(True) as db:
        verify_endpoint(db, data.endpoint, True)
        other_devices = db.execute(
            "SELECT COUNT(*) FROM subs WHERE endpoint<>?", (data.endpoint,)
        ).fetchone()[0]
        if other_devices >= 5:
            raise HTTPException(409, "最多支持五个设备，请先取消旧订阅。")
        db.execute("INSERT OR REPLACE INTO subs VALUES(?,?)", (data.endpoint, json.dumps(sub)))
    return {"ok": True}


@app.post("/api/unsubscribe", dependencies=PHONE)
def unsubscribe(data: Endpoint):
    with connect(True) as db:
        verify_endpoint(db, data.endpoint)
        db.execute("DELETE FROM subs WHERE endpoint=?", (data.endpoint,))
    return {"ok": True}


@app.post("/api/test-push", dependencies=PHONE)
def test_push(data: Endpoint):
    with connect() as db:
        verify_endpoint(db, data.endpoint)
        row = db.execute(
            "SELECT endpoint,payload FROM subs WHERE endpoint=?", (data.endpoint,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "请先打开通知。")
    code = send_push(row, "test", "", 60)
    if code not in (200, 201, 202):
        raise HTTPException(502, f"推送服务未接收（{code}）。请检查网络、联系邮箱或重新订阅。")
    return {"ok": True}


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")

"""AgentNote v0.7. All inbox and conversation operations use authenticated account scope.

The existing HTTPS gateway accepts a narrow list of paths. Actions share those paths
and their original phone/agent role boundaries, including on migrated installations.
"""

import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import database
import models as wire
import prefs
import push
from access import (
    Access,
    account_action,
    account_info,
    device_enabled,
    enabled_devices,
    guard,
    identity,
)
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
HEARTBEAT_STALE = 180
RUN_IDLE_LIMIT = 86400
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
    CREATE TABLE IF NOT EXISTS an_topics(
      uid TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL, project TEXT NOT NULL,
      session TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', pinned INTEGER NOT NULL DEFAULT 0,
      prompt_allowed INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(uid,device,origin,project,session));
    CREATE TABLE IF NOT EXISTS an_prompt_pauses(
      uid TEXT NOT NULL, scope TEXT NOT NULL, PRIMARY KEY(uid,scope));
    CREATE TABLE IF NOT EXISTS an_activity(
      uid TEXT NOT NULL, device TEXT NOT NULL, origin TEXT NOT NULL, project TEXT NOT NULL,
      session TEXT NOT NULL, mid TEXT NOT NULL, state TEXT NOT NULL,
      started INTEGER NOT NULL, stamp INTEGER NOT NULL, after_seq INTEGER NOT NULL,
      PRIMARY KEY(uid,device,origin,project,session));
    """)
    db.executescript(database.HISTORY)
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
        columns = {r[1] for r in db.execute("PRAGMA table_info(an_notes)")}
        if "desktop_prompt" not in columns:
            db.execute("ALTER TABLE an_notes ADD COLUMN desktop_prompt TEXT")
        if "prompt_truncated" not in columns:
            db.execute("ALTER TABLE an_notes ADD COLUMN prompt_truncated INTEGER DEFAULT 0")
        # Bind transient text to the exact turn independently of the status.
        # A v0.6.0 binary can still write activity metadata after a rollback.
        columns = {r[1] for r in db.execute("PRAGMA table_info(an_activity)")}
        for field in ("input_mid TEXT", "desktop_prompt TEXT", "prompt_truncated INTEGER"):
            if field.split()[0] not in columns:
                db.execute(f"ALTER TABLE an_activity ADD COLUMN {field}")
        # v0.7.0 names its insert columns. Old and rolled-back requests never
        # opt in to discovery labels, and expire through the same cleanup path.
        for table, fields in (
            ("an_history_jobs", ("titles INTEGER NOT NULL DEFAULT 0", "recover_id TEXT")),
            ("an_history_entries", ("title TEXT", "preview TEXT")),
            ("an_history_turns", ("past_reply_id TEXT",)),
            # NULL means the original client supplied no reliable timing.
            ("an_jobs", ("started_at INTEGER", "last_heartbeat INTEGER", "approval_at INTEGER")),
            ("an_activity", ("last_heartbeat INTEGER", "approval_at INTEGER")),
            (
                "an_notes",
                ("started_at INTEGER", "last_heartbeat INTEGER", "duration_seconds INTEGER"),
            ),
        ):
            columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            for field in fields:
                if field.split()[0] not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {field}")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS an_history_phone_answer
                      ON an_history_turns(uid,past_reply_id) WHERE past_reply_id IS NOT NULL""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS an_unlink_past_reply
                      AFTER DELETE ON an_jobs WHEN OLD.mode='reply' BEGIN
                        UPDATE an_history_turns SET past_reply_id=NULL
                        WHERE uid=OLD.uid AND past_reply_id=OLD.id;
                      END""")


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
        (status='received' AND updated<=?) OR
        (status='running' AND coalesce(last_heartbeat,updated)<=?))""",
        (uid, t - 900, t - 300, t - RUN_IDLE_LIMIT),
    )


def cleanup(db, t, uid):
    prune_history(db, uid, t)
    life = mobile_settings(db, uid).retention * 86400
    db.execute("DELETE FROM messages WHERE created_at<=?", (t - life,))
    db.execute("DELETE FROM an_chunks WHERE uid=? AND stamp<=?", (uid, t - 600))
    for table in ("an_jobs", "an_notes"):
        db.execute(
            f"DELETE FROM {table} WHERE uid=? AND mid NOT IN (SELECT id FROM messages)", (uid,)
        )
    # A project-level pause is a privacy preference. Retain its opaque scope
    # even after the last message ages out, never the deleted content or title.
    purge_inputs(db, uid, t)
    for table in ("an_topics", "an_activity"):
        db.execute(
            f"""DELETE FROM {table} WHERE uid=? AND NOT EXISTS (
              SELECT 1 FROM an_notes n JOIN messages m ON m.id=n.mid
              WHERE n.uid={table}.uid AND n.device={table}.device AND n.session IS NOT NULL
                AND coalesce(n.project,'')={table}.project
                AND ({table}.session='' OR n.session={table}.session)
                AND ({table}.device!='owner' OR m.source={table}.origin))
              AND NOT EXISTS (
                SELECT 1 FROM an_activity a WHERE a.uid={table}.uid AND a.device={table}.device
                AND a.origin={table}.origin AND a.project={table}.project
                AND ({table}.session='' OR a.session={table}.session)
                AND ((a.after_seq<=0 AND a.stamp>?) OR
                     (a.stamp>? AND a.last_heartbeat>?)))
              AND NOT EXISTS (
                SELECT 1 FROM an_history_chats c WHERE c.uid={table}.uid AND c.device={table}.device
                AND c.origin={table}.origin AND c.project={table}.project
                AND ({table}.session='' OR c.session={table}.session)
                AND '{table}'='an_topics')""",
            (uid, t - 600, t - life, t - RUN_IDLE_LIMIT),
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
    revoke_blocked_inputs(db, uid, cfg)
    cancel_blocked_history(db, uid)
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
        if action == "organize":
            return organize(db, uid, parse(wire.Organize, data))
        if action == "history_request":
            return request_history(db, identity(), parse(wire.HistoryRequest, data))
        if action == "history_status":
            return history_status(db, uid, parse(wire.HistoryStatus, data))
        if action == "erase":
            return erase_chat(db, uid, parse(wire.Erase, data))
        if action == "storage":
            parse(wire.Storage, data)
            return storage(db, uid)
        if action == "mark":
            return mark(db, parse(wire.Mark, data), uid)
        t = now()
        settings = parse(prefs.Preferences, data)
        if settings.snooze_until > t + 2 * 86400:
            raise HTTPException(422, "临时暂停不能超过两天。")
        result = prefs.write(db, settings, t)
        if result is None:
            raise HTTPException(409, "设置已在其他设备上更新，请重新加载后再保存。")
        revoke_blocked_inputs(db, uid, mobile_settings(db, uid))
        cancel_blocked_history(db, uid)
        return result.export(t)


# Subscription requests, reply polling, list results and message receipts all use
# the same projection. Only detail and paginated chat requests include long text.
MESSAGE_FIELDS = """SELECT m.*,d.category,d.mode,d.times,n.device,n.session,n.project,
 n.parent_id,n.seen,n.archived,n.received_at,n.truncated,n.can_reply,
 n.started_at,n.last_heartbeat,n.duration_seconds,
 n.full_text IS NOT NULL AS has_full,n.seq,n.key_id,
 coalesce(n.permission_mode,'readonly') AS permission_mode"""
MESSAGE_TABLES = """
 FROM messages m LEFT JOIN an_delivery d ON m.id=d.mid
 LEFT JOIN an_notes n ON n.uid=? AND n.mid=m.id """
WITH_DELIVERY = MESSAGE_FIELDS + MESSAGE_TABLES
WITH_TEXT = MESSAGE_FIELDS + ", n.full_text" + MESSAGE_TABLES
# Start at the indexed conversation even when messages is a guest account view.
# A messages-first scan would sort the account's entire history for each page.
CHAT_MESSAGES = (
    MESSAGE_FIELDS
    + """, n.full_text,n.desktop_prompt,n.prompt_truncated
 FROM an_notes n CROSS JOIN messages m ON m.id=n.mid
 LEFT JOIN an_delivery d ON m.id=d.mid WHERE n.uid=? AND """
)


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


def latest_targets(db, uid, mids, *, idle=False):
    """Apply the same latest-turn rule to a single submission or an entire inbox page."""
    if not mids:
        return set()
    marks = ",".join("?" for _ in mids)
    cutoff = now() - 600
    # A phone may append to its own running job, but may not start a competing
    # turn when the desktop reported Activity or a pending permission decision.
    busy = ""
    if idle:
        busy = """AND NOT EXISTS (
          SELECT 1 FROM an_activity a
          WHERE a.uid=n.uid AND a.device=n.device AND a.origin=CASE WHEN n.device='owner' THEN m.source ELSE '' END
            AND a.project=n.project AND a.session=n.session AND a.state='running'
            AND a.after_seq>=0 AND (a.stamp>? OR a.last_heartbeat>?))
          AND NOT EXISTS (
          SELECT 1 FROM an_notes next JOIN an_delivery d ON next.mid=d.mid
          JOIN messages alert ON alert.id=next.mid
          WHERE next.uid=n.uid AND next.device=n.device AND next.session=n.session
            AND next.project=n.project AND (n.device!='owner' OR alert.source=m.source)
            AND next.seq>n.seq AND d.category='permission' AND d.first_at>?)"""
    return {
        row[0]
        for row in db.execute(
            f"""SELECT n.mid FROM an_notes n JOIN messages m ON m.id=n.mid WHERE n.uid=? AND n.mid IN ({marks})
            AND NOT EXISTS (
              SELECT 1 FROM an_notes newer JOIN an_delivery d ON d.mid=newer.mid
              WHERE newer.uid=n.uid AND newer.device=n.device AND newer.session=n.session
                AND newer.seq>n.seq AND d.category='stop') {busy}""",
            (uid, *mids, cutoff, now() - RUN_IDLE_LIMIT, cutoff) if idle else (uid, *mids),
        )
    }


def latest(db, uid, row, *, idle=False):
    return bool(latest_targets(db, uid, [row["id"]], idle=idle))


def run_status(t, stamp, heartbeat, approval):
    # Silence is not an execution error. Never convert a missed heartbeat
    # into a new claim or start another turn to find out what happened.
    latest = max(heartbeat or stamp, approval or 0)
    if latest <= t - RUN_IDLE_LIMIT:
        return "unknown"
    if heartbeat is not None and latest <= t - HEARTBEAT_STALE:
        return "disconnected"
    if latest <= t - 600:
        return "unknown"
    return "approval" if approval is not None else "running"


def elapsed(start, end):
    return max(0, end - start) if start is not None and end is not None else None


def can_steer(job, t):
    return bool(
        job["status"] == "running"
        and job["steerable"]
        and run_status(t, job["updated"], job["last_heartbeat"], job["approval_at"]) == "running"
    )


def recoverable(job):
    # The legacy 600s timeout had no started_at. A terminal receipt is
    # eligible for verification only, never a reason to replay its input.
    return (
        job["mode"] == "reply"
        and not job["result_id"]
        and (
            job["status"] == "failed"
            or (job["status"] == "expired" and job["started_at"] is not None)
        )
    )


def followups(db, uid, mids):
    if not mids:
        return {}
    marks = ",".join("?" for _ in mids)
    jobs = db.execute(
        f"""SELECT mid,id,mode,status,text,error,created_at,result_id,steerable,
             updated,started_at,last_heartbeat,approval_at,
             (SELECT h.mid FROM an_history_turns h WHERE h.uid=an_jobs.uid
              AND h.past_reply_id=an_jobs.id AND h.imported>?) AS history_result_id
         FROM an_jobs WHERE uid=? AND mid IN ({marks}) ORDER BY rowid""",
        (now() - HISTORY_TTL, uid, *mids),
    )
    result = {}
    t = now()
    for row in jobs:
        job = dict(row)
        mid = job.pop("mid")
        updated = job.pop("updated")
        if job["mode"] == "reply":
            job["task"] = job["status"]
            if job["status"] == "running":
                job["task"] = run_status(t, updated, job["last_heartbeat"], job["approval_at"])
            job["steerable"] = bool(job["steerable"] and job["task"] == "running")
            job["duration_seconds"] = (
                elapsed(job["started_at"], updated)
                if job["status"] in ("completed", "failed")
                else None
            )
            result[mid] = dict(job, steers=[], recoverable=recoverable(job))
        elif mid in result:
            result[mid]["steers"].append(job)
    return result


def card(row, job, can_reply, detail):
    data = view(row)
    data.update(
        {
            k: row[k]
            for k in ("kind", "source", "title", "body", "created_at", "parent_id", "received_at")
        }
    )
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
        started_at=row["started_at"],
        last_heartbeat=row["last_heartbeat"],
        duration_seconds=row["duration_seconds"],
        followup=job,
        can_reply=can_reply,
    )
    if detail:
        data["full_text"] = row["full_text"]
        if "desktop_prompt" in row.keys():
            data["desktop_prompt"] = row["desktop_prompt"]
            data["prompt_truncated"] = bool(row["prompt_truncated"])
    return data


def cards(db, rows, cfg, uid, detail=False):
    # Batch the page, including mobile prompts. Do not fetch long answers for the inbox.
    jobs = followups(db, uid, [r["id"] for r in rows if r["session"]])
    candidates = [
        r["id"]
        for r in rows
        if r["can_reply"] and r["id"] not in jobs and cfg.allowed(r["project"])["reply"]
    ]
    targets = latest_targets(db, uid, candidates, idle=True)
    failed = [mid for mid, job in jobs.items() if job["recoverable"]]
    active = enabled_devices(uid, db) if targets or failed else set()
    if failed:
        eligible = latest_targets(db, uid, failed, idle=True)
        for row in rows:
            mid = row["id"]
            if mid in jobs:
                jobs[mid]["recoverable"] = bool(
                    mid in eligible
                    and row["can_reply"]
                    and row["device"] in active
                    and cfg.allowed(row["project"])["reply"]
                )
    return [
        card(r, jobs.get(r["id"]), r["id"] in targets and r["device"] in active, detail)
        for r in rows
    ]


def project_scope(uid, device, source, project):
    # Independent device credentials survive a rename. The legacy owner token
    # may serve multiple machines, which can only be distinguished by source.
    return uid, device, source if device == "owner" else "", project or ""


def pause_key(scope):
    return digest(json.dumps(scope))


def paused(db, scope):
    return (
        db.execute(
            "SELECT 1 FROM an_prompt_pauses WHERE uid=? AND scope=?", (scope[0], pause_key(scope))
        ).fetchone()
        is not None
    )


def live_enabled(db, cfg, scope):
    project = scope[3]
    return (
        cfg.allowed(project)["sync"]
        and not paused(db, scope)
        and cfg.override(prefs.read(db), project).levels.stop != "off"
    )


def revoke_inputs(db, scope):
    # Keep the turn marker but erase the text. Resuming during this turn
    # must not restore it from the eventual, separately authorized Stop.
    db.execute(
        """UPDATE an_activity SET desktop_prompt=NULL,prompt_truncated=NULL
        WHERE uid=? AND device=? AND origin=? AND project=? AND desktop_prompt IS NOT NULL""",
        scope,
    )


def revoke_blocked_inputs(db, uid, cfg):
    for row in db.execute(
        """SELECT DISTINCT uid,device,origin,project FROM an_activity
        WHERE uid=? AND desktop_prompt IS NOT NULL""",
        (uid,),
    ).fetchall():
        if not live_enabled(db, cfg, tuple(row)):
            revoke_inputs(db, tuple(row))


def purge_inputs(db, uid, t):
    # A long-running turn can still submit its answer and the local client
    # checks consent again. Expiring a preview is distinct from revocation.
    db.execute(
        """UPDATE an_activity SET desktop_prompt=NULL,prompt_truncated=NULL,input_mid=NULL
        WHERE uid=? AND desktop_prompt IS NOT NULL AND stamp<=?""",
        (uid, t - 600),
    )


def set_topic(db, scope, session, *, title=None, pinned=None, prompt_allowed=None):
    if prompt_allowed is False:
        revoke_inputs(db, scope)
    # The empty session is reserved for project settings. Update one field
    # at a time so that different phones can rename and pin independently.
    db.execute(
        "INSERT OR IGNORE INTO an_topics(uid,device,origin,project,session) VALUES(?,?,?,?,?)",
        (*scope, session),
    )
    db.execute(
        """UPDATE an_topics SET title=coalesce(?,title), pinned=coalesce(?,pinned),
        prompt_allowed=coalesce(?,prompt_allowed)
        WHERE uid=? AND device=? AND origin=? AND project=? AND session=?""",
        (title, pinned, prompt_allowed, *scope, session),
    )


def organize(db, uid, data):
    row = lookup(db, str(data.id))
    cutoff = now() - mobile_settings(db, uid).retention * 86400
    if not row:
        # A first submission, or a turn whose previous notes aged out, may
        # have only an activity ID. It is never a mobile reply or inbox target.
        temporary = db.execute(
            """SELECT device,origin AS source,project,session,stamp AS created_at
            FROM an_activity WHERE uid=? AND mid=? AND after_seq>=0
               AND ((after_seq=0 AND stamp>?) OR last_heartbeat>?) LIMIT 2""",
            (uid, str(data.id), now() - 600, now() - RUN_IDLE_LIMIT),
        ).fetchall()
        if len(temporary) == 1:
            row = temporary[0]
    if not row:
        row = db.execute(
            """SELECT device,origin AS source,project,session,? AS created_at
            FROM an_history_chats WHERE uid=? AND id=?""",
            (now(), uid, str(data.id)),
        ).fetchone()
    if not row or not row["session"] or row["created_at"] <= cutoff:
        raise HTTPException(404, "未找到当前账户的对话。")
    scope = project_scope(uid, row["device"], row["source"], row["project"])
    if data.prompt_sync is not None:
        key = (uid, pause_key(scope))
        if data.prompt_sync:
            db.execute("DELETE FROM an_prompt_pauses WHERE uid=? AND scope=?", key)
        else:
            db.execute("INSERT OR IGNORE INTO an_prompt_pauses(uid,scope) VALUES(?,?)", key)
            revoke_inputs(db, scope)
            cancel_blocked_history(db, uid)
    elif data.project_pinned is not None:
        set_topic(db, scope, "", pinned=data.project_pinned)
    else:
        set_topic(db, scope, row["session"], title=data.title, pinned=data.pinned)
    return {"ok": True}


def activity(db, actor, data):
    t = now()
    uid = actor.uid
    cfg = mobile_settings(db, uid)
    mid = str(data.id)
    scope = project_scope(uid, actor.device, data.source, data.project)
    started = data.started_at if data.started_at is not None else t
    # The asynchronous submit hook can arrive after Stop or after a mobile
    # job was claimed. It must never create a message or a reply binding.
    if (
        not cfg.allowed(data.project)["sync"]
        or lookup(db, mid)
        or erased(db, uid, actor.device, mid)
        or prefs.suppressed(mid, t)
        or started > t + 60
    ):
        return {"ok": True}
    if started <= t - 600:
        # An interrupt may carry the original start of a long turn. Do not
        # let an old or unmatched event insert a fresh activity marker.
        if (
            data.state != "interrupted"
            or not db.execute(
                f"SELECT 1 FROM an_activity WHERE {CHAT_KEY} AND mid=? AND state='running'",
                (*scope, data.session, mid),
            ).fetchone()
        ):
            return {"ok": True}
    latest_row = db.execute(
        """SELECT n.seq,m.created_at FROM an_notes n JOIN messages m ON m.id=n.mid
           WHERE n.uid=? AND n.device=? AND (?='' OR m.source=?)
           AND n.project=? AND n.session=? AND m.created_at>?
           ORDER BY n.seq DESC LIMIT 1""",
        (
            uid,
            actor.device,
            scope[2],
            scope[2],
            data.project,
            data.session,
            t - cfg.retention * 86400,
        ),
    ).fetchone()
    preview = data.desktop_prompt if data.desktop_prompt and live_enabled(db, cfg, scope) else None
    if latest_row and latest_row["created_at"] > started and data.state == "running":
        return {"ok": True}
    if not latest_row and cfg.override(prefs.read(db), data.project).levels.stop == "off":
        return {"ok": True}
    # Keep timing even when the user has not shared their prompt. A first
    # turn without text stays hidden until a verified heartbeat arrives.
    # A negative marker also hides an interrupt received before submission.
    after_seq = latest_row["seq"] if latest_row else (0 if preview else -1)
    if db.execute(
        """SELECT 1 FROM an_jobs j JOIN messages original ON original.id=j.mid
        WHERE j.uid=? AND j.device=? AND j.project=? AND j.session=?
        AND (j.device!='owner' OR original.source=?) AND j.mode='reply'
        AND (j.status IN ('received','running')
          OR (j.status IN ('completed','failed','expired') AND j.updated>?))""",
        (uid, actor.device, data.project, data.session, data.source, started),
    ).fetchone():
        return {"ok": True}
    purge_inputs(db, uid, t)
    saved = db.execute(
        """INSERT INTO an_activity
        (uid,device,origin,project,session,mid,state,started,stamp,after_seq,
         input_mid,desktop_prompt,prompt_truncated)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(uid,device,origin,project,session) DO UPDATE SET
        mid=excluded.mid,state=excluded.state,
        started=CASE WHEN excluded.mid=mid THEN started ELSE excluded.started END,
        stamp=excluded.stamp,approval_at=NULL,
        last_heartbeat=CASE WHEN excluded.mid=mid THEN last_heartbeat END,
        after_seq=CASE WHEN excluded.mid=mid AND excluded.after_seq<0
                       THEN after_seq ELSE excluded.after_seq END,
        input_mid=CASE WHEN excluded.mid=mid THEN input_mid ELSE excluded.input_mid END,
        desktop_prompt=excluded.desktop_prompt,prompt_truncated=excluded.prompt_truncated
        WHERE (excluded.mid!=mid AND excluded.started>=started AND excluded.state='running')
           OR (excluded.mid=mid AND state='running' AND excluded.state='interrupted')""",
        (
            *scope,
            data.session,
            mid,
            data.state,
            min(t, started),
            t,
            after_seq,
            mid if data.desktop_prompt else None,
            preview,
            bool(data.prompt_truncated) if preview else None,
        ),
    )
    if saved.rowcount and after_seq >= 0:
        set_topic(db, scope, "", prompt_allowed=data.prompt_allowed)
    return {"ok": True}


def clear_activity(db, scope, session, mid, job_id):
    current = db.execute(
        """SELECT started,last_heartbeat,input_mid=mid AND desktop_prompt IS NULL AS revoked
        FROM an_activity WHERE uid=? AND device=? AND origin=?
        AND project=? AND session=? AND mid=?""",
        (*scope, session, mid),
    ).fetchone()
    db.execute(
        """DELETE FROM an_activity WHERE
        uid=? AND device=? AND origin=? AND project=? AND session=?
        AND (mid=? OR ? OR state='interrupted' OR after_seq<0
            OR (stamp<=? AND coalesce(last_heartbeat,0)<=?))""",
        (*scope, session, mid, bool(job_id), now() - 600, now() - RUN_IDLE_LIMIT),
    )
    return current


def pending_input(db, uid, cfg, entry, t):
    if not entry or not entry["prompt_allowed"] or not entry["prompt_sync"]:
        return None
    scope = project_scope(uid, entry["device"], entry["source"], entry["project"])
    if entry["device"] not in enabled_devices(uid, db) or not live_enabled(db, cfg, scope):
        return None
    row = db.execute(
        """SELECT mid,desktop_prompt,prompt_truncated,stamp FROM an_activity
        WHERE uid=? AND device=? AND origin=? AND project=? AND session=?
          AND input_mid=mid AND state='running' AND desktop_prompt IS NOT NULL AND stamp>?""",
        (*scope, entry["session"], t - 600),
    ).fetchone()
    if not row:
        return None
    return dict(
        id=row["mid"],
        text=row["desktop_prompt"],
        truncated=bool(row["prompt_truncated"]),
        created_at=row["stamp"],
    )


def task_status(row, t):
    """Select timing and state from the same turn, even if an older Stop is visible."""
    state = row["state"]
    category = row.pop("latest_category")
    stamp = row.pop("stamp")
    activity = row.pop("activity_state")
    seq = row.pop("last_seq")
    after_seq = row.pop("after_seq")
    last_message = row.pop("last_message")
    updated = row.pop("job_updated")
    job_start, job_beat, job_wait = (row.pop("job_" + k) for k in ("start", "beat", "wait"))
    start, beat, wait = (row.pop("act_" + k) for k in ("start", "beat", "wait"))
    row["approval_at"] = None
    # Preserve an outstanding permission event across upgrades and rollback.
    # Once a heartbeat has reported the actual phase it is authoritative.
    if category == "permission":
        if job_beat is None and updated is not None and last_message >= updated:
            job_wait = last_message
        if beat is None and activity and (after_seq < seq or stamp == last_message):
            wait = last_message
    if state and (not activity or updated > stamp or state in ("received", "running")):
        row.update(started_at=job_start, last_heartbeat=job_beat, duration_seconds=None)
        if state == "running":
            row["approval_at"] = job_wait
            return run_status(t, updated, job_beat, job_wait)
        if state in ("completed", "failed"):
            row["duration_seconds"] = elapsed(job_start, updated)
        if category != "permission" or updated >= last_message:
            return state
    elif activity:
        row.update(started_at=start, last_heartbeat=beat, duration_seconds=None)
        if activity == "interrupted":
            row["duration_seconds"] = elapsed(start, stamp)
            return "failed"
        row["approval_at"] = wait
        return run_status(t, stamp, beat, wait)
    elif category == "stop":
        return "completed"
    if category == "permission":
        row["approval_at"] = last_message
        return "approval" if last_message > t - 600 else "unknown"
    return "failed" if category == "error" else "unknown"


def conversation_catalog(db, uid, cutoff, selected=None, *, include_archived=False):
    # Group inside this account before the 200-message inbox window. A chat
    # request may also open an entirely archived conversation.
    t = now()
    params = dict(
        uid=uid,
        cutoff=cutoff,
        active=t - 600,
        tracked=t - RUN_IDLE_LIMIT,
        history_cutoff=t - HISTORY_TTL,
    )
    restrict = ""
    transient = ""
    visible = "" if include_archived else "HAVING min(n.archived)=0"
    if selected:
        device, project, session, source = selected
        params.update(device=device, project=project, session=session, source=source)
        restrict = """AND n.device=:device AND coalesce(n.project,'')=:project
            AND n.session=:session AND (:device!='owner' OR :source IS NULL OR m.source=:source)"""
        transient = """AND a.device=:device AND a.project=:project AND a.session=:session
           AND (:device!='owner' OR :source IS NULL OR a.origin=:source)"""
        visible = ""
    rows = db.execute(
        f"""WITH history AS (
          SELECT n.device,CASE WHEN n.device='owner' THEN m.source ELSE '' END AS origin,
            coalesce(n.project,'') AS project,n.session,min(n.seq) AS first_seq,max(n.seq) AS last_seq,
            min(CASE WHEN d.category='stop' THEN n.seq END) AS first_stop,
            max(CASE WHEN d.category='stop' THEN n.seq END) AS last_stop,
            count(CASE WHEN d.category='stop' THEN 1 END) AS turns,
            sum(n.archived=0 AND n.seen=0) AS unread
          FROM an_notes n JOIN messages m ON m.id=n.mid LEFT JOIN an_delivery d ON d.mid=m.id
          WHERE n.uid=:uid AND n.session IS NOT NULL AND m.created_at>:cutoff {restrict}
          GROUP BY n.device,origin,n.project,n.session {visible}
        ), anchors AS (
          SELECT a.*,count(h.mid) AS cached,count(h.prompt_stamp) AS cached_prompts,
                 sum(CASE WHEN m.id IS NULL AND h.full_text!='' THEN 1 ELSE 0 END) AS added,
                 max(h.created_at) AS latest_past
          FROM an_history_chats a LEFT JOIN an_history_turns h
             ON h.uid=a.uid AND h.chat=a.id AND h.imported>:history_cutoff
          LEFT JOIN messages m ON m.id=h.mid AND m.created_at>:cutoff
          WHERE a.uid=:uid {transient}
          GROUP BY a.id
        ), conversations AS (
          SELECT * FROM history
          UNION ALL
          SELECT a.device,a.origin,a.project,a.session,NULL,NULL,NULL,NULL,0,0
          FROM an_activity a
          WHERE a.uid=:uid AND a.after_seq>=0
            AND ((a.after_seq=0 AND a.stamp>:active)
                OR (a.stamp>:cutoff AND a.last_heartbeat>:tracked AND NOT EXISTS (
                    SELECT 1 FROM an_notes n JOIN messages m ON n.mid=m.id
                    WHERE n.uid=a.uid AND n.device=a.device AND n.session=a.session
                      AND n.project=a.project AND (a.device!='owner' OR m.source=a.origin)
                      AND m.created_at>:cutoff))) {transient}
          AND NOT EXISTS (
            SELECT 1 FROM history h WHERE h.device=a.device AND h.origin=a.origin
               AND h.project=a.project AND h.session=a.session)
        )
        , catalog AS (
          SELECT * FROM conversations
          UNION ALL
          SELECT a.device,a.origin,a.project,a.session,NULL,NULL,NULL,NULL,0,0
          FROM anchors a
          WHERE NOT EXISTS (
            SELECT 1 FROM conversations v WHERE v.device=a.device AND v.origin=a.origin
              AND v.project=a.project AND v.session=a.session)
          AND NOT EXISTS (
            SELECT 1 FROM an_notes n JOIN messages m ON m.id=n.mid WHERE n.uid=:uid
              AND n.device=a.device AND coalesce(n.project,'')=a.project AND n.session=a.session
              AND (a.device!='owner' OR a.origin=m.source) AND m.created_at>:cutoff)
        )
        SELECT coalesce(m.id,CASE WHEN act.stamp>:active OR act.last_heartbeat>:tracked THEN act.mid END,b.id) AS id,
          c.device,coalesce(dev.name,m.source,b.name,c.origin) AS device_name,
          coalesce(m.source,dev.name,b.name,c.origin) AS source,
          c.project,c.session,coalesce(opening.body,'新对话') AS title,
          b.id AS anchor,b.last_sync,b.revision,coalesce(b.cached,0) AS history_count,b.cached_prompts,
          substr(CASE WHEN a.created_at>=m.created_at THEN a.text ELSE coalesce(m.body,'') END,1,180) AS body,
          max(coalesce(m.created_at,0),coalesce(a.created_at,0),coalesce(act.stamp,0),
              coalesce(b.latest_past,CASE WHEN m.id IS NULL THEN b.stamp END,0)) AS created_at,
          c.unread,c.turns+coalesce(b.added,0) AS count,j.status AS state,coalesce(stop.permission_mode,'readonly') AS permission_mode,
          n.seq AS last_seq,d.category AS latest_category,m.created_at AS last_message,j.updated AS job_updated,
          saved.mid AS saved_reply,
          n.started_at,n.last_heartbeat,n.duration_seconds,
          j.started_at AS job_start,j.last_heartbeat AS job_beat,j.approval_at AS job_wait,
          act.started AS act_start,act.last_heartbeat AS act_beat,act.approval_at AS act_wait,
          act.stamp,act.after_seq,act.state AS activity_state,coalesce(label.title,'') AS custom_title,
          label.pinned,project.pinned AS project_pinned,project.prompt_allowed
        FROM catalog c
        LEFT JOIN anchors b ON b.device=c.device AND b.origin=c.origin AND b.project=c.project AND b.session=c.session
        LEFT JOIN an_notes n ON n.seq=c.last_seq AND n.uid=:uid
        LEFT JOIN messages m ON m.id=n.mid
        LEFT JOIN an_notes first ON first.seq=coalesce(c.first_stop,c.first_seq) AND first.uid=:uid
        LEFT JOIN messages opening ON opening.id=first.mid
        LEFT JOIN an_delivery d ON d.mid=m.id
        LEFT JOIN an_devices dev ON dev.uid=:uid AND dev.id=c.device
        LEFT JOIN an_notes stop ON stop.seq=c.last_stop AND stop.uid=:uid
        LEFT JOIN an_jobs j ON j.uid=:uid AND j.mid=stop.mid AND j.mode='reply'
        LEFT JOIN an_history_turns saved ON saved.uid=:uid AND saved.past_reply_id=j.id
          AND saved.chat=b.id AND saved.imported>:history_cutoff
        LEFT JOIN an_jobs a ON a.rowid=(
          SELECT max(rowid) FROM an_jobs WHERE uid=:uid AND mid=stop.mid)
        LEFT JOIN an_topics label ON label.uid=:uid AND label.device=c.device AND label.origin=c.origin
          AND label.project=c.project AND label.session=c.session
        LEFT JOIN an_topics project ON project.uid=:uid AND project.device=c.device AND project.origin=c.origin
          AND project.project=c.project AND project.session=''
        LEFT JOIN an_activity act ON act.uid=:uid AND act.device=c.device AND act.origin=c.origin
          AND act.project=c.project AND act.session=c.session AND act.after_seq>=0
        ORDER BY created_at DESC,c.last_seq DESC""",
        params,
    )
    pauses = {r[0] for r in db.execute("SELECT scope FROM an_prompt_pauses WHERE uid=?", (uid,))}
    result = []
    for row in rows:
        item = dict(row)
        anchor = item.pop("anchor")
        item["history_revision"] = (
            f"{anchor or ''}:{item.pop('revision') or 0}:{item['history_count']}:{item.pop('cached_prompts') or 0}"
        )
        if item["last_seq"] is None:
            if anchor and item["id"] == anchor:
                item["stub"] = True
                item["title"] = "对话 " + item["session"][-6:]
            else:
                item["temporary"] = True
        title = " ".join(item["title"].partition("\n")[0].split()).strip("#>* `")
        item["title"] = item["custom_title"] or title[:48] or "会话 " + item["session"][-6:]
        for field in ("pinned", "project_pinned", "prompt_allowed"):
            item[field] = bool(item[field])
        scope = project_scope(uid, item["device"], item["source"], item["project"])
        item["prompt_sync"] = pause_key(scope) not in pauses
        # A confirmation must not clear an answer received since the phone
        # measured this chat. Read receipts do not invalidate the selection.
        item["erase_revision"] = digest(
            json.dumps(
                [
                    scope,
                    item["session"],
                    item["id"],
                    item["count"],
                    item["last_seq"],
                    item["history_revision"],
                    item["state"],
                    item["job_updated"],
                    item["stamp"],
                    item["custom_title"],
                    item["pinned"],
                ]
            )
        )
        item["task"] = task_status(item, t)
        if (
            item.pop("saved_reply")
            and item["task"] in ("failed", "expired")
            and item["state"] == item["task"]
        ):
            item["task"] = "stored"
        result.append(item)
    return result


CHAT_PAGE = 20


def chat_page(db, uid, cutoff, device, project, session, before, source):
    # A cursor is an opaque message UUID scoped to exactly this conversation.
    where = "m.created_at>? AND n.device=? AND coalesce(n.project,'')=? AND n.session=?"
    args = (uid, cutoff, device, project, session)
    if device == "owner" and source is not None:
        where += " AND m.source=?"
        args += (source,)
    if before:
        cursor = db.execute(
            WITH_DELIVERY + "WHERE " + where + " AND n.mid=?", (*args, str(before))
        ).fetchone()
        if not cursor:
            raise HTTPException(404, "历史记录已变化，请重新打开对话。")
        where += " AND n.seq<?"
        args += (cursor["seq"],)
    # Stream from the session index and stop at either limit. Always include
    # at least one message even if it takes up the entire page budget.
    results = db.execute(
        CHAT_MESSAGES + where + " ORDER BY n.seq DESC LIMIT ?",
        (*args, CHAT_PAGE + 1),
    )
    rows = []
    remaining = wire.MAX_TEXT
    for row in results:
        remaining -= len(row["full_text"] or "")
        if rows and (len(rows) == CHAT_PAGE or remaining < 0):
            return rows, True
        rows.append(row)
    return rows, False


def mixed_page(db, uid, cfg, cutoff, entry, before, t):
    # Merge the two streams by their original timestamps. Normal message seq
    # and newest-first import position provide stable ties within a second.
    # Only fetch long text for the bounded set of visible IDs.
    scope = project_scope(uid, entry["device"], entry["source"], entry["project"])
    chat = db.execute(
        f"SELECT id FROM an_history_chats WHERE {CHAT_KEY}", (*scope, entry["session"])
    ).fetchone()[0]
    params = dict(
        uid=uid,
        chat=chat,
        device=entry["device"],
        origin=scope[2],
        project=scope[3],
        session=entry["session"],
        cutoff=cutoff,
        past=t - HISTORY_TTL,
        before=str(before),
    )
    cursor = ""
    if before:
        cursor = """WHERE (moment,native,ranking,serial)<=(
               SELECT moment,native,ranking,serial FROM timeline WHERE mid=:before)"""
    results = db.execute(
        f"""WITH timeline AS (
          SELECT n.mid,m.created_at AS moment,1 AS native,n.seq AS ranking,n.seq AS serial
          FROM an_notes n CROSS JOIN messages m ON m.id=n.mid WHERE n.uid=:uid
            AND n.device=:device AND n.project=:project AND n.session=:session
            AND (:origin='' OR m.source=:origin) AND m.created_at>:cutoff
          UNION ALL
          -- Pin a read-only phone answer immediately after the original question,
          -- even when the next desktop turn started in the same second.
          SELECT h.mid,coalesce(m.created_at,h.created_at),m.id IS NOT NULL,
                 CASE WHEN m.id IS NULL THEN -h.position ELSE p.seq+0.5 END,-h.seq
          FROM an_history_turns h
          LEFT JOIN an_jobs j ON j.uid=h.uid AND j.id=h.past_reply_id
          LEFT JOIN an_notes p ON p.uid=h.uid AND p.mid=j.mid
          LEFT JOIN messages m ON m.id=p.mid AND m.created_at>:cutoff
          WHERE h.uid=:uid AND h.chat=:chat AND h.imported>:past AND h.full_text!=''
           AND NOT EXISTS(SELECT 1 FROM messages m WHERE m.id=h.mid AND m.created_at>:cutoff))
        SELECT * FROM timeline {cursor}
        ORDER BY moment DESC,native DESC,ranking DESC,serial DESC LIMIT {CHAT_PAGE + 2}""",
        params,
    ).fetchall()
    if before and (not results or results.pop(0)["mid"] != str(before)):
        raise HTTPException(404, "历史记录已变化，请重新打开对话。")
    if not results:
        return [], False
    ids = [r["mid"] for r in results[:CHAT_PAGE]]
    marks = ",".join("?" for _ in ids)
    rows = db.execute(
        CHAT_MESSAGES + f"m.created_at>? AND n.mid IN ({marks})", (uid, cutoff, *ids)
    ).fetchall()
    native = {r["id"]: r for r in cards(db, rows, cfg, uid, detail=True)}
    cached = {
        r["mid"]: r
        for r in db.execute(
            f"SELECT * FROM an_history_turns WHERE uid=? AND chat=? AND imported>? AND mid IN ({marks})",
            (uid, chat, t - HISTORY_TTL, *ids),
        )
    }
    page = []
    remaining = wire.MAX_TEXT
    for mid in ids:
        old = cached.get(mid)
        item = native.get(mid)
        if item is None:
            item = dict(
                id=mid,
                kind="notify",
                status="notice",
                delivery="silent",
                source=entry["source"],
                project=entry["project"],
                session=entry["session"],
                device=entry["device"],
                title="历史回答",
                body="",
                category="stop",
                history=True,
                created_at=old["created_at"],
                read=True,
                archived=False,
                has_full=True,
                can_reply=False,
                full_text=old["full_text"],
                truncated=bool(old["truncated"]),
                permission_mode="readonly",
                followup=None,
                desktop_prompt=None if old["past_reply_id"] else old["desktop_prompt"],
                prompt_truncated=bool(old["prompt_truncated"] and not old["past_reply_id"]),
                options=[],
                count=1,
            )
        elif old:
            if not item["desktop_prompt"] and old["desktop_prompt"]:
                item.update(
                    desktop_prompt=old["desktop_prompt"],
                    prompt_truncated=bool(old["prompt_truncated"]),
                )
            if old["full_text"] and (not item["full_text"] or item["truncated"]):
                item.update(
                    full_text=old["full_text"], has_full=True, truncated=bool(old["truncated"])
                )
        remaining -= len(item["full_text"] or "")
        if page and remaining < 0:
            break
        page.append(item)
    return page, len(page) < len(results)


def erased_fingerprint(device, mid):
    # A delayed Stop retry may not undo an explicit erasure. Only a subsequent
    # user-requested history job can re-import that turn as a read-only copy.
    return digest(json.dumps([device, mid]))


def erased(db, uid, device, mid):
    return bool(
        db.execute(
            "SELECT 1 FROM an_history_erased WHERE uid=? AND fingerprint=?",
            (uid, erased_fingerprint(device, mid)),
        ).fetchone()
    )


def erase_chat(db, uid, data):
    t = now()
    scope = project_scope(uid, data.device, data.source, data.project)
    key = (*scope, data.session)
    prune_history(db, uid, t)
    expire(db, uid, t)
    conversations = conversation_catalog(
        db,
        uid,
        t - mobile_settings(db, uid).retention * 86400,
        (data.device, data.project, data.session, data.source),
    )
    if len(conversations) != 1:
        raise HTTPException(404, "此对话已清理。")
    row = conversations[0]
    if data.revision is not None and data.revision != row["erase_revision"]:
        raise HTTPException(409, "对话已更新，请刷新并重新确认。")
    # Delete in the same IMMEDIATE transaction as the scope and activity checks.
    # Do not interrupt a running task or re-enable the previous reply target.
    if (
        row["task"] in ("approval", "queued", "running", "received", "disconnected")
        or db.execute(
            f"SELECT 1 FROM an_history_jobs WHERE {CHAT_KEY} AND status IN ('queued','running')",
            key,
        ).fetchone()
        or db.execute(
            """SELECT 1 FROM an_jobs j JOIN messages m ON m.id=j.mid
            WHERE j.uid=? AND j.device=? AND (?='' OR m.source=?) AND j.project=? AND j.session=?
            AND j.status IN ('queued','running','received')""",
            (uid, data.device, scope[2], scope[2], data.project, data.session),
        ).fetchone()
    ):
        raise HTTPException(409, "此对话正在处理任务或同步，请结束后再清理。")
    chat = history_chat(db, key, row["device_name"], t)
    actual = db.execute(
        """SELECT n.mid,m.answer,m.expires_at,d.category,n.parent_id
        FROM an_notes n JOIN messages m ON m.id=n.mid LEFT JOIN an_delivery d ON d.mid=n.mid
        WHERE n.uid=? AND n.device=? AND (?='' OR m.source=?) AND n.project=? AND n.session=?
        ORDER BY n.seq DESC""",
        (uid, data.device, scope[2], scope[2], data.project, data.session),
    ).fetchall()
    native = {r["mid"] for r in actual}
    imported = {
        r["mid"]
        for r in db.execute(
            "SELECT mid FROM an_history_turns WHERE uid=? AND chat=?", (uid, chat["id"])
        )
    }
    if data.mode == "forget":
        if native or imported:
            raise HTTPException(409, "请先清空云端记录，再移除空对话入口。")
        if not row.get("stub"):
            raise HTTPException(409, "只能移除已清空的对话入口。")
        db.execute(f"DELETE FROM an_topics WHERE {CHAT_KEY}", key)
        db.execute(f"DELETE FROM an_activity WHERE {CHAT_KEY}", key)
        db.execute(f"DELETE FROM an_history_chats WHERE {CHAT_KEY}", key)
        return {"ok": True, "count": 0}
    if data.mode == "selected":
        chosen = {str(mid) for mid in data.ids}
        if not chosen.issubset(native | imported):
            raise HTTPException(404, "所选记录已变化，请刷新后重试。")
        native &= chosen
        imported &= chosen
    elif data.mode == "history":
        native.clear()
    if any(
        r["mid"] in native and r["answer"] is None and (r["expires_at"] or 0) > t for r in actual
    ):
        raise HTTPException(409, "本次选择中仍有待回复的问题，请完成后再清理。")
    if native:
        latest_id = next((r["mid"] for r in actual if r["category"] == "stop"), None)
        if latest_id in native:
            db.executemany(
                "UPDATE an_notes SET can_reply=0 WHERE uid=? AND mid=?",
                [(uid, r["mid"]) for r in actual if r["category"] == "stop"],
            )
        # Mobile follow-ups are stored on their parent's answer, while their
        # completed result is its own message. Remove the matching question
        # and steers when its result is selected, without deleting the parent.
        parents = {r["parent_id"] for r in actual if r["mid"] in native and r["parent_id"]}
        db.executemany(
            "DELETE FROM an_jobs WHERE uid=? AND mid=?", [(uid, mid) for mid in parents | native]
        )
        db.executemany("DELETE FROM an_notes WHERE uid=? AND mid=?", [(uid, mid) for mid in native])
        db.executemany("DELETE FROM messages WHERE id=?", [(mid,) for mid in native])
        db.executemany(
            "DELETE FROM an_chunks WHERE uid=? AND device=? AND mid=?",
            [(uid, data.device, mid) for mid in native],
        )
    if data.mode == "all" or (data.mode == "selected" and len(native) == len(actual)):
        db.execute(f"DELETE FROM an_activity WHERE {CHAT_KEY}", key)
    db.executemany(
        "DELETE FROM an_history_turns WHERE uid=? AND chat=? AND mid=?",
        [(uid, chat["id"], mid) for mid in imported],
    )
    db.executemany(
        "INSERT OR IGNORE INTO an_history_erased VALUES(?,?)",
        [(uid, erased_fingerprint(data.device, mid)) for mid in native | imported],
    )
    db.execute(
        "UPDATE an_history_chats SET revision=revision+1 WHERE uid=? AND id=?", (uid, chat["id"])
    )
    return {"ok": True, "count": len(native | imported)}


def storage(db, uid):
    t = now()
    cutoff = t - mobile_settings(db, uid).retention * 86400
    prune_history(db, uid, t)
    rows = conversation_catalog(db, uid, cutoff, include_archived=True)
    # Measure logical UTF-8 message data, not allocated SQLite file pages.
    usage = {}
    for r in db.execute(
        """SELECT n.device,CASE WHEN n.device='owner' THEN m.source ELSE '' END AS origin,
         coalesce(n.project,'') AS label,n.session,
         sum(length(CAST(m.title AS BLOB))+length(CAST(m.body AS BLOB))
             +length(CAST(coalesce(m.answer,'') AS BLOB))
             +length(CAST(coalesce(n.full_text,'') AS BLOB))
             +length(CAST(coalesce(n.desktop_prompt,'') AS BLOB))
             +coalesce((SELECT sum(length(CAST(j.text AS BLOB))) FROM an_jobs j
                        WHERE j.uid=n.uid AND j.mid=n.mid),0)) AS size
       FROM an_notes n JOIN messages m ON m.id=n.mid WHERE n.uid=? AND m.created_at>?
         AND n.session IS NOT NULL GROUP BY n.device,origin,label,n.session""",
        (uid, cutoff),
    ):
        usage[tuple(r)[:4]] = r["size"]
    cache = {}
    for r in db.execute(
        """SELECT c.device,c.origin,c.project,c.session,
            sum(length(CAST(h.full_text AS BLOB))+length(CAST(coalesce(h.desktop_prompt,'') AS BLOB))) AS size
            FROM an_history_chats c JOIN an_history_turns h ON h.chat=c.id AND h.uid=c.uid
            WHERE c.uid=? AND h.imported>? GROUP BY c.id""",
        (uid, t - HISTORY_TTL),
    ):
        cache[tuple(r)[:4]] = r["size"]
    for row in rows:
        key = (
            *project_scope(uid, row["device"], row["source"], row["project"])[1:],
            row["session"],
        )
        row["history_bytes"] = cache.get(key, 0)
        row["bytes"] = row["history_bytes"] + usage.get(key, 0)
        row.pop("body", None)
    return dict(
        rows=rows,
        bytes=sum(r["bytes"] for r in rows),
        history_bytes=sum(r["history_bytes"] for r in rows),
    )


@app.get("/api/inbox", dependencies=PHONE)
def inbox(
    id: UUID4 | None = None,
    session: wire.Session | None = None,
    device: str | None = None,
    archived: bool = False,
    source: wire.Source | None = None,
    catalog: bool = False,
    chat: bool = False,
    project: str | None = None,
    before: UUID4 | None = None,
):
    if chat and (id or catalog or not session or not device or project is None):
        raise HTTPException(422, "打开对话需指定设备、项目和会话。")
    if before and not chat:
        raise HTTPException(422, "仅聊天记录支持翻页。")
    uid = identity().uid
    t = now()
    with connect() as db:
        if db.execute(
            """SELECT 1 FROM an_jobs WHERE uid=? AND status IN ('queued','received','running')
                     AND coalesce(last_heartbeat,updated)<=? LIMIT 1""",
            (uid, t - 300),
        ).fetchone():
            expire(db, uid, t)
        if (chat or catalog) and db.execute(
            "SELECT 1 FROM an_activity WHERE uid=? AND desktop_prompt IS NOT NULL AND stamp<=? LIMIT 1",
            (uid, t - 600),
        ).fetchone():
            purge_inputs(db, uid, t)
        if (chat or catalog) and db.execute(
            """SELECT 1 FROM an_history_turns WHERE uid=? AND prompt_stamp<=? LIMIT 1""",
            (uid, t - HISTORY_TTL),
        ).fetchone():
            prune_history(db, uid, t)
        # Use one snapshot for the transient input and completed answers,
        # including when Stop arrives during a page refresh.
        if (chat or catalog) and not db.in_transaction:
            db.execute("BEGIN")
        cfg = mobile_settings(db, uid)
        cutoff = t - cfg.retention * 86400
        if id:
            row = db.execute(WITH_TEXT + "WHERE m.id=?", (uid, str(id))).fetchone()
            if not row or row["created_at"] <= cutoff:
                raise HTTPException(404, "消息不存在或已清理。")
            return {**cards(db, [row], cfg, uid, detail=True)[0], "server_now": t}
        extra = {}
        if chat:
            extra["cutoff"] = cutoff
            scopes = conversation_catalog(db, uid, cutoff, (device, project, session, source))
            if len(scopes) > 1:
                raise HTTPException(409, "请选择准确的发送来源。")
            extra["conversation"] = scopes[0] if scopes else None
            extra["history_revision"] = scopes[0]["history_revision"] if scopes else None
            if not before:
                extra["pending_input"] = pending_input(db, uid, cfg, extra["conversation"], t)
            if scopes and scopes[0]["history_count"]:
                rows, extra["has_more"] = mixed_page(db, uid, cfg, cutoff, scopes[0], before, t)
            else:
                page, extra["has_more"] = chat_page(
                    db, uid, cutoff, device, project, session, before, source
                )
                rows = cards(db, page, cfg, uid, detail=True)
        else:
            if catalog:
                extra["catalog"] = conversation_catalog(db, uid, cutoff)
                extra["history_projects"] = history_projects(db, uid, cfg)
                extra["history_titles"] = True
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
            "items": rows if chat else cards(db, rows, cfg, uid),
            **extra,
            "vapid_key": config["vapid_key"],
            "server_now": t,
            "version": VERSION,
            "settings_revision": prefs.read(db).revision,
            "mobile": {"expanded": cfg.expanded, "reply": cfg.reply, "revision": cfg.revision},
        }


def finish(db, uid, job, status, error=None, result_id=None, t=None):
    db.execute(
        """UPDATE an_jobs SET status=?,updated=?,error=?,result_id=?,steerable=0,approval_at=NULL
        WHERE uid=? AND id=?""",
        (status, t if t is not None else now(), error, result_id, uid, job),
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


def heartbeat(db, actor, data):
    """Observe a previously identified turn. Never claim work or supply a prompt."""
    t = now()
    uid = actor.uid
    cfg = mobile_settings(db, uid)
    policy = prefs.read(db)
    devices = enabled_devices(uid, db)
    active, received, results = [], [], {}
    if not data.probe:
        # The original submission stamp, never the heartbeat, controls preview expiry.
        purge_inputs(db, uid, t)
    for task in data.tasks:
        mid = str(task.id)
        scope = project_scope(uid, actor.device, data.source, task.project)
        allowed = cfg.allowed(task.project)
        if task.kind == "desktop":
            if not allowed["sync"] or cfg.override(policy, task.project).levels.stop == "off":
                continue
            key = (*scope, task.session, mid)
            row = db.execute(
                f"""SELECT approval_at FROM an_activity WHERE {CHAT_KEY} AND mid=?
                    AND state='running' AND coalesce(last_heartbeat,stamp)>? AND stamp>?""",
                (*key, t - RUN_IDLE_LIMIT, t - cfg.retention * 86400),
            ).fetchone()
            if not row:
                continue
        else:
            if not allowed["reply"]:
                continue
            key = (uid, actor.device, mid)
            row = db.execute(
                """SELECT j.status,j.updated,j.last_heartbeat,j.approval_at,j.phone,j.result_id,j.mid
                   FROM an_jobs j JOIN messages m ON m.id=j.mid
                   WHERE j.uid=? AND j.device=? AND j.id=? AND j.mode='reply'
                   AND j.project=? AND j.session=? AND (j.device!='owner' OR m.source=?)
                   AND m.created_at>?""",
                (*key, task.project, task.session, data.source, t - cfg.retention * 86400),
            ).fetchone()
            if not row or row["phone"] not in devices:
                continue
            if row["status"] == "completed" and data.probe and row["result_id"]:
                note = lookup(db, row["result_id"])
                if (
                    note
                    and note["can_reply"]
                    and note["parent_id"] == row["mid"]
                    and note["device"] == actor.device
                    and note["session"] == task.session
                    and note["project"] == task.project
                    and (actor.device != "owner" or note["source"] == data.source)
                    and latest(db, uid, note)
                ):
                    results[mid] = row["result_id"]
                continue
            if not latest_targets(db, uid, [row["mid"]]):
                continue
            if row["status"] == "received" and data.probe and row["updated"] > t - 300:
                received.append(mid)
                continue
            if (
                row["status"] != "running"
                or (row["last_heartbeat"] or row["updated"]) <= t - RUN_IDLE_LIMIT
            ):
                continue
        active.append(mid)
        if data.probe:
            continue
        approval = row["approval_at"]
        if task.state == "approval" and approval is None:
            approval = t
        elif task.state == "running":
            approval = None
        if task.kind == "desktop":
            db.execute(
                f"""UPDATE an_activity SET last_heartbeat=?,approval_at=?,after_seq=max(0,after_seq)
                    WHERE {CHAT_KEY} AND mid=?""",
                (t, approval, *key),
            )
        else:
            db.execute(
                """UPDATE an_jobs SET last_heartbeat=?,approval_at=?
                   WHERE uid=? AND device=? AND id=?""",
                (t, approval, *key),
            )
    if data.probe:
        return dict(active=active, received=received, result_ids=results)
    return dict(active=active)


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
            not can_steer(parent, t)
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
        and latest(db, actor.uid, note, idle=job["mode"] == "reply")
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
        or not latest(db, uid, row, idle=mode == "reply")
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
            and can_steer(previous, t)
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
        if not can_steer(primary, t) or not device_enabled(uid, primary["phone"], db):
            return {"job": None}
    cfg = mobile_settings(db, uid)
    marks = ",".join("?" for _ in data.sessions)
    rows = db.execute(
        f"""SELECT q.* FROM an_jobs q WHERE q.uid=? AND q.device=? AND q.status='queued'
        AND q.running_id IS ? AND q.session IN ({marks})
        AND (q.mode='steer' OR NOT EXISTS (
            SELECT 1 FROM an_jobs busy WHERE busy.uid=q.uid AND busy.device=q.device
            AND busy.session=q.session AND busy.status='running' AND busy.mode='reply'))
        ORDER BY q.rowid LIMIT 20""",
        (uid, actor.device, running, *data.sessions),
    ).fetchall()
    for row in rows:
        note = lookup(db, row["mid"])
        if (
            not note
            or row["permission_mode"] != note["permission_mode"]
            or (row["permission_mode"] == "inherit" and not (row["proof"] and note["key_id"]))
            or note["created_at"] <= t - cfg.retention * 86400
            or not latest(db, uid, note, idle=not running)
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
    t = now()
    expire(db, actor.uid, t)
    row = job_for(db, actor, data.id)
    if row["status"] == data.status:
        return {"ok": True}
    if row["status"] not in ("received", "running"):
        raise HTTPException(409, "当前追问无法更新。")
    if data.status == "failed":
        finish(db, actor.uid, row["id"], "failed", data.error or "未得到答复，请查看原会话。")
    elif data.status == "running" and row["mode"] == "reply":
        db.execute(
            "UPDATE an_jobs SET status='running',updated=?,started_at=?,steerable=? WHERE uid=? AND id=?",
            (t, t, data.steerable, actor.uid, row["id"]),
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
    if lookup(db, key[2]) or erased(db, *key):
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


# History requests travel on the same authenticated channels as notifications.
# Only phone-created jobs are claimable. Ordinary history imports are
# read-only. A separate recovery request requires an existing failed phone job.
HISTORY_WRITES = {
    "history_batch": wire.HistoryBatch,
    "history_part": wire.HistoryPart,
    "history_finish": wire.HistoryFinish,
}
HISTORY_TTL = 86400
PROJECT_TTL = 30 * 86400
CHAT_KEY = "uid=? AND device=? AND origin=? AND project=? AND session=?"
PROJECT_KEY = "uid=? AND device=? AND origin=? AND project=?"


def history_scope(row):
    return row["uid"], row["device"], row["origin"], row["project"]


def expire_history(db, uid, t):
    db.execute(
        """UPDATE an_history_jobs SET status='expired',error='请求超时，请确认电脑已联网并运行桥接。'
        WHERE uid=? AND ((status='queued' AND stamp<=?) OR (status='running' AND stamp<=?))""",
        (uid, t - 900, t - 300),
    )
    db.execute(
        """DELETE FROM an_history_parts WHERE uid=? AND job NOT IN
        (SELECT id FROM an_history_jobs WHERE uid=? AND status='running')""",
        (uid, uid),
    )


def prune_history(db, uid, t):
    expire_history(db, uid, t)
    db.execute("DELETE FROM an_history_projects WHERE uid=? AND stamp<=?", (uid, t - PROJECT_TTL))
    db.execute("DELETE FROM an_history_jobs WHERE uid=? AND stamp<=?", (uid, t - 3600))
    db.execute(
        """DELETE FROM an_history_entries WHERE uid=? AND job NOT IN
        (SELECT id FROM an_history_jobs WHERE uid=?)""",
        (uid, uid),
    )
    db.execute("DELETE FROM an_history_turns WHERE uid=? AND imported<=?", (uid, t - HISTORY_TTL))
    db.execute(
        """UPDATE an_history_turns SET desktop_prompt=NULL,prompt_truncated=0,prompt_stamp=NULL
       WHERE uid=? AND prompt_stamp<=?""",
        (uid, t - HISTORY_TTL),
    )


def history_grant(db, cfg, scope):
    uid, device, _, project = scope
    row = db.execute(
        f"SELECT * FROM an_history_projects WHERE {PROJECT_KEY} AND stamp>?",
        (*scope, now() - PROJECT_TTL),
    ).fetchone()
    if not row or not device_enabled(uid, device, db) or not cfg.allowed(project)["sync"]:
        return None
    if cfg.override(prefs.read(db), project).levels.stop == "off":
        return None
    return bool(row["prompts"] and not paused(db, scope))


def history_projects(db, uid, cfg):
    permitted = enabled_devices(uid, db)
    policy = prefs.read(db)
    pauses = {r[0] for r in db.execute("SELECT scope FROM an_prompt_pauses WHERE uid=?", (uid,))}
    return [
        dict(
            device=r["device"],
            source=r["name"] or r["origin"],
            device_name=r["name"] or r["origin"],
            project=r["project"],
            prompts=bool(r["prompts"] and pause_key(history_scope(r)) not in pauses),
            updated=r["stamp"],
        )
        for r in db.execute(
            """SELECT p.*,d.name FROM an_history_projects p
           LEFT JOIN an_devices d ON d.uid=p.uid AND d.id=p.device
           WHERE p.uid=? AND p.stamp>? ORDER BY p.stamp DESC,p.project""",
            (uid, now() - PROJECT_TTL),
        )
        if r["device"] in permitted
        and cfg.allowed(r["project"])["sync"]
        and cfg.override(policy, r["project"]).levels.stop != "off"
    ]


def cancel_blocked_history(db, uid):
    cfg = mobile_settings(db, uid)
    for job in db.execute(
        """SELECT * FROM an_history_jobs
             WHERE uid=? AND status IN ('queued','running')""",
        (uid,),
    ).fetchall():
        permission = history_grant(db, cfg, history_scope(job))
        if (
            permission is None
            or (job["prompts"] and not permission)
            or not device_enabled(uid, job["phone"], db)
        ):
            db.execute(
                """UPDATE an_history_jobs SET status='failed',error='授权已更改，请核对后重新同步。'
                WHERE uid=? AND id=?""",
                (uid, job["id"]),
            )
            db.execute("DELETE FROM an_history_parts WHERE uid=? AND job=?", (uid, job["id"]))


def recovery_target(db, scope, session, recover_id):
    """Recheck the same original phone request at enqueue, claim and commit."""
    uid, device, _, project = scope
    job = db.execute(
        """SELECT * FROM an_jobs WHERE uid=? AND device=? AND project=? AND session=? AND id=?""",
        (uid, device, project, session, str(recover_id)),
    ).fetchone()
    if not job or not recoverable(job):
        raise HTTPException(409, "这条追问当前无法找回，请刷新原对话。")
    parent = lookup(db, job["mid"])
    cfg = mobile_settings(db, uid)
    if (
        not parent
        or parent["category"] != "stop"
        or not parent["can_reply"]
        or parent["session"] != session
        or project_scope(uid, parent["device"], parent["source"], parent["project"]) != scope
        or parent["permission_mode"] != job["permission_mode"]
        or (job["permission_mode"] == "inherit" and not (parent["key_id"] and job["proof"]))
        or parent["created_at"] <= now() - cfg.retention * 86400
        or not cfg.allowed(project)["reply"]
        or not device_enabled(uid, job["phone"], db)
    ):
        raise HTTPException(409, "原记录已失效或续聊已关闭，请在原电脑核对。")
    if not latest(db, uid, parent, idle=True):
        raise HTTPException(409, "原对话有更新或仍在工作，请先核对电脑。旧回答可用同步历史查看。")
    return parent


def request_history(db, actor, data):
    uid = actor.uid
    t = now()
    expire_history(db, uid, t)
    scope = project_scope(uid, data.device, data.source, data.project)
    cfg = mobile_settings(db, uid)
    permission = history_grant(db, cfg, scope)
    if permission is None:
        raise HTTPException(
            409, "请确认该项目已授权历史读取、开启全文和回合结束通知，并启动电脑端桥接。"
        )
    if data.prompts and data.kind == "discover" and (not permission or not data.titles):
        raise HTTPException(409, "此项目当前不能预览输入，请仅查找标题。")
    if data.prompts and not permission:
        raise HTTPException(409, "此项目当前不能同步输入，可仅同步回答。")
    if data.kind == "recover":
        recovery_target(db, scope, data.session, data.recover_id)
    if data.kind == "sync":
        known = conversation_catalog(
            db,
            uid,
            t - cfg.retention * 86400,
            (data.device, data.project, data.session, data.source),
        )
        if (
            not known
            and not db.execute(
                f"""SELECT 1 FROM an_history_jobs j WHERE {PROJECT_KEY}
                AND j.kind='discover' AND j.status='completed' AND j.stamp>?
                AND EXISTS(SELECT 1 FROM an_history_entries e WHERE e.uid=j.uid
                     AND e.job=j.id AND e.session=?)""",
                (*scope, t - 3600, data.session),
            ).fetchone()
        ):
            raise HTTPException(404, "未找到对话，请先在此项目查找电脑端对话。")
    if db.execute(
        f"""SELECT 1 FROM an_history_jobs WHERE {PROJECT_KEY}
                  AND session IS ? AND status IN ('queued','running')""",
        (*scope, data.session),
    ).fetchone():
        raise HTTPException(409, "已有相同范围的历史请求，请稍候。")
    if (
        db.execute(
            """SELECT count(*) FROM an_history_jobs WHERE uid=?
          AND status IN ('queued','running')""",
            (uid,),
        ).fetchone()[0]
        >= 30
    ):
        raise HTTPException(429, "历史请求过多，请等待电脑处理。")
    jid = str(uuid4())
    db.execute(
        """INSERT INTO an_history_jobs(uid,id,device,origin,project,session,phone,
           kind,n,from_ts,to_ts,prompts,titles,status,stamp,recover_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?)""",
        (
            uid,
            jid,
            *scope[1:],
            data.session,
            actor.device,
            data.kind,
            data.limit,
            data.from_ts,
            data.to_ts,
            data.prompts,
            data.titles,
            t,
            str(data.recover_id) if data.recover_id else None,
        ),
    )
    return {"id": jid, "status": "queued"}


# Do not store or forward arbitrary client text, paths, account details or RPC errors.
HISTORY_FAILURES = {
    "no_binding": "原会话的续聊绑定已变化，请在电脑确认。可用同步历史查看只读回答。",
    "not_ready": "原回合仍在运行或等待审批。请等电脑完成后再找回，勿重复发送。",
    "not_completed": "电脑上的原回合已中断或失败，没有已完成的回答可找回。",
    "no_answer": "没有可同步的最终回答，请在原电脑核对。",
    "newer_turn": "原会话已进入下一轮。请同步历史查看旧回答，从最新一轮继续。",
    "no_run": "电脑上没有对应的提交记录。请确认是原设备、原账户和原会话。",
    "mismatch": "无法确认回答属于这条追问。请核对电脑原会话，未重新发送。",
    "daemon": "Bridge 无法连接本机 Codex。请在运行 Codex 的同一节点检查 bridge --check。",
    "list": "Codex 未能列出项目对话。请核对电脑上的 Codex 版本和登录账户。",
    "not_found": "当前项目下找不到原对话。请重新查找，按更新时间选择对话。",
    "changed": "原对话的标识或目录已变化。请重新查找当前项目中的对话。",
    "read": "Codex 无法打开这条对话。请在原电脑确认记录仍可读取。",
    "turns": "读取对话内容时中断。请在电脑上核对原会话，并重试最近 10 轮。",
    "oversize": "Codex 返回的单页数据超过 32 MiB，可能包含大图。本次读取已停止。",
    "policy": "Bridge 未能获取云端同步设置。请检查电脑到服务器的连接。",
    "access": "同步授权已变化。请核对电脑端 mobile list 和手机项目中的同步开关。",
    "upload": "云端未确认收到历史记录。请刷新对话后再试，已导入的记录会保留。",
}


def history_status(db, uid, data):
    t = now()
    expire_history(db, uid, t)
    job = db.execute(
        """SELECT * FROM an_history_jobs
                 WHERE uid=? AND id=? AND stamp>?""",
        (uid, str(data.id), t - 3600),
    ).fetchone()
    if not job:
        raise HTTPException(404, "请求已过期，请重新查找。")
    result = {k: job[k] for k in ("id", "kind", "status", "count", "error")}
    if job["kind"] == "recover" and job["status"] == "completed":
        row = db.execute(
            "SELECT result_id FROM an_jobs WHERE uid=? AND id=? AND status='completed'",
            (uid, job["recover_id"]),
        ).fetchone()
        result["recovered_id"] = row[0] if row else None
    if job["kind"] == "sync" and job["error"] in (
        HISTORY_FAILURES["not_found"],
        HISTORY_FAILURES["changed"],
    ):
        result["reselect"] = True
    if job["kind"] == "discover" and job["status"] == "completed":
        preview = (
            job["titles"]
            and job["prompts"]
            and history_grant(db, mobile_settings(db, uid), history_scope(job))
        )
        result["entries"] = []
        for row in db.execute(
            """SELECT id,session,updated,title,preview FROM an_history_entries
            WHERE uid=? AND job=? ORDER BY updated DESC,rowid""",
            (uid, str(data.id)),
        ):
            item = {k: row[k] for k in ("id", "session", "updated")}
            item["title"] = (job["titles"] and row["title"]) or "对话 " + row["session"][-6:]
            if preview and not row["title"] and row["preview"]:
                item["preview"] = row["preview"]
            result["entries"].append(item)
    return result


def past_replies(db, scope, session):
    # Only opaque IDs of previously failed phone turns on this same sender.
    uid, device, origin, project = scope
    rows = db.execute(
        """SELECT j.* FROM an_jobs j JOIN messages m ON m.id=j.mid
           WHERE j.uid=? AND j.device=? AND j.project=? AND j.session=? AND j.mode='reply'
             AND j.status IN ('failed','expired') AND (?='' OR m.source=?)
             AND m.created_at>? ORDER BY j.rowid DESC LIMIT 100""",
        (
            uid,
            device,
            project,
            session,
            origin,
            origin,
            now() - mobile_settings(db, uid).retention * 86400,
        ),
    )
    return [r["id"] for r in rows if recoverable(r)]


def claim_history(db, actor, data):
    uid = actor.uid
    t = now()
    source = project_scope(uid, actor.device, data.source, None)[:3]
    # A claim is a complete snapshot. Empty grants only retract advertisements;
    # there is no implicit request to enumerate local sessions on startup.
    # A permission rotated between polls cannot implicitly approve work
    # queued for the previous grant, even when the project label is unchanged.
    previous = {
        p["project"]: p["generation"]
        for p in db.execute(
            "SELECT project,generation FROM an_history_projects WHERE uid=? AND device=? AND origin=?",
            source,
        )
    }
    for p in data.projects:
        if p.project in previous and previous[p.project] != p.generation:
            db.execute(
                f"""UPDATE an_history_jobs SET status='failed',error='本机授权已变化，请重新请求。'
                       WHERE {PROJECT_KEY} AND status IN ('queued','running')""",
                (*source, p.project),
            )
    db.execute("DELETE FROM an_history_projects WHERE uid=? AND device=? AND origin=?", source)
    db.executemany(
        "INSERT INTO an_history_projects VALUES(?,?,?,?,?,?,?)",
        [(*source, p.project, p.prompts, t, p.generation) for p in data.projects],
    )
    expire_history(db, uid, t)
    cancel_blocked_history(db, uid)
    row = db.execute(
        """SELECT id,kind,project,session,n AS 'limit',from_ts,to_ts,prompts,titles,recover_id
               FROM an_history_jobs WHERE uid=? AND device=? AND origin=? AND status='queued'
               ORDER BY rowid LIMIT 1""",
        source,
    ).fetchone()
    if not row:
        return {"job": None}
    db.execute(
        """UPDATE an_history_jobs SET status='running',stamp=?
                 WHERE uid=? AND id=?""",
        (t, uid, row["id"]),
    )
    payload = {k: v for k, v in dict(row).items() if v is not None}
    payload["prompts"] = bool(row["prompts"])
    if row["kind"] == "sync":
        failed = past_replies(db, (*source, row["project"]), row["session"])
        if failed:
            payload["past_replies"] = failed
    if row["kind"] == "recover":
        try:
            parent = recovery_target(
                db, (*source, row["project"]), row["session"], row["recover_id"]
            )
        except HTTPException as exc:
            db.execute(
                "UPDATE an_history_jobs SET status='failed',error=? WHERE uid=? AND id=?",
                (exc.detail, uid, row["id"]),
            )
            return {"job": None}
        payload.pop("limit")
        payload.update(
            recover_parent=parent["id"],
            permission_mode=parent["permission_mode"],
            key_id=parent["key_id"],
        )
    if payload.pop("titles"):
        payload["titles"] = True
    return {"job": payload}


def history_chat(db, key, name, t):
    db.execute(
        """INSERT OR IGNORE INTO an_history_chats
          (uid,device,origin,project,session,id,name,stamp) VALUES(?,?,?,?,?,?,?,?)""",
        (*key, str(uuid4()), name, t),
    )
    return db.execute(f"SELECT * FROM an_history_chats WHERE {CHAT_KEY}", key).fetchone()


def stage_history(db, uid, jid, part):
    key = (uid, jid, str(part.mid), part.index)
    old = db.execute(
        """SELECT body FROM an_history_parts WHERE uid=? AND job=? AND mid=?
                     AND idx=?""",
        key,
    ).fetchone()
    if old:
        if old[0] != part.text:
            raise HTTPException(409, "历史分段内容冲突。")
        return
    if db.execute("SELECT count(*) FROM an_history_parts WHERE uid=?", (uid,)).fetchone()[0] >= 256:
        raise HTTPException(429, "待组装的历史分段过多。")
    db.execute("INSERT INTO an_history_parts VALUES(?,?,?,?,?)", (*key, part.text))


def history_text(db, uid, jid, turn):
    if not turn.chunks:
        return turn.full_text
    key = (uid, jid, str(turn.id))
    parts = db.execute(
        """SELECT idx,body FROM an_history_parts WHERE uid=? AND job=? AND mid=?
                      ORDER BY idx""",
        key,
    ).fetchall()
    if [p[0] for p in parts] != list(range(turn.chunks)):
        raise HTTPException(409, "历史分段不完整。")
    text = "".join(p[1] for p in parts)
    if len(text) > wire.MAX_TEXT:
        raise HTTPException(413, "本轮历史超出长度上限。")
    db.execute("DELETE FROM an_history_parts WHERE uid=? AND job=? AND mid=?", key)
    return text


def history_alias(key, mid):
    # Stop IDs identify a Codex turn across grants. A read-only copy must
    # instead belong to just one account, sender, project and granted session.
    value = digest(json.dumps(["agentnote.history.v1", *key, mid]))
    return str(UUID(hex=value[:32], version=4))


def history_target(db, key, chat_id, mid, cutoff):
    uid, device, origin, _, session = key
    existing = lookup(db, mid)
    separate = False
    if existing and existing["created_at"] > cutoff:
        # Pre-device notifications belong to the original owner sender.
        old = project_scope(
            uid, existing["device"] or "owner", existing["source"], existing["project"]
        )
        if old == key[:4] and existing["session"] == session:
            return mid, existing
        if old[:3] != key[:3] or existing["category"] != "stop":
            raise HTTPException(409, "历史编号冲突。")
        # A plain Stop before mobile enable, or a Stop before re-authorization.
        # Never attach the new text or input to the prior notification.
        separate = True
    alias = history_alias(key, mid)
    for row in db.execute(
        """SELECT h.mid,h.chat,c.device,c.origin FROM an_history_turns h
           JOIN an_history_chats c ON c.uid=h.uid AND c.id=h.chat
           WHERE h.uid=? AND h.mid IN (?,?)""",
        (uid, mid, alias),
    ):
        if row["mid"] == alias:
            # The older notification or cache may have expired since import.
            if row["chat"] == chat_id:
                separate = True
        elif row["chat"] != chat_id:
            if (row["device"], row["origin"]) != (device, origin):
                raise HTTPException(409, "历史编号冲突。")
            separate = True
    if separate:
        if lookup(db, alias):
            raise HTTPException(409, "历史编号冲突。")
        return alias, None
    return mid, None


def cache_turns(db, actor, job, turns, t):
    key = (*history_scope(job), job["session"])
    uid = actor.uid
    chat = history_chat(db, key, actor.name or job["origin"], t)
    cutoff = t - mobile_settings(db, uid).retention * 86400
    if job["n"] and job["count"] + len(turns) > job["n"]:
        raise HTTPException(409, "超出本次同步的轮次范围。")
    known = (
        set(past_replies(db, key[:4], key[4]))
        if any(turn.past_reply_id for turn in turns)
        else set()
    )
    for position, turn in enumerate(turns, job["count"]):
        if (
            (turn.desktop_prompt and not job["prompts"])
            or (job["from_ts"] is not None and turn.created_at < job["from_ts"])
            or (job["to_ts"] is not None and turn.created_at >= job["to_ts"])
        ):
            raise HTTPException(409, "超出本次同步的授权范围。")
        text = history_text(db, uid, job["id"], turn)
        if not text.strip():
            raise HTTPException(422, "历史回答不能为空。")
        # Previously delivered Stop IDs stay canonical, including phone turns.
        # v0.6 phone bridges used random IDs. Match only exact old results in
        # this conversation with an actual phone parent and a close timestamp.
        mid, existing = history_target(db, key, chat["id"], str(turn.id), cutoff)
        linked = str(turn.past_reply_id) if turn.past_reply_id else None
        if linked:
            if (
                linked not in known
                or existing
                or mid != str(turn.id)
                or db.execute(
                    """SELECT 1 FROM an_history_turns WHERE uid=? AND
                    ((past_reply_id=? AND mid!=?) OR (mid=? AND past_reply_id!=?))""",
                    (uid, linked, mid, mid, linked),
                ).fetchone()
            ):
                raise HTTPException(409, "历史回答和原追问不匹配。")
        if existing:
            if existing["parent_id"] or existing["category"] != "stop":
                continue
            prompt = db.execute(
                "SELECT desktop_prompt FROM an_notes WHERE uid=? AND mid=?", (uid, mid)
            ).fetchone()[0]
            if existing["has_full"] and not existing["truncated"]:
                if not turn.desktop_prompt or prompt:
                    continue
                # Only cache the newly authorized input. Its own TTL still applies.
                text = ""
        if (
            not linked
            and db.execute(
                """SELECT 1 FROM an_notes n JOIN messages m ON m.id=n.mid
                JOIN an_jobs j ON j.uid=n.uid AND j.mid=n.parent_id AND j.result_id=n.mid
                WHERE n.uid=? AND n.device=? AND (?='' OR m.source=?) AND n.project=?
                AND n.session=? AND n.parent_id IS NOT NULL AND n.full_text=?
                AND m.created_at>? AND ? BETWEEN j.created_at-5 AND m.created_at+5
                AND (? IS NULL OR substr(?,1,length(j.text))=j.text) LIMIT 1""",
                (
                    uid,
                    key[1],
                    key[2],
                    key[2],
                    key[3],
                    key[4],
                    text,
                    cutoff,
                    turn.created_at,
                    turn.desktop_prompt,
                    turn.desktop_prompt,
                ),
            ).fetchone()
        ):
            continue
        changed = db.execute(
            """INSERT INTO an_history_turns(uid,chat,mid,created_at,imported,position,full_text,
                     truncated,desktop_prompt,prompt_truncated,prompt_stamp,past_reply_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
              ON CONFLICT(uid,mid) DO UPDATE SET
                imported=excluded.imported,created_at=excluded.created_at,position=excluded.position,
                full_text=excluded.full_text,truncated=excluded.truncated,
                past_reply_id=coalesce(excluded.past_reply_id,past_reply_id),
                desktop_prompt=CASE WHEN coalesce(excluded.past_reply_id,past_reply_id) IS NULL THEN coalesce(excluded.desktop_prompt,desktop_prompt) END,
                prompt_stamp=CASE WHEN coalesce(excluded.past_reply_id,past_reply_id) IS NULL THEN coalesce(excluded.prompt_stamp,prompt_stamp) END,
                prompt_truncated=CASE WHEN excluded.desktop_prompt IS NULL THEN prompt_truncated
                                  ELSE excluded.prompt_truncated END
                WHERE chat=excluded.chat""",
            (
                uid,
                chat["id"],
                mid,
                turn.created_at,
                t,
                position,
                text,
                turn.truncated,
                turn.desktop_prompt,
                turn.prompt_truncated,
                t if turn.desktop_prompt else None,
                linked,
            ),
        )
        if not changed.rowcount:
            raise HTTPException(409, "历史编号冲突。")
    db.execute(
        """UPDATE an_history_chats SET revision=revision+1,last_sync=?,stamp=?
                WHERE uid=? AND id=?""",
        (t, t, uid, chat["id"]),
    )


def discovery_label(value):
    clean = "".join(ch if ch.isprintable() else " " for ch in value or "")
    return " ".join(clean.split()) or None


def recover_answer(db, actor, request, data, t):
    """The single verified reply replaces any read-only cache in one transaction."""
    if not data.turns or len(data.turns) != 1:
        raise HTTPException(409, "本次仅可找回一个回答。")
    turn = data.turns[0]
    if str(turn.recover_id) != request["recover_id"] or turn.desktop_prompt is not None:
        raise HTTPException(409, "找回回答与原追问不匹配。")
    uid, jid, mid = actor.uid, request["id"], str(turn.id)
    parent = recovery_target(db, history_scope(request), request["session"], request["recover_id"])
    if lookup(db, mid):
        raise HTTPException(409, "该回答已存在，请刷新原对话。")
    if db.execute(
        """SELECT 1 FROM an_history_turns WHERE uid=? AND
           ((past_reply_id=? AND mid!=?) OR (mid=? AND past_reply_id!=?))""",
        (uid, request["recover_id"], mid, mid, request["recover_id"]),
    ).fetchone():
        raise HTTPException(409, "回答编号与已同步的原回合不一致。")
    text = history_text(db, uid, jid, turn).strip()
    if (
        not text
        or db.execute("SELECT 1 FROM an_history_parts WHERE uid=? AND job=?", (uid, jid)).fetchone()
    ):
        raise HTTPException(409, "回答为空或仍有其他历史分段。")
    msg = Message(
        id=turn.id,
        kind="notify",
        category="stop",
        source=parent["source"],
        title="Codex 回合结束",
        body=text if len(text) <= 180 else text[:179] + "…",
        project=parent["project"],
        session=parent["session"],
        job_id=turn.recover_id,
        can_reply=True,
        permission_mode=parent["permission_mode"],
        full_text=text,
        truncated=turn.truncated,
        **({"key_id": parent["key_id"]} if parent["permission_mode"] == "inherit" else {}),
    )
    # A recovered result is requested by a person reading the chat. Do not
    # send another push or count the time until recovery as model runtime.
    result = publish(db, actor, msg, None, recovered=True)
    if result["status"] != "notice":
        raise HTTPException(409, "该回答已移除或已关闭同步。")
    db.execute(
        """UPDATE an_history_jobs SET status='completed',stamp=?,count=1
           WHERE uid=? AND id=?""",
        (t, uid, jid),
    )
    return {"ok": True, "recovered_id": mid}


def submit_history(db, actor, data):
    t = now()
    uid = actor.uid
    jid = str(data.id)
    job = db.execute(
        """SELECT * FROM an_history_jobs WHERE uid=? AND device=? AND id=?
              AND status='running' AND stamp>?""",
        (uid, actor.device, jid, t - 300),
    ).fetchone()
    if not job:
        raise HTTPException(404, "未找到本机有效的历史请求。")
    if not device_enabled(uid, job["phone"], db):
        raise HTTPException(409, "发起请求的设备已解绑。")
    permission = history_grant(db, mobile_settings(db, uid), history_scope(job))
    if permission is None or (job["prompts"] and not permission):
        raise HTTPException(409, "项目授权或同步设置已更改。")
    if isinstance(data, wire.HistoryFinish):
        if data.status == "completed" and job["kind"] == "recover":
            raise HTTPException(409, "未收到核实过的原回答。")
        if (
            data.status == "completed"
            and db.execute(
                "SELECT 1 FROM an_history_parts WHERE uid=? AND job=?", (uid, jid)
            ).fetchone()
        ):
            raise HTTPException(409, "仍有未组装的历史分段。")
        if data.status == "completed" and job["kind"] == "sync":
            chat = history_chat(
                db, (*history_scope(job), job["session"]), actor.name or job["origin"], t
            )
            db.execute(
                "UPDATE an_history_chats SET last_sync=? WHERE uid=? AND id=?", (t, uid, chat["id"])
            )
        db.execute("DELETE FROM an_history_parts WHERE uid=? AND job=?", (uid, jid))
        error = None
        if data.status == "failed":
            fallback = (
                "请将电脑端升级到 v0.7.3 或以上并重启 Bridge，再核对原会话。"
                if job["kind"] == "recover"
                else "电脑未能完成历史请求。请核对原对话，并确认客户端已更新。"
            )
            error = HISTORY_FAILURES.get(data.error, fallback)
        db.execute(
            "UPDATE an_history_jobs SET status=?,error=?,stamp=? WHERE uid=? AND id=?",
            (data.status, error, t, uid, jid),
        )
        return {"ok": True}
    count = 0
    if job["kind"] == "discover":
        if not isinstance(data, wire.HistoryBatch) or not data.entries:
            raise HTTPException(409, "查找请求不接收对话正文。")
        # The phone opts in per discovery. A preview needs both consents and
        # is never retained when a real title exists.
        for row in data.entries:
            title = discovery_label(row.title) if job["titles"] else None
            preview = None
            if job["titles"] and job["prompts"] and not title:
                preview = discovery_label(row.preview)
            inserted = db.execute(
                """INSERT OR IGNORE INTO an_history_entries
                      (uid,job,id,session,updated,title,preview) VALUES(?,?,?,?,?,?,?)""",
                (uid, jid, str(row.id), row.session, row.updated, title, preview),
            ).rowcount
            count += inserted
            if not inserted and title:
                db.execute(
                    """UPDATE an_history_entries SET title=?,preview=NULL
                       WHERE uid=? AND job=? AND session=? AND title IS NULL""",
                    (title, uid, jid, row.session),
                )
    elif isinstance(data, wire.HistoryPart):
        stage_history(db, uid, jid, data)
    elif job["kind"] == "recover":
        return recover_answer(db, actor, job, data, t)
    elif not data.turns or any(turn.recover_id for turn in data.turns):
        raise HTTPException(409, "同步请求只接收指定会话的回答。")
    else:
        cache_turns(db, actor, job, data.turns, t)
        count = len(data.turns)
    db.execute(
        """UPDATE an_history_jobs SET count=count+?,stamp=? WHERE uid=? AND id=?""",
        (count, t, uid, jid),
    )
    return {"ok": True}


def publish(db, actor, msg, tasks, *, recovered=False):
    uid = actor.uid
    mid = str(msg.id)
    t = now()
    category = msg.category or msg.kind
    scope = project_scope(uid, actor.device, msg.source, msg.project)
    alias = (
        history_alias((*scope, msg.session), mid) if category == "stop" and msg.session else None
    )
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
    if erased(db, uid, actor.device, mid) or (alias and erased(db, uid, actor.device, alias)):
        return prefs.remember(mid, "off", t)
    retry = prefs.suppressed(mid, t)
    if retry:
        return retry
    parent = None
    start = beat = None
    if msg.job_id:
        job = job_for(db, actor, msg.job_id)
        if (
            (not recoverable(job) if recovered else job["status"] not in ("received", "running"))
            or job["mode"] != "reply"
            or (job["session"], job["project"]) != (msg.session, msg.project)
        ):
            raise HTTPException(409, "会话或轮次不匹配。")
        parent = job["mid"]
        if not recovered:
            start, beat = job["started_at"], job["last_heartbeat"]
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
    revoked = False
    if category == "stop" and msg.session and msg.project:
        current = clear_activity(db, scope, msg.session, mid, msg.job_id)
        if current and not msg.job_id:
            start, beat, revoked = current
    if mode == "off":
        if msg.job_id:
            finish(db, uid, str(msg.job_id), "completed", "本轮结果被通知设置过滤。", t=t)
        db.execute(
            "DELETE FROM an_chunks WHERE uid=? AND device=? AND mid=?", (uid, actor.device, mid)
        )
        return prefs.remember(mid, "off", t)
    if recovered:
        mode = "silent"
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
    # A real Stop arriving just after the matching import supersedes the
    # read-only cache. Never let an old cache alias a different conversation.
    cached = db.execute(
        """SELECT c.* FROM an_history_chats c JOIN an_history_turns h
             ON c.uid=h.uid AND c.id=h.chat WHERE h.uid=? AND h.mid=?""",
        (uid, mid),
    ).fetchone()
    if cached:
        if category != "stop" or history_scope(cached) != scope or cached["session"] != msg.session:
            raise HTTPException(409, "编号已被其他对话使用。")
        db.execute("DELETE FROM an_history_turns WHERE uid=? AND mid=?", (uid, mid))
    if alias:
        db.execute(
            f"""DELETE FROM an_history_turns WHERE uid=? AND mid=?
                AND chat=(SELECT id FROM an_history_chats WHERE {CHAT_KEY})""",
            (uid, alias, *scope, msg.session),
        )
    expires = t + msg.ttl_seconds if msg.kind == "ask" else None
    allowed = cfg.allowed(msg.project)
    text = whole(db, actor, msg)
    body = msg.body
    if msg.prompt_allowed is not None:
        set_topic(db, scope, "", prompt_allowed=msg.prompt_allowed)
    prompt = None
    if msg.desktop_prompt and allowed["sync"] and text and not revoked and not paused(db, scope):
        prompt = msg.desktop_prompt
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
                truncated,can_reply,permission_mode,key_id,desktop_prompt,prompt_truncated,
                started_at,last_heartbeat,duration_seconds)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
            prompt,
            bool(prompt and msg.prompt_truncated),
            start,
            beat,
            elapsed(start, t),
        ),
    )
    if msg.job_id:
        if recovered:
            db.execute(
                "UPDATE an_jobs SET started_at=NULL WHERE uid=? AND id=?", (uid, str(msg.job_id))
            )
        finish(db, uid, str(msg.job_id), "completed", result_id=mid, t=t)
    if category == "permission" and msg.session and msg.project:
        # A verified running heartbeat can clear this later, including in the
        # same second. A simple liveness update preserves the pending decision.
        db.execute(
            f"""UPDATE an_activity SET approval_at=?,after_seq=max(0,after_seq)
                WHERE {CHAT_KEY} AND state='running'""",
            (t, *scope, msg.session),
        )
        db.execute(
            """UPDATE an_jobs SET approval_at=? WHERE uid=? AND device=? AND project=?
                AND session=? AND mode='reply' AND status IN ('received','running')
                AND (device!='owner' OR mid IN (SELECT id FROM messages WHERE source=?))""",
            (t, uid, actor.device, msg.project, msg.session, msg.source),
        )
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
            if query.source is not None:
                scope = project_scope(actor.uid, actor.device, query.source, query.project)
                result.update(
                    supports_heartbeat=True,
                    supports_prompts=True,
                    prompt_sync=result["sync"] and not paused(db, scope),
                    supports_live_prompts=True,
                    live_prompt_sync=live_enabled(db, cfg, scope),
                )
            if query.job_id is not None:
                result["job_valid"] = job_valid(db, actor, query, cfg)
            return result
    with connect(True) as db:
        if action == "heartbeat":
            return heartbeat(db, actor, parse(wire.Heartbeat, data))
        if action == "activity":
            return activity(db, actor, parse(wire.Activity, data))
        if action == "history_claim":
            return claim_history(db, actor, parse(wire.HistoryClaim, data))
        if isinstance(action, str) and action in HISTORY_WRITES:
            return submit_history(db, actor, parse(HISTORY_WRITES[action], data))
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

"""AgentNote API, one inbox per server. Static files live only in web/."""

import json
import os
from pathlib import Path

import prefs
import push
from access import Access, guard
from admin import digest, load
from database import MAX_AGE, connect, lifespan, now
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from models import Endpoint, Message, Reply, Sub
from pydantic import UUID4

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
    # Never echo malformed inputs, including subscription material.
    return JSONResponse({"detail": "格式有误，请检查字段类型、选项和长度。"}, status_code=422)


def view(row, full=False):
    if row["kind"] == "notify":
        status = "notice"
    elif row["answer"] is not None:
        status = "answered"
    else:
        status = "expired" if row["expires_at"] <= now() else "pending"
    data = dict(id=row["id"], status=status, answer=row["answer"], expires_at=row["expires_at"])
    if "mode" in row.keys():
        data["delivery"] = row["mode"] or "legacy"
    if full:
        data["category"] = row["category"] or row["kind"]
        data["count"] = row["times"] or 1
        data.update({k: row[k] for k in ("kind", "source", "title", "body", "created_at")})
        data["options"] = json.loads(row["options"])
    return data


def send_push(row, kind, mid, ttl):
    code = push.deliver(json.loads(row["payload"]), config["email"], kind, mid, ttl)
    if code in (404, 410):
        with connect(True) as db:
            db.execute("DELETE FROM subs WHERE endpoint=? AND payload=?", tuple(row))
    return code


def fanout(kind, mid, ttl):
    with connect() as db:
        if prefs.read(db).delivery(kind, now()) != "push":
            return
        rows = db.execute("SELECT endpoint,payload FROM subs").fetchall()
    for row in rows:
        code = send_push(row, kind, mid, ttl)
        if code not in (200, 201, 202):
            print("Web Push failed, status:", code, flush=True)


@app.get("/healthz")
def health():
    return {"ok": True}


@app.get("/api/version")
def version():
    return {"version": VERSION}


@app.get("/api/preferences", dependencies=PHONE)
def preferences():
    with connect() as db:
        return prefs.read(db).export(now())


@app.post("/api/preferences", dependencies=PHONE)
def update_preferences(settings: prefs.Preferences):
    t = now()
    if settings.snooze_until > t + 2 * 86400:
        raise HTTPException(422, "临时暂停不能超过两天。")
    with connect(True) as db:
        result = prefs.write(db, settings, t)
        if result is None:
            raise HTTPException(409, "设置已在其他设备上更新，请重新加载后再保存。")
        return result.export(t)


WITH_DELIVERY = """SELECT m.*,d.category,d.mode,d.times FROM messages m
                    LEFT JOIN an_delivery d ON m.id=d.mid """


@app.post("/api/messages", dependencies=AGENT)
def publish(message: Message, tasks: BackgroundTasks):
    if len(message.options) != len(set(message.options)) or (
        message.kind == "notify" and message.options
    ):
        raise HTTPException(422, "仅问题可带选项，选项不能重复。")
    category = message.category or message.kind
    if (category == "ask") != (message.kind == "ask"):
        raise HTTPException(422, "问题和通知类型不匹配。")
    mid = str(message.id)
    # An omitted optional category must keep the original request fingerprint.
    fingerprint = digest(message.model_dump_json(exclude_none=True))
    with connect(True) as db:
        t = now()
        existing = db.execute(WITH_DELIVERY + "WHERE m.id=?", (mid,)).fetchone()
        if existing:
            if existing["request_hash"] != fingerprint:
                raise HTTPException(409, "编号已被使用。")
            return view(existing)
        receipt = prefs.suppressed(mid, t)
        if receipt:
            return receipt
        policy = prefs.read(db)
        mode = policy.delivery(category, t)
        if mode == "off":
            return prefs.remember(mid, "off", t)
        sig = prefs.signature(message, category, policy, mode)
        if prefs.combine(db, sig, t):
            return prefs.remember(mid, "duplicate", t)
        recent = db.execute(
            "SELECT COUNT(*) FROM messages WHERE created_at>?", (t - 60,)
        ).fetchone()[0]
        if recent >= 20:
            raise HTTPException(429, "每分钟最多 20 条。")
        expires = t + message.ttl_seconds if message.kind == "ask" else None
        db.execute(
            """INSERT INTO messages(id,source,kind,title,body,options,created_at,
                   expires_at,answer,request_hash) VALUES(?,?,?,?,?,?,?,?,NULL,?)""",
            (
                mid,
                message.source,
                message.kind,
                message.title,
                message.body,
                json.dumps(message.options),
                t,
                expires,
                fingerprint,
            ),
        )
        db.execute(
            "INSERT INTO an_delivery(mid,category,mode,sig,first_at) VALUES(?,?,?,?,?)",
            (mid, category, mode, sig, t),
        )
        result = view(db.execute(WITH_DELIVERY + "WHERE m.id=?", (mid,)).fetchone())
    if mode == "push" and config["vapid_key"]:
        tasks.add_task(fanout, category, mid, min(300, message.ttl_seconds))
    return result


@app.get("/api/questions/{mid}", dependencies=AGENT)
def read_answer(mid: UUID4):
    with connect() as db:
        row = db.execute(WITH_DELIVERY + "WHERE m.id=? AND m.kind='ask'", (str(mid),)).fetchone()
    if row is None:
        raise HTTPException(404, "问题不存在或已清理。")
    return view(row)


@app.get("/api/inbox", dependencies=PHONE)
def inbox():
    with connect() as db:
        revision = prefs.read(db).revision
        rows = db.execute(
            WITH_DELIVERY
            + """WHERE m.created_at>?
            ORDER BY (answer IS NULL AND expires_at IS NOT NULL AND expires_at>?) DESC,
            m.created_at DESC, m.rowid DESC LIMIT 200""",
            (now() - MAX_AGE, now()),
        ).fetchall()
    return {
        "items": [view(row, True) for row in rows],
        "vapid_key": config["vapid_key"],
        "version": VERSION,
        "settings_revision": revision,
    }


@app.post("/api/questions/{mid}/reply", dependencies=PHONE)
def reply(mid: UUID4, data: Reply):
    with connect(True) as db:
        row = db.execute(WITH_DELIVERY + "WHERE m.id=? AND m.kind='ask'", (str(mid),)).fetchone()
        if row is None:
            raise HTTPException(404, "问题不存在。")
        if row["answer"] is not None:
            raise HTTPException(409, "这条问题已被回复。")
        if row["expires_at"] <= now():
            raise HTTPException(410, "这条问题已过期。")
        db.execute("UPDATE messages SET answer=? WHERE id=?", (data.answer, str(mid)))
    return {"ok": True}


@app.post("/api/subscribe", dependencies=PHONE)
def subscribe(data: Sub):
    sub = {"endpoint": data.endpoint, "keys": {k: data.keys.get(k, "") for k in ("auth", "p256dh")}}
    if not config["vapid_key"] or not push.valid(sub):
        raise HTTPException(422, "订阅无效或推送服务不在允许列表内。")
    with connect(True) as db:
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
        db.execute("DELETE FROM subs WHERE endpoint=?", (data.endpoint,))
    return {"ok": True}


@app.post("/api/test-push", dependencies=PHONE)
def test_push(data: Endpoint):
    with connect() as db:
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

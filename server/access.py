"""Application access control. Deploy behind the loopback reverse proxy with one worker."""

import asyncio
import hmac
import os
import secrets
import time
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from uuid import uuid4

import prefs
from admin import cancel_queued, digest
from database import connect, now
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'; img-src 'self' data:; worker-src 'self'"
    ),
}
MAX_BODY = 32768


def sender_networks(value):
    """An empty/malformed network list must not disable the filter."""
    if value.strip() == "*":
        return None
    networks = tuple(ip_network(entry.strip()) for entry in value.split(","))
    if any(net.prefixlen == 0 for net in networks):
        raise ValueError("Use * explicitly to accept all sender IPs.")
    return networks


@dataclass(frozen=True)
class Identity:
    uid: str
    device: str
    name: str
    role: str
    primary: bool = False


# Lifespan, maintenance tasks and local tests operate on the legacy tables.
# The HTTP middleware replaces this with an unprivileged identity per request.
_current = ContextVar("agentnote_principal", default=Identity("owner", "owner", "", "system"))
_ANONYMOUS = Identity("", "", "", "")


def identity():
    return _current.get()


def enabled_devices(uid, db):
    """Fetch an account's at most twelve devices once for a whole inbox page."""
    devices = {
        row[0]
        for row in db.execute(
            """SELECT d.id FROM an_devices d JOIN an_users u ON u.uid=d.uid
            WHERE d.uid=? AND u.enabled=1""",
            (uid,),
        )
    }
    if uid == "owner":
        devices.add("owner")
    return devices


def device_enabled(uid, device, db=None):
    if uid == "owner" and device == "owner":
        return True
    if db is None:
        with connect(uid="owner") as conn:
            return device_enabled(uid, device, conn)
    return device in enabled_devices(uid, db)


def _lookup(token_hash, role):
    with connect(uid="owner") as db:
        row = db.execute(
            """SELECT d.uid, d.id, d.name, d.primary_phone FROM an_devices d
               JOIN an_users u ON u.uid=d.uid
               WHERE d.token_hash=? AND d.role=? AND u.enabled=1""",
            (token_hash, role),
        ).fetchone()
        if row:
            return Identity(row["uid"], row["id"], row["name"], role, bool(row["primary_phone"]))


def _exchange(code, role):
    # Validate role and redeem under one SQLite write lock, including concurrent requests.
    with connect(True, uid="owner") as db:
        key = digest(code)
        row = db.execute(
            """SELECT c.* FROM an_codes c JOIN an_users u ON c.uid=u.uid
               WHERE code_hash=? AND role=? AND expires_at>? AND u.enabled=1""",
            (key, role, now()),
        ).fetchone()
        if not row:
            return None
        uid = row["uid"]
        name = row["name"]
        if row["invite"]:
            uid = str(uuid4())
            db.execute("INSERT INTO an_users(uid,name) VALUES(?,?)", (uid, name))
            db.execute(
                "INSERT INTO guest_preferences VALUES(?,1,?)",
                (uid, prefs.initial().model_dump_json()),
            )
        elif _device_count(db, uid) >= 12:
            raise HTTPException(409, "账户已绑定 12 台设备，请先解绑。")
        token = "an_" + role + "_" + secrets.token_urlsafe(32)
        db.execute(
            """INSERT INTO an_devices(id,uid,role,name,token_hash,primary_phone)
               VALUES(?,?,?,?,?,?)""",
            (str(uuid4()), uid, role, name, digest(token), row["invite"]),
        )
        db.execute("DELETE FROM an_codes WHERE code_hash=?", (key,))
        return {"token": token, "name": name}


def _phone():
    actor = identity()
    if actor.role != "phone":
        raise HTTPException(403, "需要手机端身份。")
    return actor


def _device_count(db, uid):
    count = db.execute("SELECT count(*) FROM an_devices WHERE uid=?", (uid,)).fetchone()[0]
    return count + (2 if uid == "owner" else 0)


def account_info():
    actor = _phone()
    admin = actor.uid == "owner" and actor.primary
    devices = []
    current = actor.device
    if actor.uid == "owner":
        if current == "owner":
            current = "owner-phone"
        devices.extend(
            [
                dict(id="owner-phone", role="phone", name="原手机令牌", revocable=False),
                dict(id="owner-agent", role="agent", name="原发送令牌", revocable=False),
            ]
        )
    with connect() as db:
        devices.extend(
            dict(
                id=row["id"],
                role=row["role"],
                name=row["name"],
                revocable=actor.primary and not row["primary_phone"],
            )
            for row in db.execute(
                "SELECT * FROM an_devices WHERE uid=? ORDER BY rowid", (actor.uid,)
            )
        )
        data = dict(
            uid=actor.uid,
            name=db.execute("SELECT name FROM an_users WHERE uid=?", (actor.uid,)).fetchone()[0],
            admin=admin,
            devices=devices,
            current_device=current,
            can_manage=actor.primary,
        )
        if admin:
            data["users"] = [
                dict(id=row["uid"], name=row["name"], enabled=bool(row["enabled"]))
                for row in db.execute("SELECT * FROM an_users WHERE uid!='owner' ORDER BY rowid")
            ]
    return data


def _check(condition):
    if not condition:
        raise HTTPException(422, "请检查名称、设备、角色及操作参数。")


def account_action(payload):
    actor = _phone()
    if not actor.primary:
        raise HTTPException(403, "仅主手机可管理账户。")
    _check(isinstance(payload, dict))
    action = payload.get("action")
    if action in ("user", "invite") and actor.uid != "owner":
        raise HTTPException(403, "仅管理员可管理用户。")
    if action in ("invite", "pair", "rename"):
        name = payload.get("name")
        _check(isinstance(name, str) and 1 <= len(name.strip()) <= 40 and name.isprintable())
        name = name.strip()
    if action in ("rename", "revoke", "user"):
        target = payload.get("id")
        _check(isinstance(target, str) and 1 <= len(target) <= 48)
    with connect(True) as db:
        if action in ("invite", "pair"):
            invite = action == "invite"
            _check(set(payload) == ({"action", "name"} if invite else {"action", "name", "role"}))
            role = "phone" if invite else payload.get("role")
            _check(role in ("phone", "agent"))
            if not invite and _device_count(db, actor.uid) >= 12:
                raise HTTPException(409, "账户已绑定 12 台设备，请先解绑。")
            stamp = now()
            db.execute("DELETE FROM an_codes WHERE expires_at<=?", (stamp,))
            if (
                db.execute("SELECT count(*) FROM an_codes WHERE uid=?", (actor.uid,)).fetchone()[0]
                >= 12
            ):
                raise HTTPException(429, "有效邀请码和配对码过多，请等待已有验证码过期。")
            code = ("an_invite_" if invite else "an_pair_") + secrets.token_urlsafe(16)
            expires = stamp + 600
            db.execute(
                "INSERT INTO an_codes VALUES(?,?,?,?,?,?)",
                (digest(code), actor.uid, name, role, expires, int(invite)),
            )
            return {"code": code, "expires_at": expires}
        if action == "user":
            _check(set(payload) == {"action", "id", "enabled"} and type(payload["enabled"]) is bool)
            if (
                target == "owner"
                or not db.execute(
                    "UPDATE an_users SET enabled=? WHERE uid=?", (int(payload["enabled"]), target)
                ).rowcount
            ):
                raise HTTPException(404, "账户不存在。")
            if not payload["enabled"]:
                cancel_queued(db, target)
                db.execute("DELETE FROM an_codes WHERE uid=?", (target,))
        elif action in ("rename", "revoke"):
            _check(
                set(payload)
                == ({"action", "id", "name"} if action == "rename" else {"action", "id"})
            )
            row = db.execute(
                "SELECT role,primary_phone FROM an_devices WHERE uid=? AND id=?",
                (actor.uid, target),
            ).fetchone()
            if not row:
                raise HTTPException(404, "未找到该设备。")
            if action == "rename":
                db.execute(
                    "UPDATE an_devices SET name=? WHERE id=? AND uid=?", (name, target, actor.uid)
                )
            else:
                if row["primary_phone"]:
                    raise HTTPException(409, "不能解绑主手机。")
                cancel_queued(db, actor.uid, row["role"], target)
                db.execute("DELETE FROM an_devices WHERE uid=? AND id=?", (actor.uid, target))
                db.execute(
                    """DELETE FROM subs WHERE endpoint IN
                       (SELECT endpoint FROM an_endpoints WHERE uid=? AND device=?)""",
                    (actor.uid, target),
                )
        else:
            _check(False)
    return {"ok": True}


class Access:
    def __init__(self, config):
        self.config = config
        self.networks = sender_networks(os.getenv("AGENTNOTE_SENDERS", "127.0.0.1,::1"))
        proxy = os.getenv("AGENTNOTE_PROXY", "0")
        if proxy not in ("0", "1"):
            raise ValueError("AGENTNOTE_PROXY must be 0 or 1")
        self.proxy = proxy == "1"
        self.buckets = OrderedDict()

    def peer(self, request):
        try:
            peer = ip_address(request.client.host if request.client else "")
            if self.proxy:
                # Caddy overwrites this field. Uvicorn must use --no-proxy-headers.
                headers = request.headers.getlist("x-agentnote-peer")
                if not peer.is_loopback or len(headers) != 1:
                    raise ValueError
                peer = ip_address(headers[0])
            return peer
        except ValueError:
            raise HTTPException(403, "无法确认请求来源。") from None

    def limit(self, kind, host, burst, per_minute):
        # Called only on the event loop. Bound memory even if mobile IPs change frequently.
        key = (kind, host)
        tick = time.monotonic()
        left, when = self.buckets.pop(key, (float(burst), tick))
        left = min(burst, left + max(0, tick - when) * (per_minute / 60))
        self.buckets[key] = (left - int(left >= 1), tick)
        if len(self.buckets) > 4096:
            self.buckets.popitem(last=False)
        if left < 1:
            raise HTTPException(429, "请求频繁，请稍后重试。", headers={"Retry-After": "10"})

    def require(self, role):
        async def authorize(request: Request):
            peer = self.peer(request)
            if role == "agent" and self.networks is not None:
                if not any(peer in net for net in self.networks):
                    raise HTTPException(403, "当前网络未获发送端权限。")
            # Up to 357 authenticated 23 KiB parts per 8 MiB attachment.
            # Do not exhaust heartbeat / approval budgets during a transfer.
            path = request.scope["path"]
            upload = path == "/api/media/upload"
            action = None
            if (
                path == ("/api/messages" if role == "agent" else "/api/preferences")
                and request.method == "POST"
            ):
                body = await request.json() if await request.body() else None
                action = body.get("action") if isinstance(body, dict) else None
            if role == "agent" and (upload or action == "media_upload"):
                self.limit("media-upload", peer, 720, 720)
            elif action in (
                ("file_result", "file_read") if role == "agent" else ("file_get", "file_put")
            ):
                self.limit("file-block-" + role, peer, 1280, 1280)
            elif action in (
                ("file_claim", "file_commit", "file_reject", "file_revoke")
                if role == "agent"
                else ("file_open", "file_status", "file_cancel")
            ):
                self.limit("file-control-" + role, peer, 180, 360)
            else:
                self.limit("api", peer, 90, 180)
            auth = request.headers.getlist("authorization")
            token = auth[0][7:] if len(auth) == 1 and auth[0].startswith("Bearer ") else ""
            if token.startswith(("an_pair_", "an_invite_")):
                required = "/api/preferences" if role == "phone" else "/api/messages"
                if (
                    request.method == "POST"
                    and request.scope["path"] == required
                    and not request.url.query
                    and await request.body()
                    and await request.json() == {"action": "exchange"}
                ):
                    self.limit("pair", peer, 8, 10)
                    result = await asyncio.to_thread(_exchange, token, role)
                    if result:
                        request.state.exchange = result
                        return
                raise HTTPException(401, "邀请码或配对码无效、已使用或已过期。")
            key = digest(token)
            actor = None
            if token and hmac.compare_digest(key, self.config[role]):
                actor = Identity("owner", "owner", "", role, role == "phone")
            elif token.startswith("an_" + role + "_") and len(token) <= 64:
                actor = await asyncio.to_thread(_lookup, key, role)
            if actor is None:
                self.limit("invalid", peer, 15, 15)
                raise HTTPException(401, "请核对设备令牌。")
            if role == "phone" and isinstance(action, str) and action.startswith("file_"):
                request.state.file_credential = digest("agentnote:file:" + token)
            _current.set(actor)
            if request.scope["path"] == "/api/test-push":
                self.limit("tests", actor.uid, 4, 6)

        return [Depends(authorize)]


async def guard(request: Request, call_next):
    context = _current.set(_ANONYMOUS)
    try:
        return await _guard(request, call_next)
    finally:
        _current.reset(context)


async def _guard(request: Request, call_next):
    if request.method == "POST":
        size = request.headers.get("content-length", "")
        if not size.isascii() or not size.isdigit() or len(size) > 6 or int(size) > MAX_BODY:
            return JSONResponse({"detail": "请求过大或缺少长度。"}, 413, headers=SECURITY_HEADERS)
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/json":
            return JSONResponse({"detail": "请使用 JSON。"}, 415, headers=SECURITY_HEADERS)
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response

"""Local-only key management. Use the service account and stop the server before rotation."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

HOME = Path(os.environ.get("AGENTNOTE_HOME", "~/.local/share/agentnote")).expanduser().resolve()
CONFIG = HOME / "settings.json"
DB = HOME / "messages.sqlite3"
PEM = HOME / "vapid.pem"


def digest(key):
    return hashlib.sha256(key.encode()).hexdigest()


def load():
    if not CONFIG.exists():
        raise SystemExit("请先运行 python server/admin.py init")
    if (HOME.stat().st_mode | CONFIG.stat().st_mode) & 0o077:
        raise SystemExit("数据目录须为 700，settings.json 须为 600")
    return json.loads(CONFIG.read_text(encoding="utf8"))


def cancel_queued(db, uid, mode=None, device=None):
    """Never deliver work queued before an account suspension or lost token."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(an_jobs)")}
    if not columns:
        return
    sql = """UPDATE an_jobs SET status='failed',steerable=0,error='账户或设备已停用，未发送。'
                WHERE uid=? AND status='queued'"""
    params = (uid,)
    if mode == "agent":
        sql += " AND device=?"
        params += (device,)
    elif mode == "phone" and "phone" in columns:
        sql += " AND phone=?"
        params += (device,)
    db.execute(sql, params)
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='an_creates'"
    ).fetchone():
        where = {"agent": " AND device=?", "phone": " AND phone=?"}.get(mode, "")
        db.execute(
            """UPDATE an_creates SET status='failed',text=NULL,proof=NULL,error='账户或设备已停用，未发送。'
               WHERE uid=? AND status IN ('queued','received')"""
            + where,
            params,
        )
        db.execute(
            """UPDATE an_creates SET revoked=1 WHERE uid=? AND status='bound'
            AND id IN (SELECT id FROM an_jobs WHERE uid=an_creates.uid AND status='received')"""
            + where,
            params,
        )
        if mode != "phone":
            db.execute("DELETE FROM an_create_sources WHERE uid=?" + where, params)
    if "desktop_key" in columns:
        where = {"agent": " AND device=?", "phone": " AND phone=?"}.get(mode, "")
        db.execute(
            """UPDATE an_jobs SET status='failed',proof=NULL,error='账户或设备已停用，未确认追加。'
               WHERE uid=? AND desktop_key IS NOT NULL AND status='received'"""
            + where,
            params,
        )
        if mode != "phone":
            db.execute("UPDATE an_activity SET desktop_key=NULL WHERE uid=?" + where, params)
    if "progress" in columns:
        # A disabled account or revoked device cannot leave a live preview
        # behind, or have it restored by a late completion after reactivation.
        where = {"agent": " AND device=?", "phone": " AND phone=?"}.get(mode, "")
        db.execute(
            """UPDATE an_jobs SET progress='' WHERE uid=?
               AND status IN ('received','running')"""
            + where,
            params,
        )
        if mode != "phone":
            db.execute("UPDATE an_activity SET progress='' WHERE uid=?" + where, params)
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='an_history_jobs'"
    ).fetchone():
        sql = """UPDATE an_history_jobs SET status='failed',error='账户或设备已停用，请重新请求。'
                 WHERE uid=? AND status IN ('queued','running')"""
        if mode in ("agent", "phone"):
            sql += " AND device=?" if mode == "agent" else " AND phone=?"
        db.execute(sql, params)
        db.execute(
            """DELETE FROM an_history_parts WHERE uid=? AND job IN (
            SELECT id FROM an_history_jobs WHERE uid=? AND status='failed')""",
            (uid, uid),
        )
        if mode == "agent":
            db.execute("DELETE FROM an_history_projects WHERE uid=? AND device=?", (uid, device))


def _manage_guest(parser, args):
    """Out-of-band recovery for a lost primary phone, using only the service account."""
    if not DB.exists():
        parser.error("请先启动一次 v0.4 服务。")
    with closing(sqlite3.connect(DB)) as db, db:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='an_users'"
        ).fetchone():
            parser.error("请先启动一次 v0.4 服务。")
        if args.action == "users":
            for uid, name, enabled in db.execute(
                "SELECT uid, name, enabled FROM an_users WHERE uid!='owner' ORDER BY rowid"
            ):
                print(uid, "启用" if enabled else "停用", name)
            return
        if args.action != "rotate-phone" or args.user_id == "owner":
            parser.error("--user-id 仅可与 rotate-phone 一起用于访客主手机。")
        db.execute("BEGIN IMMEDIATE")
        pair = db.execute(
            """SELECT d.id FROM an_devices d JOIN an_users u ON u.uid=d.uid
               WHERE d.primary_phone=1 AND d.uid=? AND u.enabled=1""",
            (args.user_id,),
        ).fetchone()
        if not pair:
            parser.error("用户不存在或已停用。")
        device = pair[0]
        cancel_queued(db, args.user_id, "phone", device)
        key = "an_phone_" + secrets.token_urlsafe(32)
        db.execute("UPDATE an_devices SET token_hash=? WHERE id=?", (digest(key), device))
        db.execute("DELETE FROM an_codes WHERE uid=?", (args.user_id,))
        db.execute(
            """DELETE FROM guest_subs WHERE uid=? AND endpoint IN
               (SELECT endpoint FROM an_endpoints WHERE uid=? AND device=?)""",
            (args.user_id, args.user_id, device),
        )
    print("访客主手机令牌已更新。其他已配对设备不变，请在私人终端保存新令牌。")
    print("phone =", key)


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["init", "rotate-agent", "rotate-phone", "users"])
    p.add_argument("--user-id", help="仅用于重置指定访客主手机的令牌。")
    p.add_argument("--email", help="用于 Web Push 的联系邮箱。不填则只使用网页收件箱。")
    args = p.parse_args()
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    if HOME.stat().st_mode & 0o077:
        p.error("请使用单独的 700 目录")
    if args.action == "users" or args.user_id is not None:
        load()
        return _manage_guest(p, args)
    if args.action == "init":
        if CONFIG.exists() or PEM.exists() or DB.exists():
            p.error("已初始化或有旧数据，不能覆盖")
        cfg = {"email": args.email, "vapid_key": None}
        if args.email:
            if not re.fullmatch(r"[^\s@:]+@[^\s@:]+\.[^\s@:]+", args.email):
                p.error("请输入有效的联系邮箱")
            key = ec.generate_private_key(ec.SECP256R1())
            PEM.write_bytes(
                key.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())
            )
            point = key.public_key().public_bytes(
                ser.Encoding.X962, ser.PublicFormat.UncompressedPoint
            )
            cfg["vapid_key"] = base64.urlsafe_b64encode(point).decode().rstrip("=")
        roles = ["agent", "phone"]
    else:
        cfg = load()
        roles = [args.action.split("-")[1]]
        if DB.exists():
            with closing(sqlite3.connect(DB)) as db, db:
                cancel_queued(db, "owner", roles[0], "owner")
                if roles == ["phone"]:
                    if db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='an_endpoints'"
                    ).fetchone():
                        db.execute("DELETE FROM an_codes WHERE uid='owner'")
                        db.execute("""DELETE FROM subs WHERE endpoint NOT IN
                            (SELECT endpoint FROM an_endpoints WHERE uid='owner' AND device!='owner')""")
                    else:
                        db.execute("DELETE FROM subs")
    issued = {}
    for role in roles:
        issued[role] = f"an_{role}_" + secrets.token_urlsafe(32)
        cfg[role] = digest(issued[role])
    tmp = HOME / ("settings-" + secrets.token_hex(8))
    tmp.write_text(json.dumps(cfg), encoding="utf8")
    tmp.replace(CONFIG)
    print("请在私人终端保存以下密钥。每把只显示一次，请勿截图或发到聊天。")
    for role, key in issued.items():
        print(role + " = " + key)


if __name__ == "__main__":
    main()

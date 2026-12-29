"""Local-only key management. Use the service account and stop the server before rotation."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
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


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["init", "rotate-agent", "rotate-phone"])
    p.add_argument("--email", help="用于 Web Push 的联系邮箱。不填则只使用网页收件箱。")
    args = p.parse_args()
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    if HOME.stat().st_mode & 0o077:
        p.error("请使用单独的 700 目录")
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
        if roles == ["phone"] and DB.exists():
            with sqlite3.connect(DB) as db:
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

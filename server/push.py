"""Web Push with generic defaults and opt-in short previews. Never forward to arbitrary destinations."""

import base64
import json
import re

import requests
from admin import PEM
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

ALLOWED = re.compile(
    r"https://(?:(?:[a-z0-9-]+\.)+push\.apple\.com|fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com)"
    r"/[a-zA-Z0-9%_.:/?&=+~-]+"
)


def decode(text):
    if not re.fullmatch("[A-Za-z0-9_-]+={0,2}", text):
        raise ValueError("invalid key")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def valid(sub):
    try:
        if not ALLOWED.fullmatch(sub["endpoint"]):
            return False
        keys = sub["keys"]
        key = decode(keys["p256dh"])
        if len(key) != 65 or len(decode(keys["auth"])) != 16:
            return False
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), key)
        return True
    except (ValueError, KeyError, TypeError):
        return False


class DirectSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


def deliver(sub, email, kind, mid, ttl=300, preview=None):
    if not email or not valid(sub):
        return 400
    msg = {
        "ask": "有问题待回复",
        "notify": "有一条新通知",
        "test": "测试通知已送达",
        "stop": "Codex 已结束一轮处理",
        "permission": "Codex 有权限请求，请到终端查看",
        "progress": "有新的进度更新",
        "error": "有一项异常需要关注",
    }[kind]
    data = json.dumps({"title": "AgentNote", "body": preview or msg, "id": mid})
    try:
        with DirectSession() as session:
            session.trust_env = False
            response = webpush(
                subscription_info=sub,
                data=data,
                vapid_private_key=str(PEM),
                vapid_claims={"sub": "mailto:" + email},
                timeout=5,
                requests_session=session,
                ttl=ttl,
                headers={"Urgency": "high"},
            )
        return response.status_code
    except WebPushException as exc:
        return getattr(exc.response, "status_code", 502)
    except Exception:
        # Do not log endpoint URLs, tokens, payloads or push service responses.
        return 502

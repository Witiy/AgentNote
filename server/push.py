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


# Only summarize public replies. Never use a prompt, command or progress event.
PRIVATE = re.compile(
    r"anp_|an_(?:agent|phone|pair|invite)_|sk-[a-z0-9_-]{12,}|PRIVATE KEY|Bearer\s+"
    r"|(?:password|token|api[_ -]?key|secret|密码|验证码|令牌)\s*[:=：]|\b\d{6}\b",
    re.I,
)
TEMPLATE = re.compile(
    r"^(?:好的|收到|(?:已|已经)?完成了?|处理完成|任务已完成|已处理|本轮已结束|Codex 回合结束|"
    r"done|completed|here(?:'s| is) the result|结果如下|以下是结果|总结|结论|结果|摘要)[！!。.:：，,\s]*$",
    re.I,
)
ATTENTION = re.compile(
    r"失败|报错|错误|受阻|未通过|无法|不足|超时|请确认|需要你|待确认|请提供|请核对|下一步|"
    r"\b(?:failed|error|blocked|please confirm|timed out)\b",
    re.I,
)
RESULT = re.compile(
    r"结论|结果|原因|修复|发现|通过|生成|保存|完成|共计|成功|剩余|"
    r"\b(?:result|fixed|passed|saved|found|generated)\b",
    re.I,
)


def brief(text, limit):
    clean = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def summary(text, limit=180):
    """Rank short excerpts, retaining genuine numbers and negations verbatim."""
    candidates = []
    fence = None
    for raw in text[:12000].splitlines():
        line = raw.strip()
        if line.startswith(("```", "~~~")):
            if not fence or line.startswith(fence):
                fence = None if fence else line[:3]
            continue
        if fence or not line or line.startswith((">", "$ ", "|", "![")):
            continue
        if PRIVATE.search(line):
            continue
        heading = line.startswith("#")
        line = re.sub(r"^(?:#+|[-+*]|\d+[.)、])\s+", "", line)
        line = re.sub(r"\[([^\]\n]{1,150})\]\([^)]*\)", r"\1", line)
        line = re.sub(r"(?:https?://|sandbox:|(?:^|\s)/)\S+", " ", line)
        line = line.replace("**", "").replace("`", "").strip(" #")
        line = re.sub(r"^(?:任务已完成|已完成|处理完成|好的|Done)[，,:：]\s*", "", line, flags=re.I)
        for part in re.split(r"(?<=[。！？!?])|(?<=\.)\s+", line):
            part = brief(part, limit)
            if not part or TEMPLATE.fullmatch(part) or PRIVATE.search(part):
                continue
            score = 5 if ATTENTION.search(part) else 2 if RESULT.search(part) else 0
            score += 2 * bool(re.search(r"\d", part)) - 2 * heading
            candidates.append((score, part))
    if not candidates:
        return ""
    ranked = sorted(candidates, key=lambda entry: -entry[0])
    best = ranked[0][1]
    for score, extra in ranked[1:]:
        if score <= 0:
            break
        if extra not in best and best not in extra and len(best) + len(extra) + 3 <= limit:
            return best.rstrip("。") + " · " + extra
    return best


def preview_for(mode, kind, project, title, body, sync):
    if mode == "generic" or kind == "permission" or PRIVATE.search(title):
        return None
    title = brief(title, 80)
    if mode != "summary" or not sync:
        return title
    detail = summary(body, 120)
    if kind == "stop" and project and not PRIVATE.search(project):
        return (brief(project, 30), detail or "有新回复，点开查看对话")
    return title + (" · " + detail if detail and detail != title else "")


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
        "stop": "Codex 有新回复，点开查看结果",
        "permission": "Codex 有权限请求，请到终端查看",
        "progress": "有新的进度更新",
        "error": "有一项异常需要关注",
    }[kind]
    title, body = preview if isinstance(preview, tuple) else ("AgentNote", preview or msg)
    data = json.dumps({"title": title, "body": body, "id": mid}, ensure_ascii=False)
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

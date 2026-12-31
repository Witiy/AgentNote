"""Web Push with generic defaults and opt-in short previews. Never forward to arbitrary destinations."""

import base64
import json
import re
import time
from email.utils import parsedate_to_datetime

import requests
from admin import PEM
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

ALLOWED = re.compile(
    r"https://(?:(?:[a-z0-9-]+\.)+push\.apple\.com|fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com"
    r"|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.notify\.windows\.com)"
    r"/[a-zA-Z0-9%_.:/?&=+~-]+"
)


# Only summarize public replies. Never use a prompt, command or progress event.
PRIVATE = re.compile(
    r"anf_|anp_|an_(?:agent|phone|pair|invite)_|sk-[a-z0-9_-]{12,}|PRIVATE KEY|Bearer\s+"
    r"|(?:password|token|api[_ -]?key|secret|密码|验证码|令牌)\s*[:=：]|\b\d{6}\b",
    re.I,
)
TEMPLATE = re.compile(
    r"^(?:好的|收到|(?:已|已经)?完成了?|处理完成|任务已完成|已处理|本轮已结束|Codex 回合结束|"
    r"ok|done|completed|here(?:'s| is) the result|结果如下|以下是结果|总结|结论|结果|摘要)[！!。.:：，,\s]*$",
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


def unsafe_preview(text):
    return PRIVATE.search(text) or re.search(r"(?:https?://|sandbox:|(?:^|\s)/)\S+|```|~~~", text)


def brief(text, limit):
    clean = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


# Match standalone section titles and inline labels, never a mention in prose.
SUMMARY_LABEL = re.compile(
    r"^(?:(?:[一二三四五六七八九十]+|\d+)[、.)]\s*)?"
    r"(?:核心结论|最终结论|主要结论|结论|最终结果|本轮总结|总结|小结|摘要|一句话总结|"
    r"一句话结论|简短结论|简要总结|核心结果|简而言之|综上所述|总的来说|TL\s*;?\s*DR|(?:final |executive )?summary|"
    r"conclusions?|final results?|bottom line|in summary)(?:\s*[:：，,]\s*|$)",
    re.I,
)
FINAL = re.compile(
    r"^(?:最终(?!目标)|最后[，,]|目前已|现已|重试后|再次尝试后|finally\b|after retry\b|on retry\b)",
    re.I,
)


def excerpts(text, limit):
    """Yield (section, sentence) from the synced final reply, in document order."""
    fence = None
    section = 0
    for index, raw in enumerate(text.splitlines(), 1):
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
        line = line.replace("**", "").replace("__", "").replace("`", "").strip(" #")
        label = SUMMARY_LABEL.match(line)
        if label:
            section = index
            line = line[label.end() :]
        elif heading:
            section = 0
            continue
        elif re.match(r"^(?:下一步|后续建议|next steps?)\s*(?:[:：]|$)", line, re.I):
            section = 0
        line = re.sub(r"^(?:任务已完成|已完成|处理完成|好的|Done)[，,:：]\s*", "", line, flags=re.I)
        for part in re.split(r"(?<=[。！？!?])|(?<=\.)\s+", line):
            part = brief(part, limit)
            if part and not TEMPLATE.fullmatch(part) and not PRIVATE.search(part):
                yield section, part


def compact(sentences, limit):
    return brief(re.sub(r"(?<=[。！？]) ", "", " ".join(sentences)), limit)


def summary(text, limit=120):
    """Prefer the last explicit conclusion over earlier process and retry details."""
    selected = []
    section = 0
    for current, part in excerpts(text, limit):
        if current > section:
            selected.clear()
            section = current
        if current == section:
            selected.append(part)
    if not selected:
        return ""
    if not section:
        for i in range(len(selected) - 1, -1, -1):
            if FINAL.search(selected[i]):
                return compact(selected[i:], limit)
    # Prefer a short opening answer before structured supporting material.
    # A later explicit conclusion or final state always takes precedence.
    if not section and len(selected) > 1 and len(text) > limit:
        lead = re.split(r"\n(?:\s*\n|#{1,6}\s)", text.strip(), maxsplit=1)
        if (
            len(lead) == 2
            and len(lead[0]) <= limit
            and not lead[0].startswith(("#", "|", ">", "```", "~~~"))
        ):
            opening = [part for _, part in excerpts(lead[0], limit)]
            if opening and not opening[-1].endswith(("：", ":")):
                selected = opening
    # Short answers and authored conclusions retain their order. For unstructured
    # long replies, fall back to actionable lines, results and numbers.
    if not section and sum(map(len, selected)) + len(selected) - 1 > limit:

        def score(part):
            weight = 5 if ATTENTION.search(part) else 2 if RESULT.search(part) else 0
            return weight + 2 * bool(re.search(r"\d", part))

        selected.sort(key=score, reverse=True)
        best = selected[0]
        for extra in selected[1:]:
            if not score(extra):
                break
            if extra not in best and best not in extra and len(best) + len(extra) + 3 <= limit:
                return best.rstrip("。") + " · " + extra
        return best
    return compact(selected, limit)


def preview_for(mode, kind, project, title, body, sync, notice_title=None):
    if mode == "generic" or kind == "permission" or PRIVATE.search(title):
        return None
    title = brief(title, 80)
    if mode != "summary" or not sync:
        return title
    if kind == "stop" and notice_title:
        if PRIVATE.search(notice_title):
            return None
        # Ingestion already picked the summary. Never re-rank or reorder it for push.
        detail = "" if unsafe_preview(body) else brief(body, 120)
        return notice_title, detail or "有新回复，点开查看对话"
    detail = summary(body, 120)
    if kind == "stop" and project and not PRIVATE.search(project):
        return (brief(project, 30), detail or "有新回复，点开查看对话")
    return title + (" · " + detail if detail and detail != title else "")


def decode(text):
    if not re.fullmatch("[A-Za-z0-9_-]+={0,2}", text):
        raise ValueError("invalid key")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def provider(endpoint):
    host = endpoint.split("/", 3)[2] if endpoint.startswith("https://") else ""
    if host.endswith(".notify.windows.com"):
        return "Microsoft WNS"
    if host.endswith(".push.apple.com"):
        return "Apple"
    if host == "fcm.googleapis.com":
        return "Google FCM"
    if host == "updates.push.services.mozilla.com":
        return "Mozilla"
    return "Web Push"


def delivery_status(code):
    if not code:
        return "unknown"
    if code in (200, 201, 202):
        return "accepted"
    if code in (401, 403):
        return "auth"
    if code == 429:
        return "limited"
    return "failed"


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


def submission(response):
    """Honor both HTTP forms of Retry-After without persisting response text."""
    code = getattr(response, "status_code", 502)
    value = getattr(response, "headers", {}).get("Retry-After")
    if code in (429, 503) and isinstance(value, str):
        try:
            value = value.strip()
            delay = (
                int(value)
                if value.isdigit()
                else int(parsedate_to_datetime(value).timestamp() - time.time()) + 1
            )
            return code, min(86400, max(0, delay))
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    return code


def deliver(sub, email, kind, mid, ttl=300, preview=None):
    if not email or not valid(sub):
        return 400
    msg = {
        "ask": "有问题待回复",
        "notify": "有一条新通知",
        "test": "测试通知已送达",
        "stop": "Codex 有新回复，点开查看结果",
        "permission": "Codex 有权限申请，点开核对",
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
        return submission(response)
    except WebPushException as exc:
        return submission(exc.response)
    except Exception:
        # Do not log endpoint URLs, tokens, payloads or push service responses.
        return 502

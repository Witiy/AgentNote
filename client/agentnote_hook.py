"""Forward generic events or the final answer for a locally authorized project only."""

import hashlib
import hmac
import json
import signal
import sys
import time
from pathlib import Path
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentnote_common import (
    AgentNoteError,
    api,
    canonical_id,
    configuration,
    grant,
    keep_alive,
    mobile_db,
    permission_mode,
    remember_turn,
    session_key,
)

LIMIT = 1024 * 1024
MESSAGES = {
    "Stop": ("stop", "Codex 回合结束", "本轮已结束，详情请查看原 Codex 会话。"),
    "PermissionRequest": (
        "permission",
        "Codex 请求权限",
        "请在原 Codex 终端核对并处理。手机提醒不会批准或拒绝请求。",
    ),
}


def event_id(event, token, source):
    # A turn can contain multiple permission requests. When no call id is
    # available prefer independent ids to losing a second request.
    name = event["hook_event_name"]
    ids = [name, source, event.get("session_id"), event.get("turn_id")]
    if name == "PermissionRequest":
        ids.append(event.get("tool_use_id") or event.get("call_id") or event.get("request_id"))
    if not all(isinstance(x, str) and 0 < len(x) <= 512 for x in ids):
        return str(uuid4())
    material = b"agentnote:hook:v02\0" + json.dumps(ids).encode("ascii")
    digest = hmac.digest(token.encode("ascii"), material, "sha256")
    return str(UUID(bytes=digest[:16], version=4))


def post(cfg, payload):
    url, token, _ = cfg
    code, data = api(url, "/api/messages", token, payload)
    if code != 200:
        raise AgentNoteError(f"AgentNote 请求失败，HTTP {code}。")
    return data


def content_policy(cfg, project, *, job_id=None):
    request = {"action": "policy", "project": project["project"]}
    inherited = permission_mode(project) == "inherit"
    if inherited and job_id:
        request["job_id"] = job_id
    result = post(cfg, request)
    sync = result.get("sync") is True
    compatible = not inherited or (
        result.get("supports_inherit") is True and (not job_id or result.get("job_valid") is True)
    )
    return sync, sync and bool(project["reply"]) and result.get("reply") is True and compatible


def attach_text(cfg, data, text, deadline=None):
    # The old IP gateway enforces a 32 KiB request limit, including JSON escaping.
    text = text.strip()
    data["body"] = text if len(text) <= 180 else text[:179] + "…"
    data["truncated"] = len(text) > 120000
    full = text[:120000]
    if len(json.dumps({**data, "full_text": full}, ensure_ascii=False).encode()) <= 32768:
        data["full_text"] = full
        return
    for i, start in enumerate(range(0, len(full), 5000)):
        # Keep enough time to publish the completed prefix before the old Hook times out.
        if deadline is not None and time.monotonic() >= deadline:
            data["truncated"] = True
            if i:
                data["chunks"] = i
            else:
                data["full_text"] = full[:5000]
            return
        # Even pathological control characters (six escaped bytes each) fit.
        chunk = dict(
            action="chunk",
            id=data["id"],
            project=data["project"],
            index=i,
            text=full[start : start + 5000],
        )
        if post(cfg, chunk).get("ok") is not True:
            raise AgentNoteError("未确认长文分段上传。")
    data["chunks"] = i + 1


def notify(cfg, payload):
    data = post(cfg, payload)
    if data.get("id") != payload["id"]:
        raise AgentNoteError("未确认送达。")
    delivery = data.get("delivery")
    if (data.get("status") == "notice" and delivery in ("push", "silent")) or (
        data.get("status") == "suppressed" and delivery in ("off", "duplicate")
    ):
        return delivery
    raise AgentNoteError("未识别的消息回执。")


def send_turn(cfg, project, thread, turn, mid, text, job_id=None):
    with keep_alive(cfg[0]):
        return _send_turn(cfg, project, thread, turn, mid, text, job_id)


def _send_turn(cfg, project, thread, turn, mid, text, job_id):
    cutoff = None if job_id else time.monotonic() + 3.5
    sync, reply = content_policy(cfg, project)
    category, title, body = MESSAGES["Stop"]
    session = session_key(project["scope"], thread)
    payload = dict(
        id=mid,
        kind="notify",
        category=category,
        title=title,
        body=body,
        source=cfg[2],
        project=project["project"],
        session=session,
        can_reply=False,
    )
    if job_id:
        payload["job_id"] = job_id
    if sync and isinstance(text, str) and text.strip():
        payload["can_reply"] = reply
        if reply and permission_mode(project) == "inherit":
            payload["permission_mode"] = "inherit"
            payload["key_id"] = hashlib.sha256(project["project_key"].encode()).hexdigest()[:24]
        attach_text(cfg, payload, text, cutoff)
    # Recheck both credentials and the exact grant before making this message replyable.
    active = grant(cfg, project["cwd"])
    if configuration() != cfg or active is None or active["scope"] != project["scope"]:
        raise AgentNoteError("项目授权或账户发生变化。")
    # Invalidate the previous association even if the most recent turn was not shared.
    delivery = notify(cfg, payload)
    remember_turn(
        project,
        mid,
        thread,
        turn,
        replyable=payload["can_reply"] and delivery in ("push", "silent"),
    )
    return delivery


def deliver(event, expected, testing=False):
    if (
        expected not in MESSAGES
        or event.get("hook_event_name") != expected
        or event.get("stop_hook_active")
        or event.get("agent_id")
        or event.get("agent_type")
        or event.get("parent_thread_id")
        or event.get("is_subagent")
    ):
        return
    if expected == "PermissionRequest":
        tool = event.get("tool_name")
        if not isinstance(tool, str) or not tool or tool.lower().startswith("mcp__agentnote__"):
            return
    cfg = configuration()
    _, token, source = cfg
    category, title, body = MESSAGES[expected]
    if testing:
        title, body = "测试 · " + title, "模拟事件，仅用于检查手机通知设置，没有实际审批请求。"
    mid = event_id(event, token, source)
    project = None if testing else grant(cfg, event.get("cwd"))
    extra = {}
    if project is not None:
        thread, turn = event.get("session_id"), event.get("turn_id")
        extra["project"] = project["project"]
        if canonical_id(thread) and canonical_id(turn):
            session = session_key(project["scope"], thread)
            if expected == "Stop":
                # The daemon shares the user's Stop hooks. Mobile turns are published
                # by the bridge once only, with their job receipt.
                with mobile_db() as db:
                    if db.execute(
                        "SELECT 1 FROM runs WHERE session=? AND turn=?", (session, turn)
                    ).fetchone():
                        return
                return send_turn(
                    cfg, project, thread, turn, mid, event.get("last_assistant_message")
                )
            extra["session"] = session
    return notify(
        cfg,
        dict(
            id=mid,
            kind="notify",
            category=category,
            source=source,
            title=title,
            body=body,
            options=[],
            ttl_seconds=3600,
            **extra,
        ),
    )


def deadline(*_):
    raise TimeoutError


def main():
    try:
        signal.signal(signal.SIGALRM, deadline)
        signal.alarm(6)
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) <= LIMIT and len(sys.argv) == 2:
            deliver(json.loads(raw), sys.argv[1])
    except Exception:
        pass
    finally:
        signal.alarm(0)
    # {} is neutral for both Codex events, regardless of network or input.
    print("{}")


if __name__ == "__main__":
    main()

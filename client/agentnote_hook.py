"""AgentNote hooks never issue Codex decisions or forward transcript data."""

import hmac
import json
import signal
import sys
from pathlib import Path
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentnote_common import AgentNoteError, api, configuration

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
    url, token, source = configuration()
    category, title, body = MESSAGES[expected]
    if testing:
        title, body = "测试 · " + title, "模拟事件，仅用于检查手机通知设置，没有实际审批请求。"
    mid = event_id(event, token, source)
    code, data = api(
        url,
        "/api/messages",
        token,
        {
            "id": mid,
            "kind": "notify",
            "category": category,
            "source": source,
            "title": title,
            "body": body,
            "options": [],
            "ttl_seconds": 3600,
        },
    )
    if data.get("id") != mid:
        raise AgentNoteError(f"未确认送达，HTTP {code}")
    delivery = data.get("delivery")
    if (data.get("status") == "notice" and delivery in ("push", "silent")) or (
        data.get("status") == "suppressed" and delivery in ("off", "duplicate")
    ):
        return delivery
    raise ValueError


def deadline(*_):
    raise TimeoutError


def main():
    try:
        signal.signal(signal.SIGALRM, deadline)
        signal.alarm(5)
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

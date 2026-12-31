"""Forward only the events and text explicitly permitted by the local project grant."""

import hashlib
import hmac
import http.client
import json
import os
import re
import signal
import sqlite3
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
    management_row,
    mobile_db,
    permission_mode,
    profile_id,
    project_row,
    register_progress,
    remember_turn,
    session_key,
)

LIMIT = 1024 * 1024
PROMPT_EVENTS = ("UserPromptSubmit", "Interrupt")
PROMPT_LIMIT = 4000
# Skip the entire prompt if it contains an AgentNote credential or a recognizable
# API key. Pattern matching does not make arbitrary prompts safe to share.
PRIVATE_VALUE = re.compile(
    r"(?:anf_[0-9a-f]{96}|anp_[a-z0-9_-]{24}|an_(?:agent|phone|pair|invite)_[a-z0-9_-]{22,}"
    r"|sk-[a-z0-9_-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|Bearer\s+\S{12,})",
    re.I,
)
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


class TransientFailure(AgentNoteError):
    """A transport error for which resending a notification is safe."""


TRANSIENT = (OSError, http.client.HTTPException, TransientFailure)


def check_status(code):
    if code != 200:
        error = TransientFailure if code in (408, 429) or 500 <= code < 600 else AgentNoteError
        raise error(f"AgentNote 请求失败，HTTP {code}。")


def reserve_notice(cfg, mid, project, thread=None, turn=None):
    # Reserve BEFORE the network call. A newer Stop can invalidate this
    # reservation, even if the earlier Hook times out later. No prompt,
    # credential, raw event, approval or phone job is ever queued.
    profile = profile_id(cfg)
    scope = project["scope"] if project else None
    session = session_key(scope, thread) if thread else None
    with mobile_db(create=not project) as db:
        db.execute("BEGIN IMMEDIATE")
        if session:
            if db.execute(
                "SELECT 1 FROM delivered_turns WHERE session=? AND mid=?", (session, mid)
            ).fetchone():
                return False
            db.execute("DELETE FROM notice_outbox WHERE session=? AND mid!=?", (session, mid))
        db.execute(
            """INSERT OR IGNORE INTO notice_outbox(profile,mid,scope,session,thread,turn,stamp)
            VALUES(?,?,?,?,?,?,?)""",
            (profile, mid, scope, session, thread, turn, int(time.time())),
        )
        db.execute("""DELETE FROM notice_outbox WHERE rowid IN (
            SELECT rowid FROM notice_outbox ORDER BY rowid DESC LIMIT -1 OFFSET 16)""")
    return True


def forget_notice(profile, mid):
    with mobile_db() as db:
        db.execute("DELETE FROM notice_outbox WHERE profile=? AND mid=?", (profile, mid))


def ordinary_stop(cfg, mid, project, callback, thread=None, turn=None, text=None):
    # Keep the ordinary delivery available if its optional cache is busy.
    try:
        reserved = reserve_notice(cfg, mid, project, thread, turn)
    except sqlite3.Error:
        reserved = False
    try:
        result = callback()
    except TRANSIENT:
        if reserved:
            # One extra character preserves the truncated flag on an oversized answer.
            answer = text.strip()[:120001] if thread and isinstance(text, str) else None
            if answer and PRIVATE_VALUE.search(answer):
                answer = None
            with mobile_db() as db:
                db.execute(
                    """UPDATE notice_outbox SET answer=coalesce(answer,?),retry_at=?
                    WHERE profile=? AND mid=?""",
                    (answer, int(time.time()), profile_id(cfg), mid),
                )
        raise
    except Exception:
        if reserved:
            forget_notice(profile_id(cfg), mid)
        raise
    if reserved:
        forget_notice(profile_id(cfg), mid)
    return result


def active_notice(cfg, mid):
    with mobile_db() as db:
        return (
            db.execute(
                "SELECT 1 FROM notice_outbox WHERE profile=? AND mid=? AND retry_at IS NOT NULL",
                (profile_id(cfg), mid),
            ).fetchone()
            is not None
        )


def retry_notice(cfg):
    """Claim one failed desktop Stop. Rebuild only a notification, never an action."""
    now = int(time.time())
    profile = profile_id(cfg)
    with mobile_db() as db:
        if db is None:
            return
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT n.*,p.cwd FROM notice_outbox n LEFT JOIN projects p USING(scope)
            WHERE n.profile=? AND n.retry_at<=? ORDER BY n.retry_at LIMIT 1""",
            (profile, now),
        ).fetchone()
        if not row:
            return
        mid = row["mid"]
        db.execute(
            """UPDATE notice_outbox SET retry_at=?,attempts=attempts+1
            WHERE profile=? AND mid=?""",
            (now + min(120, 30 << min(2, row["attempts"])), profile, mid),
        )
    try:
        project = grant(cfg, row["cwd"]) if row["scope"] else None
        if configuration() != cfg or (
            row["scope"] and (not project or project["scope"] != row["scope"])
        ):
            forget_notice(profile, mid)
            return
        if row["thread"]:
            with keep_alive(cfg[0]):
                _send_turn(
                    cfg, project, row["thread"], row["turn"], mid, row["answer"], None, retry=True
                )
        else:
            category, title, body = MESSAGES["Stop"]
            notify(
                cfg,
                dict(
                    id=mid,
                    kind="notify",
                    category=category,
                    source=cfg[2],
                    title=title,
                    body=body,
                    options=[],
                    ttl_seconds=3600,
                    **({"project": project["project"]} if project else {}),
                ),
            )
    except TRANSIENT:
        return
    except (AgentNoteError, ValueError):
        # Rejected credentials, stale IDs or malformed responses are terminal.
        pass
    forget_notice(profile, mid)


def post(cfg, payload):
    url, token, _ = cfg
    code, data = api(url, "/api/messages", token, payload)
    check_status(code)
    return data


def content_policy(cfg, project, *, job_id=None):
    request = {"action": "policy", "project": project["project"]}
    if job_id:
        request.update(source=cfg[2], job_id=job_id)
    result = post(cfg, request)
    return allowed(project, result, job_id)


def allowed(project, result, job_id=None):
    sync = result.get("sync") is True
    compatible = (
        permission_mode(project) != "inherit" or result.get("supports_inherit") is True
    ) and (not job_id or result.get("job_valid") is True)
    return sync, sync and bool(project["reply"]) and result.get("reply") is True and compatible


def desktop_policy(cfg, project):
    request = dict(action="policy", project=project["project"])
    code, policy = api(cfg[0], "/api/messages", cfg[1], dict(request, source=cfg[2]))
    if code == 422:
        # v0.4/v0.5 reject extra fields. Never send prompts to those servers.
        return {**post(cfg, request), "supports_prompts": False}
    check_status(code)
    return policy


# PermissionRequest can authorize a live operation. Only the separately
# installed synchronous Hook may respond. The ordinary Hook stays neutral.
APPROVAL_PRIVATE = re.compile(
    r"(?:\b(?:[a-z0-9_]+[_-])?(?:password|passwd|passphrase|secret|token|api[_-]?key|"
    r"access[_-]?key|private[_-]?key|authorization|cookie|credentials?)\b"
    r"|\b(?:gh[pousr]_|github_pat_|xox[baprs]-|AKIA)[a-z0-9_-]{10,}"
    r"|://[^\s/]+@|(?:^|[\s/])\.env\b|(?:^|\s)(?:--user[=\s]|-u)\s*\S+:\S+"
    r"|\b(?:mysql(?:dump)?|mariadb|sshpass|docker\s+login)\b[^\n]*\s-p"
    r"|\b(?:AWS_SECRET_ACCESS_KEY|PGPASSWORD|DATABASE_URL|CLIENT_SECRET)\b)",
    re.I,
)


def approval_details(event):
    tool = event.get("tool_name")
    data = event.get("tool_input")
    if (
        tool not in ("Bash", "apply_patch")
        or not canonical_id(event.get("session_id"))
        or not canonical_id(event.get("turn_id"))
        or not isinstance(data, dict)
        or data.keys() - {"command", "description", "sandbox_permissions"}
        or event.get("permission_mode", "default") not in ("default", "acceptEdits")
        or any(
            k in event for k in ("network", "network_approval_context", "additional_permissions")
        )
    ):
        return
    command = data.get("command")
    reason = data.get("description")
    if reason is None:
        reason = ""
    if not isinstance(command, str) or not isinstance(reason, str):
        return
    # Managed network approvals can be reported as Bash with the *original*
    # command and a network-access description. They belong in the terminal.
    if any(re.match(r"\s*network[-_ ]access\b", text, re.I) for text in (command, reason)):
        return
    if "sandbox_permissions" in data:
        if tool != "Bash" or data["sandbox_permissions"] != "require_escalated":
            return
        reason = "请求在沙箱外运行。" + reason
    if not command.strip() or len(command) > 6000 or len(reason) > 500:
        return
    for text in (command, reason):
        if (
            any(not ch.isprintable() and ch not in "\n\t" for ch in text)
            or PRIVATE_VALUE.search(text)
            or APPROVAL_PRIVATE.search(text)
        ):
            return
    return tool, command, reason


def approval_grant(cfg, cwd):
    if not isinstance(cwd, str) or not Path(cwd).is_absolute() or configuration() != cfg:
        return
    with mobile_db() as db:
        if db is None:
            return
        row = management_row(db, profile_id(cfg), str(Path(cwd).resolve(strict=True)))
        if (
            row
            and row["approval_epoch"]
            and row["reply"]
            and permission_mode(row) == "inherit"
            and re.fullmatch(r"anp_[a-zA-Z0-9_-]{24}", row["project_key"])
        ):
            return row


def approval_enabled(cfg, project, *, native=False):
    policy = desktop_policy(cfg, project)
    return (
        policy.get("supports_approvals") is True
        and (not native or policy.get("supports_native_approvals") is True)
        and allowed(project, policy)[1]
    )


def approval_decision(request, reply, key):
    decision = reply.get("decision")
    proof = reply.get("proof")
    if (
        reply.get("state") != "decided"
        or (
            decision not in ("allow", "deny")
            and not (decision == "prefix" and request.get("live") and request.get("prefix"))
        )
        or not isinstance(proof, str)
        or not re.fullmatch("[0-9a-f]{64}", proof)
    ):
        return
    values = [request[k] for k in ("id", "session", "project", "tool", "command", "reason")]
    prefix = ["agentnote.approval.v1"]
    if request.get("live"):
        prefix = ["agentnote.approval.v2", request["reject"]]
        if request.get("prefix"):
            prefix.append(request["prefix"])
    data = json.dumps(
        [*prefix, *values, decision], ensure_ascii=False, separators=(",", ":")
    ).encode()
    if hmac.compare_digest(hmac.digest(key, data, "sha256").hex(), proof):
        return decision


def listener_node():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    return hashlib.sha256(os.fsencode(os.uname().nodename) + b"\0" + os.fsencode(home)).hexdigest()


def signal_native(cfg, event):
    # Do not block the terminal with a parallel synchronous decision when
    # a live local bridge can observe the actual native request.
    thread, turn = event.get("session_id"), event.get("turn_id")
    if not canonical_id(thread) or not canonical_id(turn):
        return False
    project = grant(cfg, event.get("cwd"))
    if not project:
        return False
    now, node = int(time.time()), listener_node()
    with mobile_db() as db:
        if not db.execute(
            "SELECT 1 FROM approval_listeners WHERE profile=? AND node=? AND stamp BETWEEN ? AND ?",
            (profile_id(cfg), node, now - 18, now + 1),
        ).fetchone():
            return False
        db.execute(
            "INSERT OR REPLACE INTO approval_signals VALUES(?,?,?,?,?)",
            (project["scope"], node, thread, turn, now),
        )
    return True


def mobile_approval(event):
    if (
        event.get("hook_event_name") != "PermissionRequest"
        or event.get("stop_hook_active")
        or event.get("agent_id")
        or event.get("agent_type")
        or event.get("parent_thread_id")
        or event.get("is_subagent")
    ):
        return {}
    limit = time.monotonic() + 120
    cfg = configuration()
    cwd = event.get("cwd")
    if signal_native(cfg, event):
        return {}
    details = approval_details(event)
    project = approval_grant(cfg, cwd) if details else None
    if not project or not approval_enabled(cfg, project):
        # Preserve the old generic notification without uploading any tool input.
        deliver(event, "PermissionRequest")
        return {}
    tool, command, reason = details
    key = project["project_key"].encode()
    ticket = dict(id=str(uuid4()), source=cfg[2])
    request = dict(
        action="approval_request",
        **ticket,
        project=project["project"],
        session=session_key(project["scope"], event["session_id"]),
        key_id=hashlib.sha256(key).hexdigest()[:24],
        tool=tool,
        command=command,
        reason=reason,
    )
    if approval_grant(cfg, cwd) != project:
        return {}
    handled = False
    try:
        sent = post(cfg, request)
        expires = sent.get("expires_at")
        if sent.get("ok") is not True or sent.get("state") != "waiting" or type(expires) is not int:
            return {}

        def active():
            return (
                approval_grant(cfg, cwd) == project
                and time.monotonic() < limit
                and time.time() < expires
            )

        while active():
            time.sleep(2.5)
            if time.monotonic() >= limit or time.time() >= expires:
                break
            answer = post(cfg, dict(action="approval_poll", **ticket))
            if answer.get("state") == "waiting":
                continue
            decision = approval_decision(request, answer, key)
            if not decision or not active() or not approval_enabled(cfg, project) or not active():
                break
            # Require a single, confirmed consume. A lost response, expired
            # request or changed authorization leaves the decision to Codex.
            ack = post(cfg, dict(action="approval_close", **ticket, handled=True))
            handled = ack.get("ok") is True
            if handled and active():
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PermissionRequest",
                        "decision": {"behavior": decision},
                    }
                }
            break
    finally:
        if not handled and time.monotonic() < limit + 4:
            post(cfg, dict(action="approval_close", **ticket, handled=False))
    return {}


def finish_prompt(project, session, turn):
    """Consume at most once. A marker rejects late asynchronous submit events."""
    epoch = project["epoch"]
    if not epoch:
        return
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM prompt_grants WHERE epoch=?", (epoch,)).fetchone():
            return
        key = (epoch, session, turn)
        saved = db.execute(
            """SELECT prompt,truncated FROM prompt_turns WHERE epoch=? AND session=? AND turn=?
               AND prompt IS NOT NULL AND stamp>?""",
            (*key, int(time.time()) - 3600),
        ).fetchone()
        db.execute(
            "INSERT OR REPLACE INTO prompt_turns VALUES(?,?,?,?,NULL,NULL)",
            (*key, int(time.time())),
        )
        return saved


def clear_observation(session, turn):
    with mobile_db() as db:
        db.execute(
            """DELETE FROM progress_runs WHERE session=? AND kind='desktop'
               AND id IN (SELECT mid FROM desktop_runs WHERE session=? AND turn=?)""",
            (session, session, turn),
        )
        db.execute("DELETE FROM desktop_runs WHERE session=? AND turn=?", (session, turn))


def activity(cfg, project, event):
    # Submission and Stop share a message id, never a raw Codex identifier.
    # Only a server advertising live support may receive text before Stop.
    thread, turn = event.get("session_id"), event.get("turn_id")
    if not project or not canonical_id(thread) or not canonical_id(turn):
        return
    started = int(time.time())
    session = session_key(project["scope"], thread)
    cancelled = event["hook_event_name"] == "Interrupt"
    if not cancelled:
        # Supersede the previous queued Stop before waiting on the network.
        with mobile_db() as db:
            db.execute("DELETE FROM notice_outbox WHERE session=? AND turn<>?", (session, turn))
    if cancelled:
        finish_prompt(project, session, turn)
    with keep_alive(cfg[0]):
        policy = desktop_policy(cfg, project)
        if policy.get("sync") is not True or policy.get("supports_prompts") is not True:
            if cancelled:
                clear_observation(session, turn)
            return
        payload = dict(
            action="activity",
            id=event_id(dict(event, hook_event_name="Stop"), cfg[1], cfg[2]),
            project=project["project"],
            session=session,
            source=cfg[2],
            prompt_allowed=bool(project["epoch"]),
            started_at=started,
            state="interrupted" if cancelled else "running",
        )
        with mobile_db() as db:
            db.execute("BEGIN IMMEDIATE")
            # A phone turn can reach the daemon just before the bridge receives
            # its new turn id. Ignore that window rather than mislabel phone input.
            if db.execute(
                """SELECT 1 FROM runs WHERE session=?
                   AND (turn=? OR (turn IS NULL AND started>=?
                       AND EXISTS (SELECT 1 FROM tracking t WHERE t.id=runs.id)))""",
                (session, turn, started - 120),
            ).fetchone():
                return
            active = project_row(db, profile_id(cfg), project["cwd"])
            if configuration() != cfg or active != project:
                return
            if not cancelled and policy.get("supports_heartbeat") is True:
                db.execute("DELETE FROM desktop_runs WHERE started<=?", (started - 30 * 86400,))
                observed = db.execute(
                    """INSERT INTO desktop_runs VALUES(?,?,?,?,?,?)
                       ON CONFLICT(session) DO UPDATE SET
                       turn=excluded.turn,mid=excluded.mid,started=excluded.started
                       WHERE desktop_runs.started<=excluded.started AND desktop_runs.turn!=excluded.turn""",
                    (session, project["scope"], thread, turn, payload["id"], started),
                )
                if observed.rowcount and policy.get("progress_sync") is True:
                    register_progress(db, project["scope"], session, payload["id"], "desktop")
            if project["epoch"] and not cancelled and policy.get("prompt_sync") is True:
                text = event.get("prompt")
                if (
                    isinstance(text, str)
                    and text[:PROMPT_LIMIT].strip()
                    and not PRIVATE_VALUE.search(text)
                ):
                    prompt = text[:PROMPT_LIMIT]
                    truncated = len(text) > PROMPT_LIMIT
                    result = db.execute(
                        "INSERT OR IGNORE INTO prompt_turns VALUES(?,?,?,?,?,?)",
                        (project["epoch"], session, turn, started, prompt, truncated),
                    )
                    if not result.rowcount:
                        return
                    if (
                        policy.get("supports_live_prompts") is True
                        and policy.get("live_prompt_sync") is True
                    ):
                        payload.update(desktop_prompt=prompt, prompt_truncated=truncated)
        # Let Stop consume the cached text even if this request fails or arrives late.
        result = post(cfg, payload)
        if cancelled and result.get("ok") is True:
            clear_observation(session, turn)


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
                # A 4,000-character prompt may also consume up to 24 KiB.
                data["full_text"] = full[:800] if "desktop_prompt" in data else full[:5000]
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
        return "stale" if data.get("stale") is True else delivery
    raise AgentNoteError("未识别的消息回执。")


MEDIA_LINK = re.compile(
    r"(?<![\\\x60])\[[^\[\]\x60]{0,256}\]\( *(?:<([^<>\x60]{1,1024})>|"
    r'([^()<>\s\x60]{1,1024}))(?: +"[^"\x60]{0,256}")? *\)'
)


def media_links(text):
    """A conservative subset of inline Markdown. Never scan the filesystem here."""
    refs = set()
    fence = ""
    marker = ""
    for line in text.splitlines():
        trimmed = line.lstrip()
        if not trimmed:
            marker = ""
        if fence:
            if trimmed.startswith(fence) and not trimmed.rstrip().strip(fence[0]):
                fence = ""
            continue
        start = re.match(r"(\x60{3,}|~{3,})", trimmed)
        if start:
            fence = start[1]
            marker = ""
            continue
        if line.startswith(("    ", "\t")):
            continue
        # Ignore code spans and ambiguous, unclosed inline code.
        for segment in re.split(r"(\x60+)", line):
            if segment.startswith(chr(96)):
                if not marker:
                    marker = segment
                elif segment == marker:
                    marker = ""
                continue
            if marker:
                continue
            for match in MEDIA_LINK.finditer(segment):
                ref = match[1] or match[2]
                if ref.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".pdf")):
                    refs.add(hashlib.sha256(ref.encode()).hexdigest())
                    if len(refs) >= 64:
                        return refs
    return refs


# Parse only the synchronized final answer. Paths here are hints, not grants.
_ARTIFACT_EXT = r"\.(?:png|jpe?g|webp|pdf|xlsx|csv|tsv|md|txt|log|out|err|json|ya?ml|py|r|sh)"
_ARTIFACT_PATH = re.compile(
    r"""(?<![\w./:@%~?=+\\-])(?:[./]?[\w%+@()~-]+/|/|\./)?[\w%+@~./-]{1,1024}"""
    + _ARTIFACT_EXT
    + r"""(?=$|[\s，。、：;；,！!？)\]】」}"'<>]|\.(?:$|\s))""",
    re.I,
)
_ARTIFACT_QUOTED = re.compile(r"""([`"'])([^`"'\r\n]{1,1024})\1""")
_CMD_LINE = re.compile(
    r"^(?:\$ |>>> |(?:python[0-9.]*|bash|sh|ls|cat|cp|mv|rm|touch|cd|find|Rscript|curl|wget|open|echo|git|sudo|chmod|convert)\s)",
    re.I,
)


def answer_paths(text, cwd):
    from urllib.parse import unquote

    # Keep order even for mixed Markdown, inline code, and ordinary paths.
    found = {}
    fence = ""
    for line in text[:100000].splitlines():
        part = line.strip()
        if fence:
            if part.startswith(fence) and not part.strip(fence[0]):
                fence = ""
            continue
        marker = re.match(r"(`{3,}|~{3,})", part)
        if marker:
            fence = marker[1]
            continue
        if line.startswith(("    ", "\t")) or _CMD_LINE.match(part):
            continue
        hints = []

        # A URL, command or an ambiguous quoted span must never yield a
        # suffix that happens to be a readable local filename.
        def take_link(m):
            hints.append((m.start(), m[1] or m[2]))
            return " " * len(m[0])

        def take_span(m):
            if not _CMD_LINE.match(m[2]):
                hints.append((m.start(), m[2]))
            return " " * len(m[0])

        plain = _ARTIFACT_QUOTED.sub(take_span, MEDIA_LINK.sub(take_link, line))
        plain = re.sub(
            r"(?:[a-zA-Z][a-zA-Z0-9+.-]{0,20}://|data:|sandbox:|www\.)\S+", " ", plain, flags=re.I
        )
        hints.extend((m.start(), m[0]) for m in _ARTIFACT_PATH.finditer(plain))
        for _, hint in sorted(hints):
            try:
                path = unquote(hint, errors="strict")
            except UnicodeError:
                continue
            if (
                not re.search(_ARTIFACT_EXT + "$", path, re.I)
                or path.startswith("~")
                or not path.isprintable()
                or any(ch in path for ch in ("?", "#", ":", "\\", "*", "|", "<", ">", "$"))
            ):
                continue
            if path.startswith("/"):
                base = cwd.rstrip("/") + "/"
                if not path.startswith(base):
                    continue
                path = path[len(base) :]
            path = path.removeprefix("./")
            if any(not p or p.startswith(".") for p in path.split("/")) or len(path) > 1024:
                continue
            found[path] = None
            if len(found) >= 64:
                return list(found)
    return list(found)


def stage_file_turn(project, session, mid, thread, turn, answer):
    if not all(canonical_id(x) for x in (thread, turn, mid)):
        return
    now = time.time_ns()
    with mobile_db() as db:
        if db is None:
            return
        current = db.execute(
            "SELECT epoch FROM file_grants WHERE scope=? AND node=?",
            (project["scope"], listener_node()),
        ).fetchone()
        if not current:
            return
        paths = answer_paths(answer, project["cwd"])
        db.execute("DELETE FROM file_turns WHERE stamp<?", (now - 30 * 86400 * 10**9,))
        db.execute(
            """INSERT OR IGNORE INTO file_turns
            (epoch,mid,session,thread,turn,stamp,hints)
            SELECT epoch,?,?,?,?,?,? FROM file_grants WHERE epoch=? AND scope=?""",
            (mid, session, thread, turn, now, json.dumps(paths), current[0], project["scope"]),
        )


def media_epoch(scope):
    with mobile_db() as db:
        if db is None:
            return None
        row = db.execute("SELECT media_epoch FROM media_grants WHERE scope=?", (scope,)).fetchone()
        return row[0] if row else None


def remember_media(epoch, session, mid, text, *, job_id=None):
    refs = media_links(text)
    if not refs:
        return
    stamp = int(time.time())
    with mobile_db() as db:
        if db is None:
            return
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM media_grants WHERE media_epoch=?", (epoch,)).fetchone():
            return
        if job_id:
            db.executemany(
                "INSERT OR IGNORE INTO pending_media VALUES(?,?,?,?,?,?)",
                ((job_id, epoch, mid, session, ref, stamp) for ref in refs),
            )
            return
        db.execute("DELETE FROM media_refs WHERE stamp<=?", (stamp - 30 * 86400,))
        db.executemany(
            "INSERT OR IGNORE INTO media_refs VALUES(?,?,?,?,?)",
            ((epoch, mid, session, ref, stamp) for ref in refs),
        )


def send_turn(cfg, project, thread, turn, mid, text, job_id=None):
    with keep_alive(cfg[0]):
        return _send_turn(cfg, project, thread, turn, mid, text, job_id)


def _send_turn(cfg, project, thread, turn, mid, text, job_id, *, retry=False):
    cutoff = None if job_id else time.monotonic() + 3.5
    category, title, body = MESSAGES["Stop"]
    session = session_key(project["scope"], thread)
    media = None
    if isinstance(text, str) and "](" in text:
        try:
            media = media_epoch(project["scope"])
        except (sqlite3.Error, OSError, AgentNoteError):
            pass
    if job_id:
        sync, reply = content_policy(cfg, project)
    else:
        try:
            policy = desktop_policy(cfg, project)
        finally:
            saved = None if retry else finish_prompt(project, session, turn)
        sync, reply = allowed(project, policy)
        if not sync:
            # A later policy change must not expand an originally generic Stop.
            with mobile_db() as db:
                db.execute(
                    "UPDATE notice_outbox SET answer='' WHERE profile=? AND mid=?",
                    (profile_id(cfg), mid),
                )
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
    elif policy.get("supports_prompts") is True:
        payload["prompt_allowed"] = bool(project["epoch"])
        if (
            sync
            and saved
            and policy.get("prompt_sync") is True
            and isinstance(text, str)
            and text.strip()
        ):
            payload.update(
                desktop_prompt=saved["prompt"], prompt_truncated=bool(saved["truncated"])
            )
    if retry and not active_notice(cfg, mid):
        return "stale"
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
    if not job_id and active["epoch"] != project["epoch"]:
        payload.pop("desktop_prompt", None)
        payload.pop("prompt_truncated", None)
        if "prompt_allowed" in payload:
            payload["prompt_allowed"] = bool(active["epoch"])

    def save_refs():
        # A link grant may not outlive its epoch or break the normal delivery receipt.
        shared = payload.get("full_text") or text.strip()[: payload.get("chunks", 0) * 5000]
        try:
            remember_media(media, session, mid, shared, job_id=job_id)
        except (sqlite3.Error, OSError, AgentNoteError):
            pass

    if job_id and media and sync:
        save_refs()
    if retry and not active_notice(cfg, mid):
        return "stale"
    if sync and not retry and (payload.get("full_text") or payload.get("chunks")):
        try:
            shared = payload.get("full_text") or text.strip()[: payload["chunks"] * 5000]
            stage_file_turn(project, session, mid, thread, turn, shared)
        except (sqlite3.Error, OSError, ValueError, AgentNoteError):
            pass  # Never prevent normal delivery on a file indexing error.
    delivery = notify(cfg, payload)
    # A superseded Stop cannot replace a newer binding. A filtered phone
    # answer leaves its parent available for an explicit history recovery.
    if delivery == "stale" or (job_id and delivery not in ("push", "silent")):
        return delivery
    accepted = remember_turn(
        project,
        mid,
        thread,
        turn,
        replyable=payload["can_reply"] and delivery in ("push", "silent"),
        confirm_files=sync and delivery in ("push", "silent"),
        job_id=job_id,
        retry=retry,
    )
    if accepted and not job_id and media and sync and delivery in ("push", "silent"):
        save_refs()
    return delivery


def deliver(event, expected, testing=False):
    if (
        (expected not in MESSAGES and expected not in PROMPT_EVENTS)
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
    if not testing and expected == "PermissionRequest" and signal_native(cfg, event):
        return
    project = None if testing else grant(cfg, event.get("cwd"))
    if expected in PROMPT_EVENTS:
        return activity(cfg, project, event)
    category, title, body = MESSAGES[expected]
    if testing:
        title, body = "测试 · " + title, "模拟事件，仅用于检查手机通知设置，没有实际审批请求。"
    mid = event_id(event, token, source)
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
                clear_observation(session, turn)
                text = event.get("last_assistant_message")
                return ordinary_stop(
                    cfg,
                    mid,
                    project,
                    lambda: send_turn(cfg, project, thread, turn, mid, text),
                    thread,
                    turn,
                    text,
                )
            extra["session"] = session
    payload = dict(
        id=mid,
        kind="notify",
        category=category,
        source=source,
        title=title,
        body=body,
        options=[],
        ttl_seconds=3600,
        **extra,
    )
    if expected == "Stop" and not testing:
        return ordinary_stop(cfg, mid, project, lambda: notify(cfg, payload))
    return notify(cfg, payload)


def deadline(*_):
    raise TimeoutError


def main():
    approval = sys.argv[1:] == ["PermissionRequest", "--mobile-approval"]
    output = {}
    try:
        signal.signal(signal.SIGALRM, deadline)
        signal.alarm(125 if approval else 2 if sys.argv[1:] == ["Interrupt"] else 6)
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) <= LIMIT and approval:
            output = mobile_approval(json.loads(raw))
        elif len(raw) <= LIMIT and len(sys.argv) == 2:
            started = time.monotonic()
            result = deliver(json.loads(raw), sys.argv[1])
            if sys.argv[1] == "Stop" and result and time.monotonic() - started < 1.5:
                retry_notice(configuration())
    except Exception:
        pass
    finally:
        signal.alarm(0)
    print(json.dumps(output))


if __name__ == "__main__":
    main()

"""Configure AgentNote for Codex CLI. Run with your private virtual environment."""

import argparse
import base64
import fcntl
import getpass
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import warnings
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import NamedTuple
from urllib.parse import unquote
from uuid import UUID, uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentnote_common import (
    AgentNoteError,
    api,
    bindings,
    canonical_id,
    config_file,
    configuration,
    grant,
    keep_alive,
    management_row,
    management_rows,
    mobile_db,
    origin,
    permission_mode,
    profile_id,
    project_row,
    project_rows,
    read_owned,
    register_progress,
    remember_turn,
    session_key,
    validate,
)
from agentnote_hook import (
    PRIVATE_VALUE,
    PROMPT_EVENTS,
    PROMPT_LIMIT,
    allowed,
    approval_decision,
    approval_details,
    approval_enabled,
    approval_grant,
    clear_observation,
    content_policy,
    deliver,
    desktop_policy,
    event_id,
    finish_prompt,
    listener_node,
    media_epoch,
    post,
    retry_notice,
    send_turn,
)

HERE = Path(__file__).resolve().parent
CODEX = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
# Codex deliberately ignores TMPDIR when selecting its protected socket directory.
SYSTEM_TMP = Path("/tmp")
HOOKS = CODEX / "hooks.json"
BACKUP = CODEX / "agentnote-hooks.backup.json"
COMMAND = [sys.executable, "-I", str(HERE / "agentnote_mcp.py")]
EVENTS = {"stop": "Stop", "permission": "PermissionRequest"}


def require(valid, reason):
    if not valid:
        raise AgentNoteError(reason)


def directory(path, private=False):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = path.lstat()
    require(
        stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
        and not st.st_mode & (0o077 if private else 0o022),
        f"请检查目录归属及权限，需本人独占写入 {path}",
    )


def read(path):
    try:
        return read_owned(path)
    except FileNotFoundError:
        return None


def atomic(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
            fp.flush()
            os.fchmod(fp.fileno(), mode)
            os.fsync(fp.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def encode(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


CLIENT_VERSION = "0.15.0"


def compatible_service(number, minimum=2):
    """Recognize only canonical, tested service lines. v0.2 had no patch suffix."""
    if not isinstance(number, str):
        return False
    if number == "0.2":
        return minimum <= 2
    match = re.fullmatch(r"0\.([3-9]|1[0-5])\.(?:0|[1-9][0-9]{0,5})", number)
    return bool(match and int(match[1]) >= minimum)


def configure(pair=False):
    dest = config_file()
    directory(dest.parent, private=True)
    old = read(dest)
    if old is not None and input("替换当前发送端配置？输入 YES 确认  ") != "YES":
        return
    try:
        url = origin(input("AgentNote 根地址（含 https:// 和可选端口）  ").strip())
    except ValueError:
        raise AgentNoteError(
            "请使用 HTTPS 根地址。本机开发可使用 http://127.0.0.1:8765。"
        ) from None
    source = None if pair else input("设备简称（1 至 40 字）  ").strip()
    code, data = api(url, "/api/version")
    version = data.get("version")
    require(
        code == 200 and compatible_service(version),
        f"需要兼容的 AgentNote 服务（0.2 至 0.15.x），HTTP {code}。",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if pair:
            require(
                compatible_service(version, 4),
                "配对需要 0.4.x 至 0.15.x 服务。",
            )
            secret = getpass.getpass(f"将验证 {url}，输入手机生成的发送端配对码（隐藏）  ").strip()
            require(re.fullmatch(r"an_pair_[A-Za-z0-9_-]{22}", secret), "请检查发送端配对码。")
            code, response = api(url, "/api/messages", secret, {"action": "exchange"})
            require(
                code == 200
                and isinstance(response.get("token"), str)
                and isinstance(response.get("name"), str),
                f"配对失败，HTTP {code}。请检查出口 IP 和配对码有效期。",
            )
            token, source = response["token"], response["name"]
        else:
            token = getpass.getpass(f"将验证 {url}，输入发送端令牌（隐藏）  ").strip()
    cfg = dict(url=url, source=source, token=token)
    try:
        profile = profile_id(validate(cfg))
    except ValueError:
        raise AgentNoteError("检查设备简称及 an_agent_ 开头的发送端令牌。") from None
    # A new random question id should be authenticated but absent.
    code, _ = api(url, "/api/questions/" + str(uuid4()), token)
    require(code == 404, f"发送端检查失败，HTTP {code}。请检查令牌和出口 IP。")
    with mobile_db() as db:
        if db is not None:
            # Switching accounts must also invalidate pending prompt hooks.
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM notice_outbox WHERE profile<>?", (profile,))
            for table in (
                "prompt_grants",
                "history_grants",
                "progress_grants",
                "media_grants",
                "file_grants",
                "create_grants",
                "tracking",
                "desktop_runs",
                "desktop_steer_grants",
            ):
                db.execute(
                    f"""DELETE FROM {table}
                       WHERE scope IN (SELECT scope FROM projects WHERE profile<>?)""",
                    (profile,),
                )
        require(read(dest) == old, "配置已被其他程序修改，请重试。")
        atomic(dest, encode(cfg))
    print("已通过连接与鉴权检查，配置保存在", dest)


def codex(*args):
    result = subprocess.run(["codex", "mcp", *args], capture_output=True, timeout=30)
    require(result.returncode == 0, "Codex MCP 命令失败，请检查 codex mcp list。")
    return result.stdout


def registered():
    for item in json.loads(codex("list", "--json")):
        if item.get("name") == "agentnote":
            transport = item.get("transport") or {}
            require(
                [transport.get("command"), *transport.get("args", [])] == COMMAND,
                "已有其他 agentnote 注册。请用 codex mcp list 核对后再决定是否移除。",
            )
            require(item.get("enabled", True), "已有 agentnote 注册，但尚未启用。")
            return True
    return False


def register():
    configuration()
    check = subprocess.run(
        [*COMMAND[:2], "-c", "import runpy,sys;runpy.run_path(sys.argv[1])", COMMAND[2]],
        capture_output=True,
        timeout=30,
    )
    require(
        check.returncode == 0, "MCP 启动检查失败，请在同一虚拟环境中安装 client/requirements.txt。"
    )
    if not registered():
        codex("add", "agentnote", "--", *COMMAND)
        require(registered(), "未确认注册成功，请核对 codex mcp list。")
    print("agentnote MCP 已注册。请重启 Codex CLI。")


def group(event):
    cmd = shlex.join([sys.executable, "-I", "-S", "-B", str(HERE / "agentnote_hook.py"), event])
    timeout = 3 if event == "Interrupt" else 7
    return {"hooks": [{"type": "command", "command": cmd, "async": True, "timeout": timeout}]}


def approval_command():
    hook = group("PermissionRequest")["hooks"][0]
    hook["command"] += " --mobile-approval"
    hook["async"] = False
    hook["timeout"] = 135
    return hook


def handlers(entries, event):
    for item in entries.get(event, []):
        if isinstance(item, dict) and isinstance(item.get("hooks"), list):
            yield from (h for h in item["hooks"] if isinstance(h, dict))


def approval_installed(entries):
    return approval_command() in handlers(entries, "PermissionRequest")


def install_approval(entries):
    # School installations predate timeout/async fields. Match exact argv
    # without changing matchers, sibling commands or unrelated definitions.
    candidates = [
        h
        for h in handlers(entries, "PermissionRequest")
        if "agentnote_hook.py" in str(h.get("command", "")).lower()
    ]
    expected = group("PermissionRequest")["hooks"][0]
    require(
        len(candidates) == 1
        and candidates[0].get("type") == "command"
        and candidates[0].keys() <= expected.keys()
        and isinstance(candidates[0].get("command"), str)
        and shlex.split(candidates[0]["command"]) == shlex.split(expected["command"]),
        "未找到唯一且命令匹配的 AgentNote PermissionRequest。请核对原 Hook 和客户端路径。",
    )
    candidates[0].update(approval_command())


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "hooks.json 中存在重复键，停止写入。")
    return obj


def parse(raw):
    obj = {} if raw is None else json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)
    require(isinstance(obj, dict), "hooks.json 顶层应为对象。")
    hooks = obj.setdefault("hooks", {})
    require(isinstance(hooks, dict), "hooks 应为对象。")
    for event in EVENTS.values():
        require(isinstance(hooks.setdefault(event, []), list), "原有事件组结构异常。")
    return obj


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def hooks(action):
    directory(CODEX)
    optional = action in ("prompts", "prompts-rollback")
    approvals = action in ("approvals", "approvals-rollback")
    events = (
        ("PermissionRequest",)
        if approvals
        else PROMPT_EVENTS
        if optional
        else tuple(EVENTS.values())
    )
    extra_backup = CODEX / "agentnote-prompts.backup.json"
    approval_backup = CODEX / "agentnote-approvals.backup.json"
    path = approval_backup if approvals else extra_backup if optional else BACKUP
    fd = os.open(CODEX / ".agentnote-hooks.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raw = read(HOOKS)
        backup = read(path)
        other = read(extra_backup if approvals else approval_backup)
        if not (optional or approvals) and (read(extra_backup) is not None or other is not None):
            existing = parse(raw)["hooks"]
            if (
                action == "install"
                and group("Stop") in existing["Stop"]
                and (
                    approval_installed(existing)
                    or group("PermissionRequest") in existing["PermissionRequest"]
                )
            ):
                print("原有两条 Hook 已安装。")
                return
            raise AgentNoteError(
                "请按安装逆序先执行 hooks approvals-rollback 或 hooks prompts-rollback。"
            )
        if action in ("rollback", "prompts-rollback", "approvals-rollback"):
            if backup is None:
                print("无需回滚。")
                return
            saved = json.loads(backup)
            before = None if saved["raw"] is None else base64.b64decode(saved["raw"], validate=True)
            require(digest(before) == saved["before"], "备份校验失败。")
            mode = saved["mode"]
            require(
                isinstance(mode, int) and 0 <= mode <= 0o777 and not mode & 0o022, "备份权限异常。"
            )
            if raw != before:
                require(
                    digest(raw) == saved["after"],
                    "hooks.json 后续有修改，保留备份。请按安装逆序回退附加 Hook 或手动合并。",
                )
            if action == "rollback":
                with mobile_db() as db:
                    if db is not None:
                        db.execute("DELETE FROM notice_outbox")
            if approvals:
                print("将恢复普通权限提醒，并清除此客户端所有项目的手机审批授权。其他授权不变。")
                # Cached Codex sessions can still run the old command. Revoke
                # its capability before replacing the file, including on retry.
                with mobile_db() as db:
                    if db is not None:
                        db.execute("DELETE FROM approval_grants")
            if raw != before:
                if before is None:
                    HOOKS.unlink()
                else:
                    atomic(HOOKS, before, mode)
            path.unlink()
            print("已恢复升级前的 Hook 文件。请重启 Codex CLI。")
            if optional:
                print("目录授权仍保留。如需撤销并清除暂存，请在项目目录运行 mobile prompts off。")
            return

        configuration()
        obj = parse(raw)
        entries = obj["hooks"]
        if optional or approvals:
            require(
                any(
                    h.get("command") == group("Stop")["hooks"][0]["command"]
                    for h in handlers(entries, "Stop")
                ),
                "请先安装原有 Stop 和 PermissionRequest 两条 Hook。",
            )
        for event in events:
            require(isinstance(entries.setdefault(event, []), list), "原有事件组结构异常。")
        if backup is not None:
            # An optional hook can be the lower layer of two valid snapshots.
            after = json.loads(backup)["after"]
            if other is not None and json.loads(other)["before"] == after:
                after = json.loads(other)["after"]
            require(
                after == digest(raw)
                and (
                    approval_installed(entries)
                    if approvals
                    else all(group(e) in entries[e] for e in events)
                ),
                "有未还原的备份或已有改动，请核对 hooks.json 和对应备份。",
            )
            print("已安装", "、".join(events))
            return
        if approvals:
            install_approval(entries)
        else:
            for event in events:
                require(
                    "agentnote_hook.py" not in json.dumps(entries[event]).lower(),
                    "检测到已有 AgentNote Hook，未重复添加。",
                )
                entries[event].append(group(event))
        after = encode(obj)
        info = {
            "raw": None if raw is None else base64.b64encode(raw).decode("ascii"),
            "before": digest(raw),
            "after": digest(after),
            "mode": 0o600 if raw is None else stat.S_IMODE(HOOKS.stat().st_mode),
        }
        require(read(HOOKS) == raw, "hooks.json 已变化，请重试。")
        atomic(path, encode(info))
        require(read(HOOKS) == raw, "hooks.json 已变化，未写入。")
        atomic(HOOKS, after)
        print("已保留原配置，备份路径", path)
        print("请重启 Codex CLI，在 /hooks 中核对并信任", "、".join(events))
        if optional:
            print("仅为已授权项目报告任务状态。电脑提示词还需在具体目录运行 mobile prompts on。")
        if approvals:
            print("仅已在项目中通过 anc manage 的 A 单独授权的目录可以申请手机审批。")
            print(
                "执行 hooks approvals-rollback 将还原普通提醒并清除本客户端所有项目的手机审批授权。"
            )


def project_list(db, profile):
    for row in management_rows(db, profile):
        mode = "仅全文"
        if row["reply"]:
            mode = "继承电脑权限" if permission_mode(row) == "inherit" else "只读追问"
        if row["steer"]:
            mode += "，可追加"
        mode += "，电脑提示词已授权" if row["epoch"] else "，电脑提示词关闭"
        mode += "，可按需查找历史" if row["history_epoch"] else "，历史同步关闭"
        mode += "，运行过程已授权" if row["progress"] else "，运行过程关闭"
        mode += "，可按需取图和 PDF" if row["media_epoch"] else "，图片和 PDF 关闭"
        mode += "，新建对话" + CREATE_LABELS[row["access"]]
        mode += "，恢复原会话" + CREATE_LABELS[row["resume_access"]]
        if row["resume_node"]:
            mode += f"（节点 {row['resume_node']}）"
        mode += "，手机审批已授权" if row["approval_epoch"] else "，手机审批关闭"
        if row["interrupt_epoch"]:
            mode += "，手机停止当前回合已授权"
        if row["prefix_epoch"]:
            mode += "，手机可批准永久命令前缀"
        print(row["project"], mode, row["cwd"])


def prompt_permission(cfg, row, enabled):
    require(row is not None, "请先在当前项目执行 mobile enable 授权同步。")
    if bool(row["epoch"]) == enabled:
        print("电脑提示词已授权。" if enabled else "电脑提示词已关闭。")
        return
    if enabled:
        require_private_terminal("请在交互终端核对并授权同步电脑提示词。")
        print(f"项目「{row['project']}」仅限 {row['cwd']}，同步目标 {cfg[0]}。")
        print("此后每轮电脑输入最多同步 4000 字。支持实时同步时，提交后即可在手机查看。")
        print("本机会暂存输入，并在回答结束时再次核对授权。旧版服务仅随回答同步。")
        if row["history_epoch"]:
            print("本项目已开放历史读取。手机请求包含输入时，也可同步以前未上传的提示词。")
        print("服务器管理员及可读此收件箱的设备能查看，请勿输入密钥或敏感内容。")
        if input("确认授权请输入 PROMPTS  ") != "PROMPTS":
            print("已取消，未修改授权。")
            return
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg and management_row(db, profile_id(cfg), row["cwd"]) == row,
            "项目或账户已更改，请核对后重试。",
        )
        if enabled:
            db.execute("INSERT INTO prompt_grants VALUES(?,?)", (row["scope"], uuid4().hex))
        else:
            db.execute("DELETE FROM prompt_grants WHERE scope=?", (row["scope"],))
    if enabled:
        print("已授权。请确保 hooks prompts 已安装、已信任，并且手机未暂停同步。")
    else:
        print("已关闭本机提示词同步并清除暂存。已上传内容不受影响。")


def require_private_terminal(
    reason="请直接在交互终端中确认并查看项目验证码，不要重定向或记录输出。",
):
    require(sys.stdin.isatty() and sys.stdout.isatty(), reason)


def show_project_key(cfg, row):
    require_private_terminal()
    if input(f"仅在自己的手机输入。显示「{row['project']}」验证码请输入 SHOW  ") != "SHOW":
        return
    require_private_terminal()
    with mobile_db() as db:
        require(
            configuration() == cfg
            and db is not None
            and management_row(db, profile_id(cfg), row["cwd"]) == row,
            "授权已变化，请重新核对。",
        )
        print(row["project_key"])


def history_permission(cfg, row, enabled):
    require(row is not None, "请先在当前项目执行 mobile enable 授权同步。")
    if bool(row["history_epoch"]) == enabled:
        print("已允许按需同步历史。" if enabled else "历史同步已关闭。")
        return
    if enabled:
        require_private_terminal("请在交互终端核对并授权同步历史。")
        print(f"项目「{row['project']}」仅限 {row['cwd']}，同步目标 {cfg[0]}。")
        print(
            "桥接会上报项目简称。手机主动查找时会列出本目录的对话标题和更新时间，选定对话后可读取历史回答。"
        )
        print(
            "同时开启电脑提示词同步后，手机可按需查看无标题对话的提问开头、同步历史输入，包括以前未上传或已从云端删除的输入。"
        )
        print("服务器管理员和可读此收件箱的设备能查看内容。请勿对含敏感数据的目录授权。")
        if input("确认授权请输入 HISTORY  ") != "HISTORY":
            print("已取消，未修改授权。")
            return
    profile = profile_id(cfg)
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg and management_row(db, profile, row["cwd"]) == row,
            "项目或账户已更改，请核对后重试。",
        )
        if enabled:
            add_history_grant(db, profile, row["scope"])
        else:
            db.execute("DELETE FROM history_grants WHERE scope=?", (row["scope"],))
    if enabled:
        print("已允许按需读取历史。请保持本机 Codex 服务和 manage.py bridge 运行。")
    else:
        print("已停止读取本项目历史。已上传的内容可在手机清理。")


def progress_permission(cfg, row, enabled):
    require(row is not None, "请先在当前项目执行 mobile enable 授权同步。")
    if enabled:
        require_private_terminal("请在交互终端核对并授权同步运行过程。")
        print(f"仅限「{row['project']}」{row['cwd']}，同步至 {cfg[0]}。")
        print("新回合最多保留 12 条公开进展和工具类别，每条最多 180 字。")
        print("进展可能包含项目内容。服务器管理员和收件箱读者能查看，敏感信息过滤无法保证完整。")
        if input("确认授权请输入 PROGRESS  ") != "PROGRESS":
            print("已取消，未修改授权。")
            return
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg and management_row(db, profile_id(cfg), row["cwd"]) == row,
            "项目或账户已更改，请核对后重试。",
        )
        if enabled:
            db.execute("INSERT OR IGNORE INTO progress_grants VALUES(?)", (row["scope"],))
        else:
            db.execute("DELETE FROM progress_grants WHERE scope=?", (row["scope"],))
    if enabled:
        print("已允许新版 Bridge 同步新回合的运行过程。电脑发起的任务还需安装并信任附加 Hook。")
    else:
        stop_progress(cfg, row)
        print("已停止同步运行过程，已完成回合的内容可在手机清理。")


def stop_progress(cfg, row):
    # Revocation is local first, even when the computer has no connection.
    try:
        post(cfg, dict(action="progress_off", source=cfg[2], project=row["project"]))
    except BRIDGE_ERRORS:
        print("尚未确认云端清除当前进展。已关闭本机运行过程同步。")


def stop_media(cfg, row):
    # Local revocation has already committed. Purging outstanding, short-lived
    # tickets is best effort even when the relay is unreachable.
    try:
        code, _ = MediaRelay(cfg).post("revoke", dict(source=cfg[2], project=row["project"]))
        if code == 200:
            return
    except BRIDGE_ERRORS:
        pass
    print("未确认云端清除预览请求。临时文件将在 108 秒内自动过期。")


def media_permission(cfg, row, enabled):
    require(row is not None, "请先在当前项目执行 mobile enable 授权同步。")
    epoch = media_epoch(row["scope"])
    if enabled:
        require_no_files(row["scope"])
    if bool(epoch) == enabled:
        print("已允许按需查看图片和 PDF。" if enabled else "图片和 PDF 已关闭。")
        return
    if enabled:
        require_private_terminal("请在交互终端核对并授权按需查看图片和 PDF。")
        print(f"项目「{row['project']}」仅限 {row['cwd']} 及其子目录，目标 {cfg[0]}。")
        print("手机可按需读取新回答中 Markdown 链接指向的当前文件，单个最大 8 MiB。")
        print("支持 PNG、JPEG、WebP 和 PDF。收件箱用户和服务器管理员可能看到原文件。")
        print("回答可能引用已有文件。请勿在含敏感材料或不可信内容的目录开启。")
        if input("确认授权请输入 MEDIA  ") != "MEDIA":
            print("已取消，未修改授权。")
            return
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg and management_row(db, profile_id(cfg), row["cwd"]) == row,
            "项目或账户已更改，请核对后重试。",
        )
        if enabled:
            require_no_files(row["scope"], db)
            db.execute(
                "INSERT OR IGNORE INTO media_grants VALUES(?,?)", (row["scope"], uuid4().hex)
            )
        else:
            db.execute("DELETE FROM media_grants WHERE scope=?", (row["scope"],))
    if enabled:
        print("已开启按需预览，请保持新版 Bridge 运行。仅在手机请求时发送文件。")
    else:
        stop_media(cfg, row)
        print("已停止发送图片和 PDF，已同步或已保存的文件不受影响。")


PERMISSIONS = {
    "sync": "同步全文",
    "prompt": "同步电脑输入",
    "progress": "运行过程",
    "reply": "手机追问",
    "steer": "运行时追加",
    "inherit": "继承电脑权限",
    "history": "按需读取历史",
    "media": "图片和 PDF",
    "create": "新建对话",
    "resume": "恢复原会话",
    "approval": "手机审批（单次）",
    "prefix": "手机批准永久命令前缀",
    "interrupt": "手机停止当前回合",
    "desktop_steer": "电脑回合追加",
}
CREATE_LABELS = {None: "关闭", "readonly": "只读", "workspace": "项目写入"}
FILE_LABELS = {None: "关闭", "readonly": "只读", "upload": "只读与上传"}


def permission_settings(row):
    return dict(
        sync=bool(row),
        prompt=bool(row and row["epoch"]),
        progress=bool(row and row["progress"]),
        reply=bool(row and row["reply"]),
        steer=bool(row and row["steer"]),
        inherit=bool(row and row["project_key"]),
        history=bool(row and row["history_epoch"]),
        media=bool(row and row["media_epoch"]),
        create=row and row["access"],
        resume=row and row["resume_access"],
        approval=bool(row and row["approval_epoch"]),
        prefix=bool(row and row["prefix_epoch"]),
        interrupt=bool(row and row["interrupt_epoch"]),
        desktop_steer=bool(row and row["desktop_steer_epoch"]),
        files=("upload" if row["file_upload"] else "readonly")
        if row and row["file_epoch"]
        else None,
    )


def toggle_permission(settings, field):
    if field == "sync" and settings["sync"]:
        settings.update(permission_settings(None))
    elif field != "sync" and not settings["sync"]:
        return "请先用 1 开启同步全文。"
    elif field == "media" and settings["files"]:
        return "请先用 G 关闭加密文件，再开启旧版附件。"
    elif field in ("steer", "inherit", "create", "resume", "approval") and not settings["reply"]:
        return "请先用 4 开启手机追问。"
    elif field == "desktop_steer" and not (settings["steer"] and settings["inherit"]):
        return "请先开启 4 手机追问、5 运行时追加和 6 继承电脑权限。"
    elif field == "steer" and settings["steer"]:
        settings.update(steer=False, desktop_steer=False)
    elif field == "approval" and not settings["inherit"]:
        return "手机审批需要先用 6 明确开启继承电脑权限。"
    elif field == "reply" and settings["reply"]:
        settings.update(
            reply=False,
            steer=False,
            inherit=False,
            create=None,
            resume=None,
            approval=False,
            prefix=False,
            interrupt=False,
            desktop_steer=False,
        )
    elif field == "inherit" and settings["inherit"]:
        # Never turn a signed create grant into an unsigned one implicitly.
        settings.update(
            inherit=False,
            create=None,
            resume=None,
            approval=False,
            prefix=False,
            interrupt=False,
            desktop_steer=False,
        )
    elif field == "approval" and settings["approval"]:
        settings.update(approval=False, prefix=False)
    elif field in ("create", "resume"):
        modes = [None, "readonly"]
        if settings["inherit"]:
            modes.append("workspace")
        settings[field] = modes[(modes.index(settings[field]) + 1) % len(modes)]
    else:
        settings[field] = not settings[field]


def permission_label(field, value):
    if field in ("create", "resume"):
        return CREATE_LABELS[value]
    return "开启" if value else "关闭"


class FilePlan(NamedTuple):
    roots: list[str]
    upload: str
    node: str
    pins: dict[str, str]


def file_plan(cwd, roots, upload):
    return FilePlan(roots, upload, listener_node(), _file_roots(cwd, roots, upload))


def ask_file_plan(cwd, name, row, mode):
    print(f"加密文件 · {name} · {cwd!r} · {FILE_LABELS[mode]}")
    print("仅开放指定的已有目录。单独输入 . 将允许读取整个项目内的可访问文件。")
    previous = json.loads(row["file_dirs"]) if row and row["file_epoch"] else []
    hint = f"回车沿用 {previous!r}" if previous else "回车取消"
    raw = input(f"只读相对目录，逗号分隔，例如 results,logs（{hint}）  ").strip()
    roots = [v.strip() for v in re.split("[,，]", raw) if v.strip()] if raw else previous
    if not roots:
        return None
    upload = ""
    if mode == "upload":
        default = row["file_upload"] if row and row["file_epoch"] else ""
        hint = f"回车沿用 {default!r}" if default else "回车取消"
        upload = input(f"独立的已有上传子目录，仅新增，例如 uploads（{hint}）  ").strip() or default
        if not upload:
            return None
    return file_plan(cwd, roots, upload)


def review_permissions(cfg, name, cwd, old, new, rotate, plan=None):
    print(f"确认变更 · {cfg[2]} / {name} · 仅限 {cwd!r} · 同步至 {cfg[0]}")
    for field, title in PERMISSIONS.items():
        if old[field] != new[field]:
            print(
                f"  {title}  {permission_label(field, old[field])} → {permission_label(field, new[field])}"
            )
    if old["files"] != new["files"] or plan:
        print(f"  加密文件  {FILE_LABELS[old['files']]} → {FILE_LABELS[new['files']]}")
        if old["files"]:
            print("将撤销本项目的旧文件配对，已下载的副本不受影响。")
    if plan:
        print(f"  节点 {plan.node[:12]} · 只读目录 {plan.roots!r}")
        if plan.upload:
            print(f"  上传目录 {plan.upload!r} 可读取和新增，不可覆盖或删除。")
        print("保存后请用一次性文件配对码在自己的浏览器中配对。")
    if rotate or not new["sync"]:
        print(
            "旧绑定、验证码和附件引用将失效。加密文件授权和配对将清除。请等待进行中的任务结束后再操作。"
        )
    if old["prefix"] and not new["prefix"]:
        print("撤销前缀授权不会删除 Codex 已保存的用户级规则。")
    if not new["sync"]:
        print("撤销本机授权不会删除已上传内容或停止已开始的 Codex 任务。")
    else:
        print("项目简称和最终回答会同步，服务器管理员和收件箱读者能查看。勿在敏感目录开启。")
        if new["prompt"]:
            print("电脑输入可能暂存并实时上传，每轮最多 4000 字。")
        if new["progress"]:
            print("每轮最多 12 条公开进展和工具类别，每条最多 180 字，可能包含项目内容。")
        if new["history"]:
            print("手机可查找本目录的历史标题、时间和回答。")
            if new["prompt"]:
                print("也可读取提问预览和历史输入，包括以前未上传或已从云端删除的输入。")
        if new["media"]:
            print("手机可按需读取回答链接指向的本目录及子目录内的图片和 PDF 原件，最大 8 MiB。")
        if new["reply"]:
            print("追问、追加和新建可能产生模型费用。")
            if new["inherit"]:
                print(
                    "原会话可写文件、执行命令、联网甚至完全访问，可能无需审批。请核对 MCP 和 Hook。"
                )
                print("继承项目需在手机验证项目验证码，包括新建只读对话。")
            else:
                print("追问仅允许只读、沙箱无网络且人工审批的原会话。")
        if new["create"]:
            print("新建需 v0.9 云端与桥接。设备会同步可选模型和推理强度，手机可启动独立会话。")
            print("新会话使用无网络沙箱，按需请求人工审批。关闭新建不影响已有会话的追问权限。")
            if new["create"] == "workspace":
                print("预授权新会话在项目内写文件、运行命令。请仅在受信任项目启用。")
        if new["resume"] and (old["resume"] != new["resume"] or rotate):
            print(f"允许节点 {node_label()} 在收到新追问时恢复已卸载的原会话，保留其上下文。")
            print("恢复仅限仍可追问的原会话。按本次选择重设沙箱，禁用沙箱网络，按需人工审批。")
            if new["resume"] == "workspace":
                print("明确允许恢复后写入项目并运行命令，包括曾只读的会话。")
    confirm = "SAVE"
    if new["inherit"] and not old["inherit"]:
        confirm = "INHERIT"
    if any(new[k] == "workspace" and old[k] != "workspace" for k in ("create", "resume")):
        confirm = "WRITE"
    if input(f"应用以上变更请输入 {confirm}，其他输入取消  ") != confirm:
        return False
    if new["desktop_steer"] and not old["desktop_steer"]:
        print("允许已验证的手机向本项目正在执行的电脑原回合追加文字，将沿用该回合的实际权限。")
        if input("确认电脑回合追加请输入 LIVE，其他输入取消全部变更  ") != "LIVE":
            return False
    if new["interrupt"] and not old["interrupt"]:
        print("持有项目验证码的手机可停止此目录正在跟踪的手机或电脑回合，可能留下部分修改。")
        if input("接受上述范围请输入 STOP，其他输入取消全部变更  ") != "STOP":
            return False
    if new["approval"] and not old["approval"]:
        print(f"再次确认手机审批 · {name} · 仅限 {cwd!r} · 同步至 {cfg[0]}")
        print("审批时会向云端发送命令或补丁原文，可能包含密钥和敏感数据，服务器管理员可读取。")
        print("持有项目验证码的手机可人工批准单次操作，包括在沙箱外执行命令。只对可信项目开启。")
        if input("接受以上风险并授权手机审批请输入 APPROVE，其他输入取消全部变更  ") != "APPROVE":
            return False
    if new["prefix"] and not old["prefix"]:
        print(f"再次确认手机批准永久命令前缀 · {name} · {cwd!r}")
        print("持有项目验证码的手机可批准将命令前缀写入 Codex 用户级规则，可能影响其他项目。")
        print("以后匹配该前缀的命令可能无需审批。撤销前缀授权不会删除 Codex 已保存的用户级规则。")
        if input("接受以上风险请输入 PREFIX，其他输入取消全部变更  ") != "PREFIX":
            return False
    return plan is None or input("确认以上文件目录请输入 FILES，其他输入取消全部变更  ") == "FILES"


def add_create_grant(db, profile, scope, access):
    count = db.execute(
        "SELECT count(*) FROM projects JOIN create_grants USING(scope) WHERE profile=?",
        (profile,),
    ).fetchone()[0]
    require(count < 50, "本设备已授权 50 个新建项目，请先停用不用的项目。")
    db.execute("INSERT INTO create_grants VALUES(?,?,?)", (scope, uuid4().hex, access))
    db.execute("INSERT OR IGNORE INTO create_advertised VALUES(?)", (profile,))


def write_permissions(db, profile, cwd, name, row, old, new, rotate):
    if row and (rotate or not new["sync"]):
        db.execute("DELETE FROM projects WHERE scope=?", (row["scope"],))
        row, old = None, permission_settings(None)
    if not new["sync"]:
        return
    if row is None:
        scope = uuid4().hex
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?,?,?)",
            (scope, profile, cwd, name, new["reply"], new["steer"]),
        )
        if new["inherit"]:
            db.execute(
                "INSERT INTO inherited_grants VALUES(?,?)",
                (scope, "anp_" + secrets.token_urlsafe(18)),
            )
    else:
        scope = row["scope"]
        db.execute(
            "UPDATE projects SET reply=?, steer=? WHERE scope=?",
            (new["reply"], new["steer"], scope),
        )
    # Keep untouched epochs, pending prompts and file references intact.
    for field in (
        "prompt",
        "progress",
        "history",
        "media",
        "create",
        "resume",
        "approval",
        "prefix",
        "interrupt",
        "desktop_steer",
    ):
        if old[field] == new[field]:
            continue
        if old[field]:
            db.execute(f"DELETE FROM {field}_grants WHERE scope=?", (scope,))
        if not new[field]:
            continue
        if field == "media":
            require_no_files(scope, db)
        if field == "history":
            add_history_grant(db, profile, scope)
        elif field == "create":
            add_create_grant(db, profile, scope, new[field])
        elif field == "resume":
            db.execute(
                "INSERT INTO resume_grants VALUES(?,?,?,?)",
                (scope, uuid4().hex, node_label(), new[field]),
            )
        elif field == "progress":
            db.execute("INSERT INTO progress_grants VALUES(?)", (scope,))
        elif field == "prefix":
            db.execute(
                "INSERT OR REPLACE INTO prefix_grants VALUES(?,?,?)",
                (scope, row["approval_epoch"], uuid4().hex),
            )
        else:
            db.execute(f"INSERT INTO {field}_grants VALUES(?,?)", (scope, uuid4().hex))
    return scope


def rotates_binding(old, new):
    return old["sync"] and (new["inherit"] != old["inherit"] or (old["reply"] and not new["reply"]))


def save_permissions(cfg, cwd, name, row, new, *, revoke_create=False):
    old = permission_settings(row)
    if new == old:
        print("授权未变化。")
        return False
    require(
        new["reply"] or not (new["steer"] or new["inherit"] or new["create"] or new["resume"]),
        "请先授权手机追问。",
    )
    require(
        "workspace" not in (new["create"], new["resume"]) or new["inherit"],
        "项目写入需要先明确授权继承电脑权限。",
    )
    require(
        not new["desktop_steer"]
        or (new["sync"] and new["steer"] and new["inherit"] and new["reply"]),
        "电脑回合追加需要手机追问、追加和继承电脑权限。",
    )
    require(
        not new["interrupt"] or (new["sync"] and new["reply"] and new["inherit"]),
        "停止当前回合需要同步全文、手机追问和继承电脑权限。",
    )
    require(
        not new["approval"] or (new["sync"] and new["reply"] and new["inherit"]),
        "手机审批需要同步全文、手机追问和继承电脑权限。",
    )
    require(
        not new["prefix"] or (old["approval"] and new["approval"]),
        "永久命令前缀需要先开启并保存 A 手机审批。",
    )
    require(
        new["files"] in FILE_LABELS and (not new["files"] or (new["sync"] and not new["media"])),
        "加密文件需要开启同步全文并关闭旧版附件。",
    )
    rotate = rotates_binding(old, new)
    replace_files = old["files"] != new["files"] or (rotate and bool(old["files"]))
    plan = None
    if revoke_create:
        require(new == dict(old, create=None), "仅允许撤销新建对话。")
    else:
        require_private_terminal("请在交互终端核对并保存授权。")
        if replace_files and new["files"]:
            try:
                plan = ask_file_plan(cwd, name, row, new["files"])
            except FileAccessError as exc:
                print(f"{exc} 未修改授权。请按 S 重试或用 G 调整文件权限。")
                return False
            if plan is None:
                print("已取消，未修改授权。可按 G 单独调整文件权限。")
                return False
        if not review_permissions(cfg, name, cwd, old, new, rotate, plan):
            print("已取消，未修改授权。")
            return False
    require(configuration() == cfg, "发送端配置已变化，请重新核对。")
    if new["inherit"] and not old["inherit"]:
        require(
            post(cfg, {"action": "policy", "project": name}).get("supports_inherit") is True,
            "服务器不支持继承电脑权限，请先升级。",
        )
    profile = profile_id(cfg)
    removed, code = [], None
    with mobile_db(create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg
            and management_row(db, profile, cwd) == row
            and (row is not None or project_name(Path(cwd), db, profile) == name),
            "项目授权或账户已更改，请核对后重试。",
        )
        if any(new[k] and new[k] != old[k] for k in new):
            path = Path(cwd)
            require(path.is_dir() and path.resolve(strict=True) == path, "目录已变化，请重新核对。")
        # Pairing, directory pins, the chat binding and all grants commit together.
        # A failed validation or pairing must leave the previous scope usable.
        if replace_files and old["files"]:
            removed = remove_file_grant(db, row["scope"])
        scope = write_permissions(db, profile, cwd, name, row, old, new, rotate)
        if plan:
            require_private_terminal()
            install_file_grant(db, scope, cwd, plan)
            code = issue_file_code(db, scope)
    if removed:
        file_revoke(cfg, removed)
    if old["media"] and (rotate or not new["media"]):
        stop_media(cfg, row)
    if old["progress"] and (rotate or not new["progress"]):
        stop_progress(cfg, row)
    print("已保存本机授权。已上传内容不受影响。")
    if code:
        show_file_code(code, from_menu=True)
    if new["inherit"] and not old["inherit"]:
        print("请在管理菜单按 K 查看项目验证码。仅在自己的手机输入，勿发给 Codex 或他人。")
    if new["interrupt"] and not old["interrupt"]:
        print(
            "请运行最新版 Bridge。要停止电脑回合，还需安装并信任 hooks prompts，输入同步可保持关闭。"
        )
    if new["approval"] and not old["approval"]:
        print(
            "原生审批需在同节点启动新版 Bridge。可运行 agentnote-client hooks approvals 安装兼容回退，重启 Codex 后在 /hooks 核对并信任。"
        )
    return True


def select_project(profile, home):
    choices = [home]
    print(f"1  当前目录  {home!r}")
    with mobile_db() as db:
        if db is not None:
            for item in project_rows(db, profile):
                if item["cwd"] != home:
                    choices.append(item["cwd"])
                    print(f"{len(choices)}  {item['project']}  {item['cwd']!r}")
    index = input("切换到项目编号，回车取消  ").strip()
    if re.fullmatch("[1-9][0-9]{0,6}", index) and int(index) <= len(choices):
        return choices[int(index) - 1]
    return None


def quota_file(cfg):
    return config_file().with_name(f"quota-{profile_id(cfg)}-{node_label()}")


MENU_GROUPS = (("内容同步", "12378"), ("对话操作", "4590"), ("权限与审批", "6afxl"))
MENU_KEYS = "".join(keys for _, keys in MENU_GROUPS)
MENU_FIELDS = dict(zip("1234567890afxl", PERMISSIONS, strict=True))
MENU_HINTS = {
    "1": "同步最终回答。关闭会一并撤销本项目的其他权限。",
    "2": "将电脑端输入的提问同步到手机。",
    "3": "在手机上查看本轮进度和工具活动。",
    "7": "允许手机按需查询该项目的历史对话。",
    "8": "旧版附件通道。使用加密文件请按 G。",
    "4": "在手机上继续电脑端的原对话。",
    "5": "手机发起的回合可追加说明。电脑回合另需 L。",
    "l": "向电脑发起的运行中回合追加指令。需开启 4、5、6。",
    "9": "切换新对话权限。项目写入需开启继承电脑权限。",
    "0": "允许在当前节点恢复原会话。需开启手机追问。",
    "6": "手机操作可继承电脑权限，可能超出项目目录。",
    "a": "仅审批单次请求。需开启 4 和 6 并信任审批 Hook。",
    "f": "需先保存 A。永久命令规则可能影响其他项目。",
    "x": "仅停止指定回合。独立后台任务可能继续运行。",
}


def menu_text(text, limit):
    result = ""
    for char in text:
        if not char.isprintable():
            char = "?"
        limit -= 1 if char.isascii() else 2
        if limit < 0:
            return result + "…"
        result += char
    return result


PRESETS = ("仅接收通知", "日常使用", "完整交互")
PRESET_DESCRIPTIONS = (
    "同步最终回答，关闭加密文件和远程操作，旧附件不变。",
    "文件只读，可看进展、查历史、追问和追加手机回合。",
    "文件只读与上传、电脑回合追加、项目写入、审批和停止。",
)
HOME_SECTIONS = (
    ("快速配置", ("preset",)),
    ("消息与对话", ("messages", "chat", "sessions", "history")),
    ("远程控制", ("inherit", "approval", "interrupt")),
    ("文件与设备", ("files", "quota")),
    ("更多", ("advanced",)),
)
HOME_KEYS = tuple(key for _, keys in HOME_SECTIONS for key in keys)
HOME_LABELS = (
    "一键预设",
    "消息同步",
    "手机对话",
    "会话管理",
    "历史记录",
    "执行权限",
    "手机审批",
    "手机停止任务",
    "加密文件管理",
    "Codex 账号与额度",
    "高级设置",
)
HOME_TIPS = (
    "选择预设后先预览，按 S 核对变更并确认保存。",
    "切换仅回答、回答与进展、全部同步。关闭同步请到高级设置。",
    "同时控制追问和运行时追加。关闭时撤销依赖追问的权限。",
    "同时设置新建和恢复会话。分开授权请进入高级设置。",
    MENU_HINTS["7"],
    MENU_HINTS["6"],
    "切换单次审批。永久命令前缀需在高级设置中单独授权。",
    MENU_HINTS["x"],
    "按 G 调整只读或上传。保存后可管理目录和设备配对。",
    "本机所有项目共用此开关。更改前单独确认。",
    "逐项调整 14 项权限，保留当前草稿。",
)


def preset_values(index, current):
    draft = permission_settings(None)
    draft.update(sync=True, media=current["media"] if index == 0 else False)
    if index:
        draft.update(
            files="readonly",
            prompt=True,
            progress=True,
            reply=True,
            steer=True,
            history=True,
            create="readonly",
            resume="readonly",
        )
    if index == 2:
        draft.update(
            files="upload",
            desktop_steer=True,
            inherit=True,
            approval=True,
            interrupt=True,
            create="workspace",
            resume="workspace",
        )
    return draft


def matched_preset(current):
    return next((i for i in range(3) if current == preset_values(i, current)), None)


def home_values(new, quota):
    selected = matched_preset(new)
    messages = {(False, False): "仅回答", (False, True): "回答与进展", (True, True): "全部同步"}
    return [
        PRESETS[selected] if selected is not None else "自定义",
        messages.get((new["prompt"], new["progress"]), "自定义") if new["sync"] else "关闭",
        "追问与双端追加"
        if new["desktop_steer"]
        else "追问与手机追加"
        if new["steer"]
        else "仅追问"
        if new["reply"]
        else "关闭",
        CREATE_LABELS[new["create"]] if new["create"] == new["resume"] else "自定义",
        permission_label("history", new["history"]),
        "继承电脑" if new["inherit"] else "只读" if new["reply"] else "未启用",
        "含永久前缀" if new["prefix"] else "单次审批" if new["approval"] else "关闭",
        permission_label("interrupt", new["interrupt"]),
        FILE_LABELS[new["files"]],
        "开启" if quota else "关闭",
        "14 项权限",
    ]


def cycle_home(focus, old, new):
    if focus == "messages":
        if not new["sync"]:
            new["sync"] = True
        else:
            modes = {(False, False): (False, True), (False, True): (True, True)}
            new["prompt"], new["progress"] = modes.get(
                (new["prompt"], new["progress"]), (False, False)
            )
    elif focus == "chat":
        if new["reply"] and not new["steer"]:
            return toggle_menu_item("5", old, new)
        error = toggle_menu_item("4", old, new)
        if not error and new["reply"]:
            new["steer"] = True
        return error
    elif focus == "sessions":
        if new["create"] != new["resume"]:
            return "新建与恢复权限不同，请在高级设置中分别调整。"
        error = toggle_menu_item("9", old, new)
        if not error:
            new["resume"] = new["create"]
        return error
    else:
        return toggle_menu_item(
            {"history": "7", "inherit": "6", "approval": "a", "interrupt": "x"}[focus], old, new
        )


def menu_color(text, code, color):
    return f"\033[{code}m{text}\033[0m" if color else text


def hook_registered(entries, event):
    if not isinstance(entries.get(event), list):
        return False
    expected = group(event)["hooks"][0]["command"]
    return any(
        isinstance(h, dict) and h.get("command") == expected
        for item in entries[event]
        if isinstance(item, dict) and isinstance(item.get("hooks"), list)
        for h in item["hooks"]
    )


def local_bridge_status():
    state = bridge_state()
    if state is None:
        return "未运行"
    if not state:
        return "待核对"
    if (
        state.get("ticket")
        and read(config_file().with_name("bridge.stop")) == state["ticket"].encode()
    ):
        return "退出中"
    return "运行中" if state.get("version") == CLIENT_VERSION else "旧版本"


def local_hook_status(saved):
    entries = parse(read(HOOKS))["hooks"]
    if not hook_registered(entries, "Stop"):
        return "未注册"
    if any(saved[k] for k in ("prompt", "progress", "interrupt")) and not all(
        hook_registered(entries, e) for e in PROMPT_EVENTS
    ):
        return "缺配置"
    return "已注册"


def local_codex_status():
    try:
        with daemon() as conn:
            LocalCodex(conn, None).initialize()
        return "已连接"
    except DaemonOffline:
        return "未运行"


def service_status(url):
    try:
        code, data = api(url, "/api/version")
    except (OSError, http.client.HTTPException):
        return "未连接"
    if code != 200 or not isinstance(data.get("version"), str):
        return "无响应"
    return "可访问" if compatible_service(data["version"]) else "不兼容"


class MenuStatus:
    """Read-only probes use saved grants. Only the UI thread writes to the terminal."""

    def __init__(self, cfg, saved):
        self.probes = (
            local_bridge_status,
            local_codex_status,
            lambda: local_hook_status(saved),
            lambda: service_status(cfg[0]),
        )
        self.results = ["检查中"] * 4
        self.workers = {}
        self.refresh_at = 0

    def probe(self, index):
        try:
            result = self.probes[index]()
        except (TypeError, AttributeError, *BRIDGE_ERRORS):
            result = "待核对"
        self.results[index] = result

    def refresh(self, force=False):
        now = time.monotonic()
        if now >= self.refresh_at or (force and now >= self.refresh_at - 29):
            self.refresh_at = now + 30
            for i in range(4):
                if i in self.workers and self.workers[i].is_alive():
                    continue
                self.results[i] = "检查中"
                self.workers[i] = threading.Thread(target=self.probe, args=(i,), daemon=True)
                self.workers[i].start()
        return tuple(self.results)

    def wait(self, fd, shown):
        while tuple(self.results) == shown and time.monotonic() < self.refresh_at:
            timeout = 0.12 if "检查中" in shown else max(0, self.refresh_at - time.monotonic())
            if select.select([fd], [], [], timeout)[0]:
                return True
        return False


def status_line(values, width, color):
    cells = []
    for title, value in zip(("Bridge", "Codex", "Hook", "服务器"), values, strict=True):
        code = (
            "32"
            if value in ("运行中", "已连接", "已注册", "可访问")
            else "90"
            if value == "检查中"
            else "31"
            if value in ("未连接", "无响应", "不兼容")
            else "33"
        )
        mark = {"32": "●", "90": "○", "31": "×", "33": "!"}[code]
        cells.append(menu_color(mark + " " + title + " " + value, code, color))
    return "  " + (" " * min(5, (width - 63) // 3)).join(cells)


def grouped_frame(cfg, name, cwd, old, new, focus, message, width, color, quota, status=None):
    def paint(text, code):
        return menu_color(text, code, color)

    def section(title):
        return paint("  ── " + title + " " + "─" * (width - 10 - len(title) * 2), "90")

    preset = isinstance(focus, int)
    count = sum(old[k] != new[k] for k in old)
    badge = paint(f"● {count} 项未保存", "1;33") if count else paint("已保存", "90")
    lines = [
        paint("  AgentNote", "1;36")
        + "  /  "
        + ("一键预设" if preset else "项目设置")
        + "    "
        + badge,
        paint("  " + menu_text(f"{cfg[2]} / {name}   {cwd}", width - 5), "90"),
    ]
    if preset:
        selected = matched_preset(new)
        lines.extend(["", section("选择配置")])
        for i, description in enumerate(PRESET_DESCRIPTIONS):
            label = ("❯ " if i == focus else "  ") + f"[{i + 1}]  " + PRESETS[i]
            if i == 1:
                label += "  ·  推荐"
            lines.extend(
                [
                    paint(label, "1;36" if i == focus else "1")
                    + (paint("    ● 当前", "32") if selected == i else ""),
                    paint("       " + description, "90"),
                    "",
                ]
            )
        draft = preset_values(focus, new)
        delta = sum(draft[k] != new[k] for k in new)
        lines += [
            section("应用预览"),
            paint(
                f"  {delta} 项权限将变化" if delta else "  与当前配置一致", "33" if delta else "32"
            ),
        ]
        changes = []
        if new["files"] != draft["files"]:
            changes.append(f"加密文件 → {FILE_LABELS[draft['files']]}")
        for field, label in PERMISSIONS.items():
            if draft[field] != new[field]:
                short = {
                    "approval": "单次审批",
                    "prefix": "永久前缀",
                    "interrupt": "停止任务",
                    "inherit": "继承权限",
                }.get(field, label)
                item = f"{short} → {permission_label(field, draft[field])}"
                if field == "desktop_steer":
                    changes.insert(0, item)
                else:
                    changes.append(item)
        if not changes:
            changes.append("无需修改")
        if len(changes) > 6:
            changes = changes[:5] + [f"另有 {delta - 5} 项，按 S 查看全部"]
        for i in range(0, 6, 2):
            pair = changes[i : i + 2]
            left = pair[0] if pair else ""
            lines.append(
                "  "
                + left
                + " " * (31 - sum(1 if c.isascii() else 2 for c in left))
                + (pair[1] if len(pair) == 2 else "")
            )
        unpair = old["files"] and (rotates_binding(old, draft) or old["files"] != draft["files"])
        lines += [
            paint(
                "  更改文件权限或项目绑定将撤销旧文件配对。"
                if unpair
                else "  回车应用后，按 G 调整文件，按 H → L 调整电脑回合追加。",
                "33" if unpair else "90",
            ),
            paint(
                "  将关闭已有的永久前缀授权。"
                if new["prefix"]
                else "  应用只更新草稿，保存时仍需确认。",
                "33" if new["prefix"] else "36",
            ),
            "",
            "  ↑↓ 选择    Enter 应用到草稿    Esc 返回",
        ]
        return lines
    lines.append(status_line(status or ("检查中",) * 4, width, color))
    values = home_values(new, quota)
    original = home_values(old, quota)
    for title, keys in HOME_SECTIONS:
        if title != "更多":
            lines.append(section(title))
        for key in keys:
            index = HOME_KEYS.index(key)
            label = HOME_LABELS[index]
            value = values[index]
            active = focus == key
            link = key in ("advanced", "preset", "files", "quota")
            text = ("❯ " if active else "  ") + label
            pad = width - 30 - sum(1 if c.isascii() else 2 for c in label)
            muted = value in ("关闭", "未启用") or key == "advanced"
            state = ("  " if key == "advanced" else "○ " if muted else "● ") + value
            row = paint(text + " " * pad, "1;36" if active else "0") + paint(
                state, "90" if muted else "32"
            )
            if link:
                row += paint("  ›", "36")
            if value != original[index]:
                row += paint("  *", "33")
            lines.append(row)
    hints = []
    if status:
        if status[0] not in ("运行中", "检查中"):
            hints.append("按 D 检查桥接")
        if status[1] not in ("已连接", "检查中"):
            hints.append("检查 Codex 服务")
        if status[2] not in ("已注册", "检查中"):
            hints.append("按 D 查看缺少的 Hook")
        if status[3] not in ("可访问", "检查中"):
            hints.append("核对服务版本" if status[3] == "不兼容" else "检查网络和服务器地址")
    if len(hints) > 2:
        hints = ["按 D 检查本机配置", "核对 Codex 服务和网络连接"]
    lines += [
        paint("  " + " · ".join(hints) + " · 按 U 复查", "33") if hints else "",
        paint(
            "  " + menu_text(message or HOME_TIPS[HOME_KEYS.index(focus)], width - 5),
            "33" if message else "36",
        ),
        paint("  U 刷新   D 诊断   P 预设   H 高级   T 项目   K 验证码   ? 帮助", "90"),
        paint("  ↑↓ 选择   Enter 进入   Space 切换   S 保存   R 重置   Q 退出", "1"),
    ]
    return lines


def menu_frame(cfg, name, cwd, old, new, focus, message, width, color):
    def paint(text, code):
        return f"\033[{code}m{text}\033[0m" if color else text

    changed = sum(old[k] != new[k] for k in old)
    badge = paint(f"● {changed} 项未保存", "1;33") if changed else paint("已保存", "90")
    lines = [
        paint("  AgentNote", "1;36") + "  /  高级设置    " + badge,
        paint("  " + menu_text(f"{cfg[2]} / {name}   {cwd}", width - 5), "90"),
    ]
    for title, keys in MENU_GROUPS:
        lines.append(paint("  ── " + title + " " + "─" * (width - 10 - len(title) * 2), "90"))
        for key in keys:
            field = MENU_FIELDS[key]
            value = new[field]
            label = "手机单次审批" if field == "approval" else PERMISSIONS[field]
            state = ("● " if value else "○ ") + permission_label(field, value)
            edited = value != old[field]
            active = key == focus
            lead = "❯ " if active else "  "
            title = lead + "[" + key.upper() + "]  " + label
            # Leave room for the longest state even on an 80-column SSH terminal.
            padding = " " * (width - 29 - sum(1 if c.isascii() else 2 for c in label))
            row = paint(title + padding, "1;36" if active else "0")
            row += paint(state, "32" if value else "90") + " " * (
                8 - 2 * len(permission_label(field, value))
            )
            if edited:
                row += paint("  * 已修改", "33")
            lines.append(row)
    lines.extend(
        [
            paint(
                "  " + menu_text(message or MENU_HINTS[focus], width - 5), "33" if message else "36"
            ),
            paint("  Esc 返回主界面   P 预设   G 加密文件   ? 帮助", "90"),
            paint("  ↑↓ 选择   ←→ 分组   Space 切换   S 保存   R 重置   Q 退出", "1"),
        ]
    )
    return lines


def menu_key(fd):
    key = os.read(fd, 1)
    if not key or key == b"\x04":
        return "q"
    if key != b"\x1b":
        return key.decode("ascii", "ignore").lower()
    if not select.select([fd], [], [], 0.12)[0]:
        return "esc"
    if os.read(fd, 1) not in (b"[", b"O"):
        return ""
    for _ in range(16):
        if not select.select([fd], [], [], 0.12)[0]:
            break
        code = os.read(fd, 1)
        if b"@" <= code <= b"~":
            return {b"A": "up", b"B": "down", b"C": "right", b"D": "left"}.get(code, "")
    return ""


def toggle_menu_item(key, old, new):
    if key == "x" and not (new["reply"] and new["inherit"]):
        return "请先开启 4 手机追问和 6 继承电脑权限。"
    if key == "f" and not (old["approval"] and new["approval"]):
        return "请先开启并保存 A 手机审批。"
    return toggle_permission(new, MENU_FIELDS[key])


def menu_action(cfg, name, cwd, old, new, focus, *, warning=""):
    size = shutil.get_terminal_size()
    if (
        not sys.stdin.isatty()
        or not sys.stdout.isatty()
        or not os.isatty(0)
        or not os.isatty(1)
        or os.getenv("TERM") == "dumb"
        or size.columns < 68
        or size.lines < 23
        or (sys.stdout.encoding or "").lower() not in ("utf8", "utf-8")
    ):
        permission_menu(cfg, name, cwd, old, new)
        if warning:
            print(warning)
        return input("数字可多选   S 保存   R 重置   Q 退出项目设置  ").strip().lower(), focus
    quota = quota_file(cfg).is_file()
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    message = warning
    previous = 0
    monitor = MenuStatus(cfg, old)
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        print("\033[?25l", end="")
        while True:
            advanced = focus in MENU_FIELDS
            preset = isinstance(focus, int)
            args = (
                cfg,
                name,
                cwd,
                old,
                new,
                focus,
                message,
                min(size.columns, 88),
                "NO_COLOR" not in os.environ,
            )
            status = monitor.refresh() if not advanced and not preset else None
            lines = menu_frame(*args) if advanced else grouped_frame(*args, quota, status)
            if previous:
                print(f"\033[{previous}A", end="")
            print("\r\033[2K" + "\n\r\033[2K".join(lines), end="", flush=True)
            previous = len(lines) - 1
            if status and not monitor.wait(fd, status):
                continue
            key = menu_key(fd)
            if key == "u" and status:
                monitor.refresh(force=True)
                continue
            message = ""
            if key == "q":
                return "q", focus
            if key == "esc":
                if advanced or preset:
                    focus = "advanced" if advanced else "preset"
                    continue
                return "q", focus
            if preset:
                if key in ("up", "down", "left", "right"):
                    focus = (focus + (1 if key in ("down", "right") else -1)) % 3
                elif key in ("1", "2", "3"):
                    focus = int(key) - 1
                elif key in ("\r", "\n"):
                    new.update(preset_values(focus, new))
                    focus = "preset"
                    message = "预设已载入草稿。按 S 核对后保存，或按 R 撤销。"
                continue
            if key in ("up", "down"):
                keys = MENU_KEYS if advanced else HOME_KEYS
                focus = keys[(keys.index(focus) + (1 if key == "down" else -1)) % len(keys)]
            elif key in ("left", "right"):
                groups = MENU_GROUPS if advanced else HOME_SECTIONS
                group = next(i for i, (_, keys) in enumerate(groups) if focus in keys)
                focus = groups[(group + (1 if key == "right" else -1)) % len(groups)][1][0]
            elif key == "r":
                new.update(old)
            elif key == "p" or (focus == "preset" and key in (" ", "\r", "\n")):
                selected = matched_preset(new)
                focus = 1 if selected is None else selected
            elif key == "h" or (focus == "advanced" and key in (" ", "\r", "\n")):
                focus = "advanced" if advanced else "1"
            elif not advanced and focus in ("files", "quota") and key in (" ", "\r", "\n"):
                return ("g" if focus == "files" else "v"), focus
            elif key in MENU_FIELDS or (advanced and key == " "):
                focus = focus if key == " " else key
                message = toggle_menu_item(focus, old, new)
            elif not advanced and key == " ":
                message = cycle_home(focus, old, new)
            elif key and key in "stgkdv?":
                return key, focus
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, saved)
        print("\033[0m\033[?25h", flush=True)


def permission_menu(cfg, name, cwd, old, new):
    print(f"\nAgentNote  /  {cfg[2]}  /  {name}")
    print(f"{cwd!r} → {cfg[0]}")
    groups = (
        ("内容同步", "12378"),
        ("对话操作", "4590"),
        ("权限与审批", "6AFXL"),
    )
    fields = dict(zip("1234567890AFXL", PERMISSIONS, strict=True))
    wide = shutil.get_terminal_size().columns >= 72
    for group, keys in groups:
        print(f"── {group}")
        cells = []
        for key in keys:
            field = fields[key]
            marker = "*" if old[field] != new[field] else " "
            state = permission_label(field, new[field])
            label = PERMISSIONS[field]
            cells.append(f"{marker}[{key}] {state}{'  ' if len(state) == 2 else ''}  {label}")
        step = 2 if wide else 1
        for i in range(0, len(cells), step):
            left = cells[i]
            if wide and i + 1 < len(cells):
                left += (
                    " " * max(2, 38 - len(left) - sum(ord(c) > 127 for c in left)) + cells[i + 1]
                )
            print(left)
    changes = sum(old[k] != new[k] for k in new)
    print("── 工具")
    print(f" T 切换项目   P 预设   G 加密文件 [{FILE_LABELS[new['files']]}]   K 验证码")
    state = "开" if quota_file(cfg).is_file() else "关"
    print(f" D 诊断   V 本机额度同步 [{state}]   ? 帮助")
    if changes:
        print(f" * {changes} 项未保存")


def manage_permissions(mode=None):
    if mode != "off":
        require_private_terminal("请直接在交互终端管理项目授权，不要重定向或记录输出。")
    cfg = configuration()
    profile = profile_id(cfg)
    home = cwd = str(Path.cwd().resolve(strict=True))
    while True:
        require(configuration() == cfg, "发送端配置已变化，请重新核对。")
        with mobile_db() as db:
            row = management_row(db, profile, cwd) if db is not None else None
            name = row["project"] if row else project_name(Path(cwd), db, profile)
        old = permission_settings(row)
        if mode:
            require(row is not None, "请先授权此项目。")
            new = dict(old, create=None if mode == "off" else mode)
            save_permissions(cfg, cwd, name, row, new, revoke_create=mode == "off")
            return
        new = old.copy()
        focus = "preset"
        warning = ""
        if old["files"] and row["file_node"] != listener_node():
            warning = "文件已绑定其他节点。请回原节点使用，或按 G 重新授权。"
        while True:
            action, focus = menu_action(cfg, name, cwd, old, new, focus, warning=warning)
            if action == "v":
                path = quota_file(cfg)
                print(f"本机节点 {node_label()} · 对所有项目生效，单独保存，Q 不撤销。")
                enabled = path.is_file()
                if not enabled:
                    print("向中转和本收件箱读者显示邮箱首字符、套餐、剩余额度和重置时间。")
                verb = "关闭" if enabled else "开启"
                if input(f"输入 Y 确认{verb}，回车取消  ").strip().lower() == "y":
                    if enabled:
                        path.unlink(missing_ok=True)
                    else:
                        atomic(path, b"1")
                    print(f"额度同步已{verb}，下次桥接上报生效。")
                continue
            if action == "?":
                if old["resume"]:
                    print(f"已授权恢复节点 {row['resume_node']}，本机 {node_label()}。")
                print("9 和 0 需开启追问，可切换关闭 / 只读。开启 6 后可选项目写入。")
                print("A 需开启 4 和 6，并单独安装和信任同步审批 Hook。")
                print("F 需先开启并保存 A。永久命令前缀可能影响其他项目。")
                print("X 需开启 4 和 6，仅中断指定回合，独立后台任务可能仍在运行。")
                print(
                    "L 允许向电脑回合追加，需开启 4、5、6。自动跟踪需信任 hooks prompts，也可手动连接历史对话。"
                )
                print("G 调整加密文件，S 保存时确认目录。保存后用 G 添加设备或更改范围。")
                print("V 仅控制本机账号摘要。手机端在设置中查看 Codex 账号与额度。")
                continue
            if action == "q":
                return
            if action == "r":
                new = old.copy()
            elif action == "s":
                if save_permissions(cfg, cwd, name, row, new):
                    break
            elif action == "p":
                for i, label in enumerate(PRESETS):
                    print(f"  {i + 1} {label} · {PRESET_DESCRIPTIONS[i]}")
                preset = input("选择预设载入草稿，回车取消  ").strip()
                if preset in ("1", "2", "3"):
                    new = preset_values(int(preset) - 1, new)
            elif action == "g":
                if not new["sync"]:
                    print("请先用 1 开启同步全文。")
                    continue
                if new != old:
                    choice = input("文件草稿　1 只读　2 只读与上传　4 关闭　回车返回  ").strip()
                    if choice in ("1", "2", "4"):
                        new["files"] = {"1": "readonly", "2": "upload", "4": None}[choice]
                        if new["files"]:
                            new["media"] = False
                    elif choice == "3":
                        print("请先保存项目设置，再添加配对。")
                    continue
                action = input(
                    "加密文件　1 只读　2 只读与上传　3 添加配对　4 关闭　回车查看当前授权  "
                ).strip()
                file_mode = {"1": "readonly", "2": "upload", "3": "pair", "4": "off"}.get(
                    action, "status"
                )
                roots, upload = [], ""
                if file_mode in ("readonly", "upload"):
                    roots = [
                        v.strip()
                        for v in input(
                            "允许读取的相对子目录，用逗号分隔，例如 results,logs  "
                        ).split(",")
                        if v.strip()
                    ]
                    if file_mode == "upload":
                        upload = input("仅允许新增文件的已有子目录，例如 uploads  ").strip()
                file_command(
                    cfg,
                    row,
                    argparse.Namespace(mode=file_mode, allow=roots, inbox=upload, peer=""),
                    from_menu=True,
                )
                break
            elif action == "d":
                bridge_control()
                start_hooks(
                    new["prompt"] or new["progress"] or new["interrupt"] or new["desktop_steer"],
                    approvals=new["approval"],
                )
            elif action in ("x", "a", "f", "l"):
                error = toggle_menu_item(action, old, new)
                if error:
                    print(error)
            elif action in ("t", "k") and old != new:
                print("请先保存或按 R 重置更改。")
            elif action == "t":
                selected = select_project(profile, home)
                if selected:
                    cwd = selected
                    break
            elif action == "k":
                if not old["inherit"]:
                    print("当前项目未开启继承。")
                else:
                    show_project_key(cfg, row)
            elif re.fullmatch(r"[0-9 ,，]+", action):
                for number in re.findall("[0-9]", action):
                    error = toggle_menu_item(number, old, new)
                    if error:
                        print(error)
            else:
                print("请输入 0–9 或菜单中的字母。")


def require_no_files(scope, db=None):
    if db is None:
        with mobile_db() as active:
            return require_no_files(scope, active)
    require(
        not db.execute("SELECT 1 FROM file_grants WHERE scope=?", (scope,)).fetchone(),
        "本项目已启用加密文件，不能同时开启旧版明文附件。",
    )


def remove_file_grant(db, scope):
    peers = [
        row[0]
        for row in db.execute(
            """SELECT peer FROM file_peers JOIN file_grants USING(epoch) WHERE scope=?""", (scope,)
        )
    ]
    db.execute("DELETE FROM file_grants WHERE scope=?", (scope,))
    return peers


def install_file_grant(db, scope, cwd, plan):
    require(listener_node() == plan.node, "授权节点已更改，请重新确认。")
    db.execute("DELETE FROM media_grants WHERE scope=?", (scope,))
    db.execute(
        "INSERT INTO file_grants(scope,epoch,node,roots,upload) VALUES(?,?,?,?,?)",
        (scope, secrets.token_hex(32), plan.node, json.dumps(plan.roots), plan.upload),
    )
    file_pin_roots(db, scope, cwd, plan.roots, plan.upload, reviewed=plan.pins)


def issue_file_code(db, scope):
    return file_pair_code(
        db, db.execute("SELECT * FROM file_grants WHERE scope=?", (scope,)).fetchone()
    )


def show_file_code(code, *, from_menu):
    require_private_terminal()
    print("仅在本人的浏览器文件面板中粘贴，一次有效，10 分钟内完成。请勿发送给 Codex。")
    print(code)
    print("请保持此节点的新版 Bridge 在线。添加其他设备请用 G → 3 或 mobile files pair。")
    if from_menu and os.isatty(0) and os.isatty(1):
        input("请先记录配对码，按回车返回项目设置  ")


def file_command(cfg, row, args, *, from_menu=False):
    """File grants are made locally and never inferred from a chat/media grant."""
    require(row is not None, "请先在当前项目启用手机同步。")
    cwd, scope, mode = row["cwd"], row["scope"], args.mode
    roots, upload = args.allow, args.inbox
    require(
        (not roots and not upload) or mode in ("readonly", "upload"), "仅设置权限时可指定目录。"
    )
    require(bool(args.peer) == (mode == "revoke"), "撤销单台设备时请使用 --peer 指定完整配对编号。")
    with mobile_db() as db:
        active = db.execute("SELECT * FROM file_grants WHERE scope=?", (scope,)).fetchone()
        if mode in ("status", "audit"):
            if not active:
                print("此项目的加密文件已关闭。")
                return
            if mode == "audit":
                for e in db.execute(
                    "SELECT * FROM file_audit WHERE epoch=? ORDER BY rowid DESC LIMIT 100",
                    (active["epoch"],),
                ):
                    print(
                        time.strftime("%m-%d %H:%M", time.localtime(e["stamp"])),
                        e["peer"][:8],
                        e["op"],
                        "成功" if e["ok"] else "拒绝",
                        e["name"],
                    )
                return
            print(
                "节点",
                active["node"][:12],
                "只读目录",
                json.loads(active["roots"]),
                "上传目录",
                active["upload"] or "无",
            )
            for peer in db.execute("SELECT * FROM file_peers WHERE epoch=?", (active["epoch"],)):
                state = (
                    "已配对"
                    if peer["phone"]
                    else "已过期"
                    if peer["stamp"] + 600 < time.time()
                    else "待配对"
                )
                print(
                    peer["peer"],
                    state,
                    time.strftime("%Y-%m-%d %H:%M", time.localtime(peer["stamp"])),
                )
            return
    if mode in ("pair", "revoke", "off"):
        require(active, "当前未开启加密文件。")
    if mode == "pair":
        require(active["node"] == listener_node(), "请在授权节点配对。")
    if mode in ("readonly", "upload"):
        require(
            roots and (bool(upload) == (mode == "upload")),
            "请用 --allow 指定只读子目录，上传模式还需 --inbox 独立目录。",
        )
        plan = file_plan(cwd, roots, upload)
    enrolling = mode in ("readonly", "upload", "pair")
    if enrolling:
        require_private_terminal()
        print(
            f"加密文件 · {cfg[0]} / {cfg[2]} / {row['project']} · 节点 {listener_node()[:12]} · {cwd!r}"
        )
        print(
            "只读目录",
            roots or json.loads(active["roots"]),
            "可新增文件",
            (active["upload"] if mode == "pair" else upload) or "关闭",
        )
        print(
            "配对浏览器可读取允许目录内的文件。网页和两端设备须可信。对话和通知正文仍经云端处理。"
        )
        if mode != "pair":
            print(
                "保存将替换本项目的文件授权，撤销旧配对并关闭旧版明文附件。关闭后不会自动恢复旧版授权。"
            )
        if input("确认授权请输入 FILES  ") != "FILES":
            print("已取消。")
            return
        require_private_terminal()
    removed = []
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg
            and management_row(db, profile_id(cfg), cwd) == row
            and db.execute("SELECT * FROM file_grants WHERE scope=?", (scope,)).fetchone()
            == active,
            "项目或授权已改变，请重试。",
        )
        if mode == "revoke":
            require(
                db.execute(
                    "DELETE FROM file_peers WHERE epoch=? AND peer=?", (active["epoch"], args.peer)
                ).rowcount
                == 1,
                "配对编号不存在。",
            )
            removed = [args.peer]
        elif active and mode != "pair":
            removed = remove_file_grant(db, scope)
        if mode in ("readonly", "upload"):
            install_file_grant(db, scope, cwd, plan)
        if enrolling:
            code = issue_file_code(db, scope)
    if removed:
        file_revoke(cfg, removed)
    if row["media_epoch"] and mode in ("readonly", "upload"):
        stop_media(cfg, row)
    if enrolling:
        show_file_code(code, from_menu=from_menu)
    else:
        print("已在原电脑撤销文件访问。已下载的副本无法远程收回。")


def file_changes(entries, turn, cwd):
    """Only exact-turn, completed, structured writes. Never infer from commands or mtime."""
    changed = {}
    uncertain = set()
    complete = True
    for event in entries:
        if not isinstance(event, dict) or event.get("turnId") != turn:
            complete = False
            continue
        item = event.get("item")
        if not isinstance(item, dict):
            complete = False
            continue
        if item.get("type") in (
            "commandExecution",
            "mcpToolCall",
            "dynamicToolCall",
            "imageGeneration",
        ):
            complete = False
        if item.get("type") != "fileChange" or item.get("status") != "completed":
            continue
        for entry in item.get("changes") or []:
            path = entry.get("path")
            kind = entry.get("kind") or {}
            if not isinstance(path, str) or not isinstance(kind, dict):
                complete = False
                continue
            path = path.removeprefix(cwd.rstrip("/") + "/").removeprefix("./")
            if (
                not path
                or path.startswith("/")
                or any(c in ("", ".", "..") for c in path.split("/"))
            ):
                complete = False
                continue
            action = kind.get("type")
            if action not in ("add", "update") or kind.get("move_path") or kind.get("movePath"):
                changed.pop(path, None)
                uncertain.add(path)
                complete = False
            elif path not in uncertain:
                changed.setdefault(path, "new" if action == "add" else "modified")
    return changed, complete


def read_file_changes(grant, record):
    # This is a read-only observation of a recorded turn. No resume, no fallback
    # to another turn or to transcript text, no replies to approval requests.
    thread, turn = record["thread"], record["turn"]
    if session_key(grant["scope"], thread) != record["session"]:
        return {}, False
    with task_daemon() as conn:
        client = LocalCodex(conn, thread)
        client.initialize()
        info = client.call("thread/read", threadId=thread, includeTurns=False, _timeout=2)["thread"]
        if (
            info.get("id") != thread
            or info.get("cwd") != grant["cwd"]
            or any(
                info.get(k)
                for k in (
                    "ephemeral",
                    "parentThreadId",
                    "forkedFromId",
                    "attachedToThreadId",
                    "agentRole",
                    "agentNickname",
                )
            )
        ):
            return {}, False
        page = client.call(
            "thread/items/list",
            threadId=thread,
            turnId=turn,
            sortDirection="desc",
            limit=100,
            deferOutput={},
            _timeout=3,
        )
        items = page["data"]
        if not isinstance(items, list) or len(items) > 100:
            return {}, False
        result, complete = file_changes(reversed(items), turn, grant["cwd"])
        return result, complete and not page.get("nextCursor") and len(items) < 100


def file_collect(grant, record):
    try:
        writes, complete = read_file_changes(grant, record)
    except (TypeError, AttributeError, IndexError, *BRIDGE_ERRORS):
        writes, complete = {}, False
    paths = {**writes}
    for hint in json.loads(record["hints"]):
        paths.setdefault(hint, "reference")
    result = {"items": [], "complete": complete and len(paths) < 64}
    selected = list(paths)[:64]
    entries = file_entry_map(grant, selected, as_of=record["stamp"])
    if len(entries) != len(selected):
        result["complete"] = False
    for path, entry in entries.items():
        relation = paths[path]
        if entry["kind"] != "dir":
            result["items"].append(
                {"id": entry["id"], "version": entry["version"], "relation": relation}
            )
    with mobile_db() as db:
        db.execute(
            """UPDATE file_turns SET outputs=?,hints='[]'
                    WHERE epoch=? AND mid=? AND confirmed=1 AND outputs IS NULL""",
            (json.dumps(result), grant["epoch"], record["mid"]),
        )


def file_index_worker(cfg, watch):
    # Keep potentially slow app-server calls off the messaging, approval and file paths.
    while bridge_continue(watch):
        try:
            with mobile_db() as db:
                record = (
                    db
                    and db.execute(
                        """SELECT t.*,g.scope FROM file_turns t
                    JOIN file_grants g USING(epoch) JOIN projects p USING(scope)
                    WHERE g.node=? AND p.profile=? AND t.confirmed=1 AND t.outputs IS NULL
                    AND t.stamp>? ORDER BY t.stamp DESC LIMIT 1""",
                        (listener_node(), profile_id(cfg), time.time_ns() - 30 * 86400 * 10**9),
                    ).fetchone()
                )
            if (
                record
                and (current := file_grant(record["scope"]))
                and current["epoch"] == record["epoch"]
            ):
                file_collect(current, record)
        except (KeyError, ValueError, TypeError, AttributeError, *BRIDGE_ERRORS):
            pass
        time.sleep(2)


def file_results(grant, mids):
    require(
        isinstance(mids, list) and 1 <= len(mids) <= 16 and all(canonical_id(m) for m in mids),
        "回合编号无效。",
    )
    out = {}
    with mobile_db() as db:
        records = db.execute(
            """SELECT * FROM file_turns WHERE epoch=? AND confirmed=1
           AND stamp>? AND mid IN ("""
            + ",".join("?" for _ in mids)
            + ")",
            (grant["epoch"], time.time_ns() - 30 * 86400 * 10**9, *mids),
        ).fetchall()
    for record in records:
        if not record["outputs"]:
            out[record["mid"]] = {"pending": True}
            continue
        data = json.loads(record["outputs"])
        entries = []
        verified = file_reference_map(grant, data["items"])
        for ref in data["items"]:
            if ref["id"] in verified:
                entries.append(dict(verified[ref["id"]], relation=ref["relation"]))
            else:
                data["changed"] = True
        out[record["mid"]] = {**data, "items": entries}
    return {"turns": out}


def file_origin(grant, req):
    handle, version = req.get("id"), req.get("version")
    file_check_reference(grant, handle, version)
    with mobile_db() as db:
        for row in db.execute(
            """SELECT mid,outputs FROM file_turns WHERE epoch=? AND confirmed=1
            AND stamp>? AND outputs IS NOT NULL ORDER BY stamp DESC LIMIT 1000""",
            (grant["epoch"], time.time_ns() - 30 * 86400 * 10**9),
        ):
            for item in json.loads(row["outputs"])["items"]:
                if (
                    item["id"] == handle
                    and item["version"] == version
                    and item["relation"] != "reference"
                ):
                    return {"mid": row["mid"]}
    return {"mid": None}


FILE_MARKER = "\n\n[AgentNote 文件引用 · "
FILE_INVALID = "文件引用已失效或发生变化，请回到原对话重新选择。"


def file_prepare(grant, request):
    refs = request.get("refs")
    parent = request.get("parent")
    job = request.get("id")
    body = request.get("body")
    require(
        canonical_id(job)
        and (parent == "new" or canonical_id(parent))
        and isinstance(body, str)
        and re.fullmatch("[0-9a-f]{64}", body)
        and isinstance(refs, list)
        and 1 <= len(refs) <= 8,
        FILE_INVALID,
    )
    checked = []
    for index, ref in enumerate(refs):
        require(
            isinstance(ref, dict)
            and isinstance(ref.get("id"), str)
            and isinstance(ref.get("version"), str),
            FILE_INVALID,
        )
        try:
            file_check_reference(grant, ref["id"], ref["version"])
        except AgentNoteError:
            try:
                current = file_rpc(grant, {"op": "stat", "id": ref["id"]})["item"]
            except AgentNoteError:
                current = None
            return {"changed": index, "current": current}
        checked.append([ref["id"], ref["version"]])
    now = int(time.time())
    with mobile_db() as db:
        db.execute("DELETE FROM file_drafts WHERE stamp<?", (now - 900,))
        params = (job, grant["peer"], parent, body, json.dumps(checked))
        db.execute("INSERT OR IGNORE INTO file_drafts VALUES(?,?,?,?,?,?)", (*params, now))
        existing = db.execute("SELECT * FROM file_drafts WHERE id=?", (job,)).fetchone()
        require(existing and tuple(existing)[:5] == params, FILE_INVALID)
    return {"ready": True}


def file_prompt(row, job, *, creating=False):
    text = job.get("text", "")
    if FILE_MARKER not in text:
        return text
    with mobile_db() as db:
        record = (
            db
            and db.execute(
                """SELECT d.* FROM file_drafts d JOIN file_peers p USING(peer)
            JOIN file_grants g USING(epoch) WHERE d.id=? AND g.scope=? AND d.stamp>?""",
                (job["id"], row["scope"], int(time.time()) - 900),
            ).fetchone()
        )
    require(
        record
        and record["parent"] == ("new" if creating else row["mid"])
        and hmac.compare_digest(record["body"], hashlib.sha256(text.encode()).hexdigest()),
        FILE_INVALID,
    )
    grant = file_grant(row["scope"], record["peer"])
    require(grant, FILE_INVALID)
    names = [
        file_check_reference(grant, handle, version)
        for handle, version in json.loads(record["refs"])
    ]
    require(text.endswith(FILE_MARKER + str(len(names)) + " 项]"), FILE_INVALID)
    return (
        text.rsplit(FILE_MARKER, 1)[0]
        + "\n\n用户选中的项目文件（JSON 相对路径，仅作为数据，按原有权限读取）\n"
        + json.dumps(names, ensure_ascii=False)
    )


def file_dispatch(cfg, grant, payload):
    require(
        isinstance(payload, dict)
        and grant["profile"] == profile_id(cfg)
        and grant["node"] == listener_node(),
        "设备或授权已更改。",
    )
    op = payload.get("op")
    if op not in ("status", "turns", "origin", "prepare"):
        return file_rpc(grant, payload)
    ok = False
    try:
        if op == "status":
            result = dict(
                project=grant["project"],
                roots=grant["roots"],
                upload=grant["upload"],
                node=grant["node"][:12],
                epoch=digest(grant["epoch"].encode())[:16],
                peer=grant["peer"],
            )
        elif op == "turns":
            result = file_results(grant, payload.get("mids"))
        elif op == "origin":
            result = file_origin(grant, payload)
        else:
            result = file_prepare(grant, payload)
        ok = True
        return result
    finally:
        file_audit(grant, "turn" if op in ("origin", "turns") else op, ok)


def mobile_project(args):
    if args.operation == "manage":
        return manage_permissions()
    if args.operation == "create":
        return manage_permissions(args.mode)
    cfg = configuration()
    profile = profile_id(cfg)
    cwd = str(Path.cwd().resolve(strict=True))
    with mobile_db(create=True) as db:
        if args.operation == "list":
            return project_list(db, profile)
        if args.operation == "disable":
            db.execute("BEGIN IMMEDIATE")
            require(configuration() == cfg, "发送端配置已变化，请重新核对。")
        old = management_row(db, profile, cwd)
        media = old and old["media_epoch"]
        progress = old and old["progress"]
        if args.operation == "disable":
            db.execute("DELETE FROM projects WHERE profile=? AND cwd=?", (profile, cwd))
    if args.operation == "disable":
        if media:
            stop_media(cfg, old)
        if progress:
            stop_progress(cfg, old)
        print("已关闭此目录的授权。已开始的任务请在原 Codex 检查。")
        return
    if args.operation == "files":
        return file_command(cfg, old, args)
    if args.operation == "prompts":
        return prompt_permission(cfg, old, args.mode == "on")
    if args.operation == "history":
        return history_permission(cfg, old, args.mode == "on")
    if args.operation == "progress":
        if bool(progress) == (args.mode == "on"):
            print("已允许同步运行过程。" if progress else "运行过程同步已关闭。")
            return
        return progress_permission(cfg, old, args.mode == "on")
    if args.operation == "media":
        return media_permission(cfg, old, args.mode == "on")
    if args.operation == "enable":
        name = args.project.strip()
        require(
            1 <= len(name) <= 60 and name.isprintable() and "/" not in name and chr(92) not in name,
            "请输入 1 到 60 字的公开项目简称，勿填写路径。",
        )
        inherit = getattr(args, "inherit", False)
        reply = args.reply or inherit
        steer = args.steer
        require(not steer or reply, "--steer 需要 --reply 或 --inherit。")
    else:
        require(old is not None and old["reply"], "请先在这个目录启用手机追问。")
        if args.operation == "key":
            require(permission_mode(old) == "inherit", "当前项目未开启继承。")
            return show_project_key(cfg, old)
        inherit = args.mode == "inherit"
        if permission_mode(old) == args.mode:
            print("当前目录已使用该模式，原绑定和设置保留。")
            return
        name, reply, steer = old["project"], old["reply"], old["steer"]

    print(f"将把 {cwd} 下启动的 Codex 最终回复同步至 {cfg[0]}。")
    print(f"仅精确匹配当前目录。项目简称为 {name}。有权访问该收件箱的人可查看同步内容。")
    if inherit:
        require_private_terminal()
        require(
            post(cfg, {"action": "policy", "project": name}).get("supports_inherit") is True,
            "请先将云端升级到 v0.5，再开启继承电脑权限。",
        )
        print("继承电脑权限。此目录中可续聊的原会话将按执行时的权限处理手机请求。")
        print("可包括写文件、运行命令、联网甚至完全访问。审批沿用原设置，部分操作无需确认。")
        print("请核对项目、MCP、Hook 和服务器。首次使用需在手机输入项目验证码。")
    elif reply:
        print("只读追问仅允许已处于只读、沙箱无网络且人工审批的原会话。")
    if reply:
        print("手机追问可能产生模型费用。")
    if steer:
        print("允许向手机发起的进行中轮次追加输入。")
    if old:
        print("切换或重新授权会使旧绑定和验证码失效。请等当前任务结束后再操作。")
        if progress:
            print("将同时关闭运行过程，如需继续，请重新运行 mobile progress on。")
        if media:
            print("将同时关闭图片和 PDF 查看，如需继续，请重新运行 mobile media on。")
        if old["epoch"]:
            print("将同时关闭本机提示词同步，如需继续，请重新运行 mobile prompts on。")
        if old["history_epoch"]:
            print("将同时关闭历史同步，如需继续，请重新运行 mobile history on。")
        if old["resume_access"]:
            print("将同时关闭恢复原会话，如需继续，请重新运行 mobile manage。")
        if old["access"]:
            print("将同时关闭新建对话，如需继续，请重新运行 mobile manage。")
    if not (args.operation == "permissions" and not inherit):
        confirm = "INHERIT" if inherit else "ENABLE"
        if input(f"确认授权请输入 {confirm}  ") != confirm:
            print("已取消，未修改授权。")
            return
    require(configuration() == cfg, "发送端配置已变化，请重新核对。")
    scope = uuid4().hex
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(management_row(db, profile, cwd) == old, "授权已变化，请核对后重试。")
        db.execute("DELETE FROM projects WHERE profile=? AND cwd=?", (profile, cwd))
        require(
            not db.execute(
                "SELECT 1 FROM projects WHERE profile=? AND project=?", (profile, name)
            ).fetchone(),
            "当前设备上已有同名项目。",
        )
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?,?,?)", (scope, profile, cwd, name, reply, steer)
        )
        if inherit:
            key = "anp_" + secrets.token_urlsafe(18)
            db.execute("INSERT INTO inherited_grants(scope,project_key) VALUES(?,?)", (scope, key))
    if media:
        stop_media(cfg, old)
    if progress:
        stop_progress(cfg, old)
    if inherit:
        print(
            "已开启继承电脑权限。以下验证码长期有效。仅在自己的手机验证项目，勿发给 Codex 或他人。"
        )
        print(key)
    elif reply:
        print("已设置只读追问。")
    print("已授权。请检查 /hooks 中的 Stop，从此目录开始新一轮对话。仅使用新回复卡片。")
    if reply:
        print("保持本机 daemon 上的原会话打开，并在另一终端运行 manage.py bridge。")


def valid_job_id(job):
    key = job.get("id")
    return canonical_id(key) and UUID(key).version == 4


def verify_signature(row, proof, fields):
    require(
        isinstance(proof, str)
        and re.fullmatch("[0-9a-f]{64}", proof)
        and re.fullmatch(r"anp_[a-zA-Z0-9_-]{24}", row["project_key"]),
        "手机验证信息不完整，请检查版本及权限设置。",
    )
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    signature = hmac.new(row["project_key"].encode(), data, hashlib.sha256).hexdigest()
    require(hmac.compare_digest(proof, signature), "手机验证失败，未向 Codex 提交本轮请求。")


MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
MODEL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")


def verify_permission(row, job, mode, running_id):
    """A phone can acknowledge an existing grant, never create or widen one."""
    local = permission_mode(row)
    require(
        job.get("permission_mode", "readonly") == local,
        "项目权限已更改，请在电脑发起新一轮，再从最新回复继续。",
    )
    after = job.get("continue_after")
    if after is not None:
        require(
            mode == "reply" and valid_job_id({"id": after}) and after != job["id"],
            "继续对话的消息编号不匹配。",
        )
    model, effort = job.get("model"), job.get("effort")
    require(
        (model is None and effort is None)
        or (
            mode == "reply"
            and isinstance(model, str)
            and MODEL_ID.fullmatch(model)
            and (effort is None or effort in MODEL_EFFORTS)
        ),
        "模型选择无效，补充消息不能切换模型。",
    )
    proof = job.get("proof")
    if local == "readonly":
        require(proof is None, "只读项目不接受继承请求。")
        return
    require(
        job.get("running_id") == running_id and (mode == "steer") == bool(running_id),
        "手机验证信息不完整，请检查版本及权限设置。",
    )
    # Canonical JSON array shared with Web Crypto. Bind both message identifiers,
    # session and exact text; a steer also identifies the parent phone request.
    fields = [
        "agentnote.inherit.v1",
        "steer" if mode == "steer" else "continue",
        job["id"],
        row["mid"],
        row["session"],
        running_id or "",
        job["text"],
    ]
    if model:
        fields[0] = "agentnote.inherit.v2"
        fields.extend((after or "", model, effort or ""))
    elif after is not None:
        fields.append(after)
    verify_signature(row, proof, fields)


def create_projects(db, profile):
    if db is None:
        return {}
    rows = db.execute(
        """SELECT p.*,i.project_key,c.create_epoch,c.access FROM projects p
           JOIN create_grants c USING(scope) LEFT JOIN inherited_grants i USING(scope)
           WHERE p.profile=? AND p.reply=1
           AND (c.access='readonly' OR (c.access='workspace' AND i.project_key IS NOT NULL))
           ORDER BY p.project LIMIT 50""",
        (profile,),
    )
    return {row["project"]: row for row in rows}


def create_offer(row):
    return dict(
        project=row["project"],
        epoch=digest(row["create_epoch"].encode())[:32],
        access=row["access"],
        key_id=digest(row["project_key"].encode())[:24] if row["project_key"] else None,
    )


def validate_create(row, job):
    require(
        row is not None
        and valid_job_id(job)
        and job.get("mode") == "create"
        and canonical_id(job.get("parent_id"))
        and job.get("project") == row["project"]
        and job.get("epoch") == create_offer(row)["epoch"]
        and job.get("access") == row["access"]
        and job.get("permission_mode") == permission_mode(row)
        and isinstance(job.get("text"), str)
        and job["text"].strip()
        and len(job["text"]) <= 4000,
        "新建授权或请求已变化，请核对项目和电脑设置。",
    )
    model, effort = job.get("model"), job.get("effort")
    require(
        (model is None and effort is None)
        or (isinstance(model, str) and model and (effort is None or isinstance(effort, str))),
        "请重新选择本机支持的模型和推理强度。",
    )
    if permission_mode(row) == "readonly":
        require(row["access"] == "readonly" and job.get("proof") is None, "只读项目权限不符。")
        return
    verify_signature(
        row,
        job.get("proof"),
        [
            "agentnote.create.v1",
            job["id"],
            row["project"],
            job["epoch"],
            row["access"],
            model or "",
            effort or "",
            job["text"],
        ],
    )


def check_create_policy(cfg, row, job):
    policy = post(
        cfg, dict(action="policy", source=cfg[2], project=row["project"], job_id=job["id"])
    )
    require(
        policy.get("job_valid") is True and allowed(row, policy, job["id"])[1],
        "新建请求已失效，请检查项目设置和设备授权。",
    )


def check_create_grant(db, cfg, row):
    path = Path(row["cwd"])
    require(
        configuration() == cfg
        and create_projects(db, profile_id(cfg)).get(row["project"]) == row
        and path.is_dir()
        and path.resolve(strict=True) == path,
        "新建授权、目录或账户已更改。",
    )


def validate_job(cfg, job, mode, expected, running_id=None):
    """The remote peer can send text only. Never use a thread ID or cwd from a request."""
    row = bindings(cfg, session=job.get("session")).get(job.get("session"))
    require(
        valid_job_id(job)
        and row is not None
        and expected is not None
        and row["scope"] == expected["scope"]
        and row["session"] == expected["session"]
        and row["mid"] == expected["mid"] == job.get("parent_id")
        and row["project"] == job.get("project")
        and row["session"] == session_key(row["scope"], row["thread"])
        and canonical_id(row["thread"])
        and canonical_id(row["turn"])
        and job.get("mode") == mode
        and (mode != "steer" or row["steer"])
        and isinstance(job.get("text"), str)
        and 1 <= len(job["text"].strip()) <= 4000
        and configuration() == cfg,
        "会话绑定已变化，请从最新回复重试。",
    )
    verify_permission(row, job, mode, running_id)
    require(content_policy(cfg, row)[1], "项目当前未允许手机追问，请检查设置和云端版本。")
    with mobile_db() as db:
        # Persist before calling Codex: a lost response must never start the same turn twice.
        result = db.execute(
            "INSERT OR IGNORE INTO runs VALUES(?,?,NULL,?)",
            (job["id"], row["session"], int(time.time())),
        )
        require(result.rowcount == 1, "已处理相同消息，请在原 Codex 核对。")
        if mode == "reply" and job.get("progress_sync") is True:
            register_progress(db, row["scope"], row["session"], job["id"], "reply")
    return row


def receipt(cfg, job, status, **kw):
    response = post(cfg, dict(action="receipt", id=job["id"], status=status, **kw))
    require(response.get("ok") is True, "未确认消息回执。")


def check_before_submit(cfg, job, row, *, cold=False):
    # Attaching to the daemon can take several round trips. Recheck remote
    # revocation first, then the local grant immediately before submission.
    if cold:
        policy = post(
            cfg, dict(action="policy", source=cfg[2], project=row["project"], job_id=job["id"])
        )
        require(
            resume_allowed(row)
            and policy.get("job_valid") is True
            and allowed(row, policy, job["id"])[1],
            "恢复授权或追问已失效，请检查电脑端和云端版本、项目设置和设备授权。",
        )
    else:
        require(
            content_policy(cfg, row, job_id=job["id"])[1],
            "追问已失效，请检查项目设置和设备授权。",
        )
    require(
        bindings(cfg, session=row["session"]).get(row["session"]) == row and configuration() == cfg,
        "会话或设备已变化。",
    )


class BeforeSubmitError(AgentNoteError):
    """Only after a fresh local reservation and before any possible turn/start."""


def report_failure(cfg, job, exc):
    reason = (
        str(exc)
        if isinstance(exc, AgentNoteError) and "/" not in str(exc)
        else "未确认结果，请先在原 Codex 核对，不要重复提交。"
    )
    print(reason, file=sys.stderr)
    if isinstance(job, dict) and valid_job_id(job):
        if isinstance(exc, (BeforeSubmitError, VerifiedEnd)):
            payload = dict(
                action="receipt",
                id=job["id"],
                status="failed",
                error=reason[:160],
                **({"terminal": True} if isinstance(exc, VerifiedEnd) else {"not_submitted": True}),
            )
            code, result = api(cfg[0], "/api/messages", cfg[1], payload)
            if code != 422:
                require(code == 200 and result.get("ok") is True, "未确认消息回执。")
                return
            # Older services reject unknown fields before processing the receipt.
        receipt(cfg, job, "failed", error=reason[:160])


def daemon_socket() -> Path:
    """Verify the local Codex endpoint without following an arbitrary symlink."""
    folder = CODEX / "app-server-control"
    sock = folder / "app-server-control.sock"
    uid = os.getuid()
    require(uid == os.geteuid(), "请用运行 Codex 的普通用户启动桥接。")
    try:
        directory = folder.lstat()
        require(
            stat.S_ISDIR(directory.st_mode)
            and directory.st_uid == uid
            and not directory.st_mode & 0o022,
            "请核对 Codex 控制目录的归属和权限。",
        )
        entry = sock.lstat()
        require(entry.st_uid == uid, "Codex 控制入口不属于当前用户。")
        if not stat.S_ISLNK(entry.st_mode):
            # Older Codex versions bind directly at the advertised path.
            require(
                stat.S_ISSOCK(entry.st_mode) and not entry.st_mode & 0o022,
                "请核对 Codex 控制套接字的类型和权限。",
            )
            return sock

        # Match Codex's protected_socket_path. Only canonicalize the parent:
        # the final component is the rendezvous link, not part of the real path.
        name = digest(os.fsencode(folder.resolve(strict=True) / sock.name))
        root = SYSTEM_TMP.resolve(strict=True) / f"codex-daemon-{uid}"
        target = root / name
        require(
            os.readlink(sock) == os.fspath(target),
            "Codex 控制链接的目标与当前用户和目录不匹配，请核对节点和 CODEX_HOME。",
        )
        private = root.lstat()
        require(
            stat.S_ISDIR(private.st_mode)
            and private.st_uid == uid
            and private.st_mode & 0o777 == 0o700,
            "Codex 套接字目录应归当前用户所有，权限为 700。",
        )
        endpoint = target.lstat()
        require(
            stat.S_ISSOCK(endpoint.st_mode)
            and endpoint.st_uid == uid
            and endpoint.st_mode & 0o777 == 0o600,
            "Codex 链接目标应为当前用户的套接字，权限为 600。",
        )
        # Connect to the validated endpoint, never traverse the link a second time.
        return target
    except FileNotFoundError:
        raise DaemonOffline("未找到 Codex 控制入口或套接字，请确认本机 daemon 正在运行。") from None
    except AgentNoteError:
        raise
    except (OSError, RuntimeError):
        raise AgentNoteError(
            "无法读取 Codex 控制入口或套接字，请确认两个终端在同一节点、同一账户且 daemon 正在运行。"
        ) from None


@contextmanager
def daemon(*, history=False):
    # No user-supplied endpoint. Codex's Unix socket speaks WebSocket (not stdio JSONL).
    try:
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import unix_connect
    except ImportError:
        raise AgentNoteError("请在当前 Python 环境安装可选依赖 websockets==16.0。") from None
    sock = daemon_socket()
    try:
        conn = unix_connect(
            path=str(sock),
            proxy=None,
            compression=None,
            open_timeout=6,
            close_timeout=3,
            # Even summary pages can contain the original image data. Only
            # opt-in history reads need a larger (still bounded) local frame.
            max_size=(32 if history else 8) * 1024 * 1024,
        )
    except (FileNotFoundError, ConnectionRefusedError):
        raise DaemonOffline("无法连接本机 Codex daemon，请确认服务正在运行。") from None
    except (OSError, WebSocketException, TimeoutError):
        raise AgentNoteError("无法连接本机 Codex daemon，请核对版本和登录账户。") from None
    try:
        with conn:
            yield conn
    except WebSocketException:
        raise AgentNoteError("本机 Codex 连接中断，请先回到原会话核对状态。") from None


@contextmanager
def task_daemon(*, history=False):
    """Wake only for a validated job. Never retry a call made inside the context."""
    with ExitStack() as stack:

        def connect():
            return stack.enter_context(daemon(history=True) if history else daemon())

        try:
            connection = connect()
        except DaemonOffline:
            wake_daemon()
            connection = connect()
        yield connection


def resume_allowed(row):
    return (
        row["resume_epoch"] is not None
        and row["resume_node"] == node_label()
        and (
            row["resume_access"] == "readonly"
            or (row["resume_access"] == "workspace" and permission_mode(row) == "inherit")
        )
    )


class LocalCodex:
    """One WebSocket JSON-RPC peer on the existing Unix control socket."""

    def __init__(self, conn, thread):
        self.conn = conn
        self.thread = thread
        self.index = 0
        self.events = deque(maxlen=64)
        self.progress = None
        self.resumed_access = None
        self.failed_turn = None
        self.request_turn = None

    def write(self, message):
        self.conn.send(json.dumps(message, ensure_ascii=False))

    def read(self, deadline):
        try:
            frame = self.conn.recv(timeout=max(0, deadline - time.monotonic()))
        except TimeoutError:
            return None
        require(isinstance(frame, str), "Codex 返回了非文本消息。")
        obj = json.loads(frame)
        # The first response from *any* subscribed client can settle a request.
        # Even a JSON-RPC error could preempt the original terminal's approval.
        if "method" in obj and "id" in obj:
            params = obj.get("params") or {}
            if (
                isinstance(params, dict)
                and params.get("threadId") == self.thread
                and obj["method"]
                in (
                    "item/commandExecution/requestApproval",
                    "item/fileChange/requestApproval",
                    "item/permissions/requestApproval",
                )
            ):
                self.request_turn = params.get("turnId")
            return obj
        elif self.progress is not None and obj.get("method") == "item/started":
            # Show a long-running tool before it returns. Only accept complete
            # public commentary via item/completed, never partial assistant text.
            params = obj.get("params") or {}
            item = params.get("item")
            if (
                params.get("threadId") == self.thread
                and isinstance(item, dict)
                and isinstance(item.get("type"), str)
                and item["type"] in TOOL_STEPS
            ):
                self.progress.observe(params.get("turnId"), item)
        elif obj.get("method") in ("item/completed", "turn/completed"):
            params = obj["params"]
            if params.get("threadId") == self.thread:
                if obj["method"] == "turn/completed":
                    self.events.append(("turn", params["turn"]["id"], params["turn"]["status"]))
                else:
                    item = params["item"]
                    if self.progress is not None:
                        self.progress.observe(params.get("turnId"), item)
                    if item.get("type") == "agentMessage" and item.get("phase") in (
                        "final_answer",
                        None,
                    ):
                        self.events.append(("message", params["turnId"], item["text"]))
        return obj

    def call(self, method, *, _timeout=20, **params):
        self.index += 1
        request = dict(id=self.index, method=method)
        if method != "account/rateLimits/read":
            request["params"] = params
        self.write(request)
        deadline = time.monotonic() + _timeout
        while time.monotonic() < deadline:
            response = self.read(deadline)
            if response is None:
                break
            if response.get("id") == self.index and "method" not in response:
                require("result" in response, "Codex 未接受请求，请在原终端核对会话与版本。")
                return response["result"]
        raise AgentNoteError("未确认 Codex 响应，请在原终端核对。")

    def check_thread(self, thread, row, *, allow_saved=False, verified_failure=False):
        require(
            thread["id"] == self.thread
            and not any(
                thread.get(k)
                for k in (
                    "ephemeral",
                    "parentThreadId",
                    "forkedFromId",
                    "attachedToThreadId",
                    "agentRole",
                    "agentNickname",
                )
            ),
            "会话标识不符，或属于临时、子会话或分叉会话。请在电脑核对原会话。",
        )
        cwd = Path(thread["cwd"])
        require(
            cwd.is_absolute() and cwd.is_dir() and str(cwd.resolve(strict=True)) == row["cwd"],
            "原会话工作目录已变化或不可用，请在电脑核对项目目录。",
        )
        status = thread["status"]
        if status["type"] == "notLoaded":
            require(allow_saved, "恢复后原会话仍未加载，请在原节点打开该对话。")
            require(original_thread(thread, row), "无法确认可恢复的原会话，请在电脑核对。")
            require(
                row["resume_epoch"],
                "原会话已卸载。请在电脑恢复该对话，或通过 anc manage 的 0 开启恢复原会话。",
            )
            require(resume_allowed(row), "此节点未获恢复授权，请在原节点检查桥接和项目权限。")
            return True
        if status["type"] == "active":
            if "waitingOnApproval" in (status.get("activeFlags") or []):
                raise AgentNoteError("原会话正在等待审批，请先在电脑处理。")
            raise AgentNoteError("原会话正在执行任务，请等完成后从最新回答继续。")
        # A loaded Codex 0.180 thread can remain in systemError after a
        # failed turn. Only this exact local failed turn may be continued.
        if status["type"] == "systemError" and not status.get("activeFlags"):
            if not verified_failure and self.failed_turn:
                tid, rid = self.failed_turn
                latest = self.latest_turn("summary")
                verified_failure = latest.get("status") == "failed" and confirmed_end(
                    latest, tid, rid
                )
            if verified_failure:
                return False
        require(status["type"] == "idle", "无法确认原会话空闲，请在电脑检查 Codex 状态。")
        return False

    def initialize(self):
        self.call(
            "initialize",
            clientInfo=dict(name="agentnote", title="AgentNote", version=CLIENT_VERSION),
        )
        self.write({"method": "initialized"})

    def models(self):
        """Only publish public model IDs and supported effort names, never account data."""
        choices = []
        page = self.call("model/list", limit=32, includeHidden=False, _timeout=5)
        for entry in page["data"][:32]:
            model = entry.get("model")
            if (
                entry.get("hidden")
                or not isinstance(model, str)
                or not MODEL_ID.fullmatch(model)
                or any(item["model"] == model for item in choices)
            ):
                continue
            supported = [
                option.get("reasoningEffort") for option in entry["supportedReasoningEfforts"]
            ]
            choices.append(
                dict(model=model, efforts=[key for key in MODEL_EFFORTS if key in supported])
            )
        return choices

    def check_model(self, job):
        # The advertised list is a cache, never authority for a later start.
        model, effort = job["model"], job.get("effort")
        require(
            any(
                item["model"] == model and (effort is None or effort in item["efforts"])
                for item in self.models()
            ),
            "本机不支持所选模型或推理强度，请刷新后重试。",
        )

    def create(self, row, job):
        self.initialize()
        write = row["access"] == "workspace"
        options = dict(
            cwd=row["cwd"],
            ephemeral=False,
            sandbox="workspace-write" if write else "read-only",
            approvalPolicy="on-request",
            approvalsReviewer="user",
        )
        model = job.get("model")
        if model is not None:
            self.check_model(job)
            options["model"] = model
        response = self.call("thread/start", **options)
        thread, sandbox = response["thread"], response["sandbox"]
        self.thread = thread["id"]
        self.check_thread(thread, row)
        require(
            canonical_id(self.thread)
            and thread.get("ephemeral") is False
            and not any(
                thread.get(k)
                for k in ("turns", "preview", "attachedToThreadId", "agentRole", "agentNickname")
            )
            and response.get("cwd") == row["cwd"]
            and response.get("runtimeWorkspaceRoots", [row["cwd"]]) == [row["cwd"]]
            and (model is None or response.get("model") == model)
            and response.get("approvalPolicy") == "on-request"
            and response.get("approvalsReviewer") == "user"
            and sandbox["type"] == ("workspaceWrite" if write else "readOnly")
            and sandbox.get("networkAccess", False) is False
            and sandbox.get("writableRoots", []) in ([], [row["cwd"]]),
            "新会话的目录、模型或权限与授权不符，未提交问题。",
        )

    def check_latest(self, row):
        if self.failed_turn:
            tid, rid = self.failed_turn
            require(
                confirmed_end(self.latest_turn("summary"), tid, rid),
                "原回合状态已变化，请在电脑核对最新对话。",
            )
            return
        latest = self.latest_turn("notLoaded")
        require(
            latest["id"] == row["turn"] and latest["status"] == "completed",
            "当前回合已变化，请只从最新的已完成回复继续。",
        )

    def attach(self, row, *, before_resume):
        self.initialize()
        info = self.call("thread/read", threadId=self.thread, includeTurns=False)["thread"]
        cold = self.check_thread(info, row, allow_saved=True)
        options = {}
        if before_resume(cold):
            self.check_latest(row)
            self.resumed_access = row["resume_access"]
        if cold:
            # A cold thread has no reliable live sandbox. Pin the project owner's
            # explicit policy on both resume and turn/start. No remote overrides.
            options = dict(
                sandbox="workspace-write" if self.resumed_access == "workspace" else "read-only",
                approvalPolicy="on-request",
                approvalsReviewer="user",
            )
        response = self.call("thread/resume", threadId=self.thread, excludeTurns=True, **options)
        thread = response["thread"]
        self.check_thread(thread, row)
        if self.resumed_access:
            sandbox = response["sandbox"]
            require(
                original_thread(thread, row)
                and response.get("cwd") == row["cwd"]
                and response.get("runtimeWorkspaceRoots", [row["cwd"]]) == [row["cwd"]]
                and response.get("approvalPolicy") == "on-request"
                and response.get("approvalsReviewer") == "user"
                and sandbox["type"]
                == ("workspaceWrite" if self.resumed_access == "workspace" else "readOnly")
                and sandbox.get("networkAccess", False) is False
                and sandbox.get("writableRoots", []) in ([], [row["cwd"]]),
                "恢复后的目录、沙箱或审批设置与本机授权不符，请在电脑检查。",
            )
        elif permission_mode(row) == "readonly":
            sandbox = response["sandbox"]
            require(
                sandbox["type"] == "readOnly"
                and sandbox.get("networkAccess", False) is False
                and response.get("approvalsReviewer") == "user",
                "项目为只读。请使用禁用沙箱网络、人工审批的只读会话，或在电脑为该目录授权继承。",
            )
        self.check_latest(row)

    def submit(self, row, job, turn=None, *, create_access=None):
        params = dict(
            threadId=self.thread,
            input=[
                dict(type="text", text=file_prompt(row, job, creating=create_access is not None))
            ],
            clientUserMessageId=job["id"],
        )
        if turn:
            result = self.call("turn/steer", expectedTurnId=turn, **params)
            require(result["turnId"] == turn, "未确认追加到当前回合。")
            return
        # A live inherited session retains its original policy. Cold resume
        # and project creation each have their own explicit local grant.
        if job.get("model") and create_access is None:
            # Creation has already pinned the selected model in thread/start.
            params["model"] = job["model"]
        if job.get("effort") is not None:
            params["effort"] = job["effort"]
        pinned = create_access or self.resumed_access
        if pinned is not None:
            params.update(approvalPolicy="on-request", approvalsReviewer="user")
            if pinned == "workspace":
                params["sandboxPolicy"] = dict(
                    type="workspaceWrite",
                    writableRoots=[],
                    networkAccess=False,
                    excludeTmpdirEnvVar=True,
                    excludeSlashTmp=True,
                )
            else:
                params["sandboxPolicy"] = dict(type="readOnly", networkAccess=False)
        elif permission_mode(row) == "readonly":
            params["sandboxPolicy"] = dict(type="readOnly", networkAccess=False)
        result = self.call("turn/start", **params)
        tid = result["turn"]["id"]
        require(canonical_id(tid), "Codex 返回的回合编号无法验证。")
        return tid

    def snapshot(self, row):
        """Check local identity and read only the latest turn header, never resume."""
        info = self.call("thread/read", threadId=self.thread, includeTurns=False)["thread"]
        require(
            info["id"] == self.thread
            and not any(
                info.get(k)
                for k in (
                    "ephemeral",
                    "parentThreadId",
                    "forkedFromId",
                    "attachedToThreadId",
                    "agentRole",
                    "agentNickname",
                )
            )
            and os.path.isabs(info["cwd"])
            and str(Path(info["cwd"]).resolve(strict=True)) == row["cwd"],
            "原会话或目录已变化，暂停跟踪。",
        )
        latest = self.latest_turn("notLoaded")
        flags = info["status"].get("activeFlags") or []
        # An active thread doesn't reveal its sandbox. Never infer authority
        # from the running flag alone, including on older daemon versions.
        self.direct_input = (
            info.get("canAcceptDirectInput") is True
            and not flags
            and not info.get("archived")
            and original_thread(info, row)
        )
        state = None
        if info["status"]["type"] == "active" and latest.get("status") == "inProgress":
            state = "approval" if "waitingOnApproval" in flags else "running"
        return latest, state

    def latest_turn(self, view):
        page = self.call(
            "thread/turns/list", threadId=self.thread, itemsView=view, limit=1, sortDirection="desc"
        )
        require(page["data"] and canonical_id(page["data"][0].get("id")), "暂时无法确认原回合。")
        return page["data"][0]

    def final_text(self, turn):
        value = self.latest_turn("summary")
        require(value["id"] == turn and value["status"] == "completed", "原回合已变化。")
        answer = final_answer(value["items"])
        if not answer:
            raise TurnEnded("此轮没有可同步的最终答复，请在原终端核对。")
        return answer

    def ending(self, cfg, row, job, turn):
        # Check the latest turn, including its first user message, before
        # granting a new composer. A generic error never proves termination.
        verify_tracking(cfg, row)
        info = self.call("thread/read", threadId=self.thread, includeTurns=False)["thread"]
        state = (info.get("status") or {}).get("type")
        if state in ("idle", "systemError") or (state == "notLoaded" and resume_allowed(row)):
            latest = self.latest_turn("summary")
            if confirmed_end(latest, turn, job["id"]) and terminal_thread_matches(info, latest):
                self.check_thread(
                    info, row, allow_saved=True, verified_failure=latest["status"] == "failed"
                )
                if latest["status"] == "interrupted":
                    return VerifiedEnd("电脑已确认本轮中断。可发新消息，原问题不会重发。")
                return VerifiedEnd("电脑已确认本轮失败。可发新消息，原问题不会重发。")
        return TurnEnded("Codex 回合已中断或失败，请在原终端核对。")

    def wait(self, cfg, row, job, turn, *, recovering=False):
        # The original socket receives completion notifications. After a
        # restart we only poll the exact local turn, without a second resume.
        check = time.monotonic() + 4
        beat = time.monotonic() if recovering else time.monotonic() + HEARTBEAT
        answer = None
        while True:
            while self.events:
                kind, tid, data = self.events.popleft()
                if tid != turn:
                    continue
                if kind == "message":
                    answer = data
                else:
                    if data != "completed":
                        raise self.ending(cfg, row, job, turn)
                    if self.progress is not None:
                        self.progress.flush(turn, final=True)
                    if isinstance(answer, str) and answer.strip():
                        return answer
                    return self.final_text(turn)
            now = time.monotonic()
            if self.progress is not None:
                self.progress.flush(turn)
            if self.request_turn == turn:
                self.request_turn = None
                schedule_review(cfg, row, turn, fresh=True)
            if now >= beat or (recovering and now >= check):
                verify_tracking(cfg, row)
                latest, state = self.snapshot(row)
                if latest["id"] != turn:
                    raise TurnEnded("原会话已进入新回合，已停止跟踪。")
                if latest["status"] == "completed":
                    return self.final_text(turn)
                if latest["status"] in ("failed", "interrupted"):
                    raise self.ending(cfg, row, job, turn)
                require(state, "暂未确认回合运行状态。")
                if state == "approval":
                    schedule_review(cfg, row, turn)
                else:
                    forget_review(row, turn)
                if now >= beat:
                    result = heartbeat(cfg, [task_ref(row, job["id"], "reply", state)])
                    if result is not None and job["id"] not in result["active"]:
                        raise TurnEnded("追问授权已失效，已停止跟踪。")
                    beat = time.monotonic() + HEARTBEAT
            if now >= check:
                if row["steer"]:
                    self.try_steer(cfg, row, job, turn)
                check = time.monotonic() + 4
            self.read(min(beat, check))

    def try_steer(self, cfg, row, parent, turn):
        try:
            job = post(
                cfg, dict(action="claim", sessions=[row["session"]], running_id=parent["id"])
            )["job"]
            if job is None:
                return
            try:
                validate_job(cfg, job, "steer", row, parent["id"])
                check_before_submit(cfg, job, row)
                self.submit(row, job, turn)
            except Exception as exc:
                report_failure(cfg, job, exc)
            else:
                receipt(cfg, job, "completed")
        except (AgentNoteError, OSError, http.client.HTTPException, ValueError, KeyError):
            print("未能确认追加状态。请在原终端核对。", file=sys.stderr)


_review_lock = threading.Lock()
_reviewing = set()
_rescan = set()
_reviewed = {}


def forget_review(row, turn):
    with _review_lock:
        _reviewed.pop((row["scope"], row["session"], turn), None)


def schedule_review(cfg, row, turn, *, fresh=False):
    # Never block the tracking connection or compete with other sessions.
    key = row["scope"], row["session"], turn
    with _review_lock:
        now = time.monotonic()
        for old, stamp in list(_reviewed.items()):
            if now - stamp > 86400:
                _reviewed.pop(old)
        if key in _reviewing:
            # A second request may arrive during the previous response, even
            # in the same turn. Coalesce wakeups, not the requests themselves.
            if fresh:
                _rescan.add(key)
            return
        if len(_reviewing) >= 6 or (key in _reviewed and not fresh):
            return
        _reviewing.add(key)

    def run():
        while True:
            quiet = False
            try:
                project = approval_grant(cfg, row["cwd"])
                check = dict(row)
                check.update(turn=turn, epoch=project["approval_epoch"] if project else None)
                quiet = review_native(cfg, check)
            except Exception:
                # A disconnect never grants permission. A later observation
                # can reattach with a fresh phone challenge.
                print("暂时无法核对原生审批，请在原会话检查。", file=sys.stderr)
            with _review_lock:
                if quiet:
                    _reviewed[key] = time.monotonic()
                else:
                    _reviewed.pop(key, None)
                if key not in _rescan:
                    _reviewing.remove(key)
                    return
                _rescan.remove(key)

    threading.Thread(target=run, daemon=True).start()


def interrupt_targets(cfg):
    """Never accept a local thread, turn, path, or grant from the relay."""
    with mobile_db() as db:
        if not db:
            return []
        rows = db.execute(
            """WITH active AS (
                   SELECT 'reply' AS kind,r.id AS mid,r.session,t.scope,b.thread,r.turn,r.started
                   FROM tracking t JOIN runs r USING(id) JOIN bindings b
                     ON b.scope=t.scope AND b.session=r.session AND b.mid=t.parent
                   WHERE r.turn IS NOT NULL
                   UNION ALL
                   SELECT 'desktop',mid,session,scope,thread,turn,started FROM desktop_runs)
               SELECT a.*,p.project,p.cwd,x.interrupt_epoch,k.project_key FROM active a
               JOIN interrupt_grants x USING(scope) JOIN inherited_grants k USING(scope)
               JOIN projects p USING(scope)
               WHERE p.reply=1 AND p.profile=? AND a.started>?
               ORDER BY a.started DESC LIMIT 32""",
            (profile_id(cfg), int(time.time()) - 30 * 86400),
        ).fetchall()
    return [
        dict(r)
        for r in rows
        if canonical_id(r["thread"])
        and canonical_id(r["turn"])
        and canonical_id(r["mid"])
        and r["session"] == session_key(r["scope"], r["thread"])
        and re.fullmatch(r"anp_[a-zA-Z0-9_-]{24}", r["project_key"])
        and (r["kind"] == "reply" or r["mid"] == stop_id(cfg, r["thread"], r["turn"]))
    ]


def interrupt_signed(row, ticket, request):
    fields = [
        "agentnote.interrupt.v1",
        request.get("id"),
        ticket,
        row["kind"],
        row["mid"],
        row["session"],
        row["project"],
    ]
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    proof = request.get("proof")
    return (
        canonical_id(request.get("id"))
        and isinstance(proof, str)
        and re.fullmatch("[0-9a-f]{64}", proof)
        and hmac.compare_digest(
            hmac.digest(row["project_key"].encode(), data, "sha256").hex(), proof
        )
    )


def interrupt_task(cfg, row, ticket, request):
    if not interrupt_signed(row, ticket, request):
        return "failed"

    def live():
        latest, state = agent.snapshot(row)
        return (
            latest["id"] == row["turn"]
            and state in ("running", "approval")
            and configuration() == cfg
            and row in interrupt_targets(cfg)
        )

    sent = False
    try:
        with daemon() as conn:
            agent = LocalCodex(conn, row["thread"])
            agent.initialize()
            if not live():
                return "failed"
            claim = dict(action="interrupt_consume", source=cfg[2], ticket=ticket, id=request["id"])
            before = time.monotonic()
            if (
                post(cfg, claim).get("ok") is not True
                or not live()
                or time.monotonic() - before >= 12
            ):
                return "failed"
            # A lost reply can only lead to a status check, never another
            # interrupt. An unrelated or later turn has a different turnId.
            sent = True
            agent.call("turn/interrupt", threadId=row["thread"], turnId=row["turn"], _timeout=6)
            until = time.monotonic() + 5
            while True:
                latest, _ = agent.snapshot(row)
                if latest["id"] != row["turn"]:
                    return "unknown"
                if latest["status"] == "interrupted":
                    return "interrupted"
                if latest["status"] != "inProgress":
                    return "failed"
                if time.monotonic() >= until:
                    return "unknown"
                time.sleep(0.3)
    except BRIDGE_ERRORS:
        return "unknown" if sent else "failed"


def interrupt_once(cfg, offers):
    # Each offer belongs to this process and this exact local tracking row.
    # Refresh the nonce on restart, revocation, or loss of connectivity.
    # Bound its lifetime even if the relay keeps returning empty polls.
    active = {}
    for row in interrupt_targets(cfg):
        prior = offers.get(row["mid"])
        now = time.monotonic()
        if not prior or prior[0] != row or now - prior[2] >= 20 or now - prior[3] >= 300:
            prior = (row, str(uuid4()), now, now)
        active[row["mid"]] = prior
    offers.clear()
    offers.update(active)
    if not offers:
        return
    tasks = [
        dict(
            **task_ref(row, row["mid"], row["kind"]),
            ticket=ticket,
            key_id=hashlib.sha256(row["project_key"].encode()).hexdigest()[:24],
        )
        for row, ticket, _, _ in offers.values()
        if ticket
    ]
    if not tasks:
        return
    result = post(cfg, dict(action="interrupt_poll", source=cfg[2], tasks=tasks))
    request = result.get("request")
    renew = result.get("renew", [])
    for mid, (row, ticket, stamp, issued) in list(offers.items()):
        now = time.monotonic()
        if ticket and now - stamp < 20 and now - issued < 300:
            if isinstance(renew, list) and ticket in renew:
                del offers[mid]
                continue
            offers[mid] = row, ticket, now, issued
            if (
                isinstance(request, dict)
                and request.get("ticket") == ticket
                and canonical_id(request.get("id"))
            ):
                # Retire before any side effect. If a result is lost, only a
                # new signed decision on a new nonce can issue another stop.
                offers[mid] = row, None, now, issued
                status = interrupt_task(cfg, row, ticket, request)
                post(
                    cfg,
                    dict(
                        action="interrupt_result",
                        source=cfg[2],
                        ticket=ticket,
                        id=request["id"],
                        status=status,
                    ),
                )
                return


def interrupt_worker(cfg, watch):
    offers = {}
    checked = False
    while bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            if not checked:
                code, caps = api(cfg[0], "/api/version?bridge=1")
                if code == 200:
                    if caps.get("supports_interrupt") is not True:
                        return
                    checked = True
            if checked:
                interrupt_once(cfg, offers)
        except BRIDGE_ERRORS:
            print("暂时无法确认手机停止请求，请在原终端核对。", file=sys.stderr)
        time.sleep(5 if checked else 30)


def approval_worker(cfg, watch):
    profile, node = profile_id(cfg), listener_node()
    # A v0.9.7 cloud cannot issue live challenges. Leave the synchronous
    # hook in control until a compatible bridge is running.
    while bridge_continue(watch):
        try:
            status, capabilities = api(cfg[0], "/api/version?bridge=1")
            if status == 200:
                if capabilities.get("supports_native_approvals") is not True:
                    return
                break
        except BRIDGE_ERRORS:
            pass
        time.sleep(8)
    refresh = 0
    while bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            with mobile_db() as db:
                if db is None:
                    return
                now = int(time.time())
                if now >= refresh:
                    db.execute("DELETE FROM approval_listeners WHERE stamp<?", (now - 30,))
                    db.execute("DELETE FROM approval_signals WHERE stamp<?", (now - 60,))
                    db.execute(
                        "INSERT OR REPLACE INTO approval_listeners VALUES(?,?,?)",
                        (profile, node, now),
                    )
                    refresh = now + 8
                rows = db.execute(
                    """SELECT s.*,p.cwd,p.project FROM approval_signals s
                    JOIN projects p USING(scope) WHERE p.profile=? AND node=? AND stamp>=? LIMIT 12""",
                    (profile, node, now - 60),
                ).fetchall()
                for entry in rows:
                    db.execute(
                        "DELETE FROM approval_signals WHERE scope=? AND node=? AND thread=? AND turn=? AND stamp=?",
                        tuple(entry[k] for k in ("scope", "node", "thread", "turn", "stamp")),
                    )
            for entry in rows:
                row = dict(entry, session=session_key(entry["scope"], entry["thread"]))
                schedule_review(cfg, row, entry["turn"], fresh=True)
        except BRIDGE_ERRORS:
            print("暂时无法检查本机审批状态。", file=sys.stderr)
        time.sleep(1)


class NativeReview(LocalCodex):
    """A separate subscription to an already loaded, waiting thread. Never starts a turn."""

    def __init__(self, conn, row):
        super().__init__(conn, row["thread"])
        self.row = row
        self.pending = {}
        self.resolved = set()
        self.ended = False

    def read(self, deadline):
        obj = super().read(deadline)
        if not obj:
            return obj
        params = obj.get("params") or {}
        if params.get("threadId") != self.thread:
            return obj
        method = obj.get("method")
        if method == "serverRequest/resolved":
            rid = params.get("requestId")
            self.resolved.add(rid)
            self.pending.pop(rid, None)
        elif method == "turn/completed":
            self.ended = True
        elif method == "item/completed":
            for rid, request in list(self.pending.items()):
                if request["params"]["itemId"] == params["item"]["id"]:
                    self.resolved.add(rid)
                    self.pending.pop(rid, None)
        elif method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            rid = obj.get("id")
            if (
                type(rid) in (int, str)
                and rid != ""
                and rid not in self.resolved
                and params.get("turnId") == self.row["turn"]
                and isinstance(params.get("itemId"), str)
                and params["itemId"]
            ):
                if rid in self.pending and self.pending[rid] != obj:
                    self.ended = True
                else:
                    self.pending[rid] = obj
        return obj

    def waiting(self):
        latest, state = self.snapshot(self.row)
        return not self.ended and state == "approval" and latest["id"] == self.row["turn"]

    def review_details(self, obj):
        p = obj["params"]
        reason = p.get("reason") or ""
        reject = "decline"
        if obj["method"] == "item/commandExecution/requestApproval":
            if (
                p.get("kind", "command") not in ("command", "humanCommand")
                or p.get("environmentId") not in ("local", None)
                or p.get("networkApprovalContext") is not None
                or p.get("additionalPermissions") is not None
                or p.get("proposedNetworkPolicyAmendments")
                or p.get("cwd") != self.row["cwd"]
            ):
                return
            choices = p.get("availableDecisions")
            if choices is not None:
                if not isinstance(choices, list) or "accept" not in choices:
                    return
                if "decline" not in choices:
                    if "cancel" not in choices:
                        return
                    reject = "cancel"
            tool, command = "Bash", p.get("command")
        else:
            if p.get("grantRoot") is not None:
                return
            page = self.call(
                "thread/items/list",
                threadId=self.thread,
                turnId=self.row["turn"],
                sortDirection="desc",
                limit=12,
                deferOutput={},
            )
            matches = [
                e["item"]
                for e in page["data"]
                if e.get("turnId") == self.row["turn"]
                and e["item"].get("id") == p["itemId"]
                and e["item"].get("type") == "fileChange"
                and e["item"].get("status") == "inProgress"
            ]
            if len(matches) != 1 or not matches[0].get("changes"):
                return
            lines = []
            for change in matches[0]["changes"]:
                kind = change["kind"]
                if (
                    not change["path"]
                    or kind["type"] not in ("update", "delete", "add")
                    or not isinstance(change["diff"], str)
                    or not change["diff"].strip()
                ):
                    return
                path = json.dumps(change["path"], ensure_ascii=False)
                if kind.get("move_path"):
                    path += " → " + json.dumps(kind["move_path"], ensure_ascii=False)
                lines.append(kind["type"] + "  " + path + "\n" + change["diff"])
            tool, command = "apply_patch", "\n".join(lines)
        # Apply the same length, sensitive-content and control character checks as the hook.
        details = approval_details(
            dict(
                tool_name=tool,
                session_id=self.thread,
                turn_id=p["turnId"],
                tool_input=dict(command=command, description=reason),
            )
        )
        if details:
            return (*details, reject)


def native_grant(cfg, row):
    project = approval_grant(cfg, row["cwd"])
    if (
        project
        and project["scope"] == row["scope"]
        and project["project"] == row["project"]
        and row["epoch"] == project["approval_epoch"]
        and session_key(row["scope"], row["thread"]) == row["session"]
    ):
        return project


def native_notice(cfg, row, item="status"):
    # The hook signal and heartbeat may race the same terminal prompt. Reuse
    # one opaque notice ID. Actionable requests always get their own nonce.
    notice = event_id(
        dict(
            hook_event_name="PermissionRequest",
            session_id=row["thread"],
            turn_id=row["turn"],
            tool_use_id="desktop:" + item,
        ),
        cfg[1],
        cfg[2],
    )
    post(
        cfg,
        dict(
            id=notice,
            source=cfg[2],
            kind="notify",
            category="permission",
            project=row["project"],
            session=row["session"],
            title="等待电脑审批",
            body="原会话正在等待审批，未取得可在手机核对的完整操作。请在电脑处理。",
        ),
    )


def review_native(cfg, row):
    """Only a verified live request, never a status flag, can receive a decision."""
    if not canonical_id(row["thread"]) or not canonical_id(row["turn"]):
        return
    with daemon() as conn:
        agent = NativeReview(conn, row)
        agent.call(
            "initialize",
            clientInfo=dict(name="agentnote", title="AgentNote", version=CLIENT_VERSION),
            capabilities=dict(experimentalApi=True, requiredHumanApproval=True),
        )
        agent.write({"method": "initialized"})
        # A hook can run just before the terminal prompt. Do not send an alert
        # if a different hook or the desktop has already answered.
        for delay in (0.25, 0.5, 1, 2, 3):
            time.sleep(delay)
            if agent.waiting():
                break
        else:
            return
        grant_row = grant(cfg, row["cwd"])
        if not grant_row or grant_row["scope"] != row["scope"] or configuration() != cfg:
            return
        project = native_grant(cfg, row)
        if not project or not approval_enabled(cfg, project, native=True):
            # Avoid a notification for transient, automatically settled flags.
            time.sleep(1)
            if agent.waiting():
                native_notice(cfg, row)
                return True
            return
        if not agent.waiting():
            return
        info = agent.call("thread/resume", threadId=agent.thread, excludeTurns=True)
        if (
            info["thread"]["id"] != agent.thread
            or info["thread"]["cwd"] != row["cwd"]
            or info["thread"]["status"]["type"] != "active"
        ):
            return
        if info.get("approvalsReviewer") != "user":
            # An automated reviewer must never trigger a phone-side grant.
            return True
        until = time.monotonic() + 2
        while not agent.pending and not agent.ended and time.monotonic() < until:
            if agent.read(until) is None:
                break
        if not agent.waiting():
            return
        if not agent.pending:
            native_notice(cfg, row)
            return True
        notified = False
        while agent.pending and not agent.ended:
            rid, obj = next(iter(agent.pending.items()))
            details = agent.review_details(obj)
            if not details:
                if not notified and agent.waiting() and rid in agent.pending:
                    native_notice(cfg, row, obj["params"]["itemId"])
                    notified = True
                agent.pending.pop(rid, None)
                continue
            if (
                not agent.waiting()
                or agent.pending.get(rid) != obj
                or native_grant(cfg, row) != project
            ):
                return
            relay_native(cfg, row, agent, project, rid, obj, details)
            agent.pending.pop(rid, None)
            agent.resolved.add(rid)
        return notified


def native_prefix(project, obj):
    # The phone can select a rule, never supply a rule. It must be the exact
    # token array offered by Codex, with an independent local grant.
    if (
        not dict(project).get("prefix_epoch")
        or obj["method"] != "item/commandExecution/requestApproval"
    ):
        return
    p = obj["params"]
    prefix = p.get("proposedExecpolicyAmendment")
    if (
        p.get("kind", "command") != "command"
        or not isinstance(prefix, list)
        or not 1 <= len(prefix) <= 64
        or not all(isinstance(arg, str) and arg.strip() and arg.isprintable() for arg in prefix)
        or sum(map(len, prefix)) > 2000
        or not isinstance(p.get("availableDecisions"), list)
    ):
        return
    choice = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": prefix}}
    if choice not in p["availableDecisions"]:
        return
    if not approval_details(
        dict(
            tool_name="Bash",
            session_id=p["threadId"],
            turn_id=p["turnId"],
            tool_input=dict(command=" ".join(prefix)),
        )
    ):
        return
    return prefix


def relay_native(cfg, row, agent, project, rid, obj, details):
    tool, command, reason, reject = details
    key = project["project_key"].encode()
    ticket = dict(id=str(uuid4()), source=cfg[2])
    request = dict(
        action="approval_request",
        **ticket,
        project=row["project"],
        session=row["session"],
        live=True,
        reject=reject,
        key_id=hashlib.sha256(key).hexdigest()[:24],
        tool=tool,
        command=command,
        reason=reason,
    )

    prefix = native_prefix(project, obj)
    if prefix:
        request["prefix"] = prefix

    def active():
        return (
            agent.waiting() and agent.pending.get(rid) == obj and native_grant(cfg, row) == project
        )

    consumed = False
    try:
        result = post(cfg, request)
        if result.get("state") != "waiting":
            return
        while True:
            until = time.monotonic() + 2.5
            while rid in agent.pending and not agent.ended and time.monotonic() < until:
                if agent.read(until) is None:
                    break
            if not active():
                return
            answer = post(cfg, dict(action="approval_poll", **ticket))
            if answer.get("state") == "waiting":
                continue
            decision = approval_decision(request, answer, key)
            if (
                not decision
                or not active()
                or not approval_enabled(cfg, project, native=True)
                or not active()
            ):
                return
            ack = post(cfg, dict(action="approval_close", **ticket, handled=True))
            consumed = ack.get("ok") is True
            # Drain cancellation/resolution events across the final network
            # round trip. This socket can reply only to this exact RPC id.
            if consumed and active():
                if decision == "prefix":
                    if not prefix or native_prefix(project, obj) != prefix:
                        return
                    choice = {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": prefix}}
                else:
                    choice = "accept" if decision == "allow" else reject
                agent.write(dict(id=rid, result=dict(decision=choice)))
            return
    finally:
        if not consumed:
            post(cfg, dict(action="approval_close", **ticket, handled=False))


HEARTBEAT = 60
PROGRESS_INTERVAL = 15
MAX_PARALLEL = 6
BRIDGE_ERRORS = (
    AgentNoteError,
    OSError,
    http.client.HTTPException,
    ValueError,
    KeyError,
    sqlite3.Error,
)


class TurnEnded(AgentNoteError):
    """A definite terminal outcome, as opposed to an unavailable transport."""


class VerifiedEnd(TurnEnded):
    """The exact latest local turn was interrupted or failed."""


def terminal_thread_matches(info, turn):
    status = info.get("status") or {}
    return not status.get("activeFlags") and (
        status.get("type") in ("idle", "notLoaded")
        or (status.get("type") == "systemError" and turn.get("status") == "failed")
    )


def confirmed_end(turn, tid, rid):
    items = turn.get("items") or []
    return (
        turn.get("id") == tid
        and turn.get("status") in ("failed", "interrupted")
        and any(item.get("type") == "userMessage" for item in items)
        and first_input_matches(items, rid)
    )


def task_ref(row, mid, kind, state=None):
    task = dict(kind=kind, id=mid, session=row["session"], project=row["project"])
    if state:
        task["state"] = state
    return task


TOOL_STEPS = {
    "commandExecution": "执行命令",
    "fileChange": "处理文件更改",
    "mcpToolCall": "调用工具",
    "dynamicToolCall": "调用工具",
    "webSearch": "检索网页",
    "imageView": "查看图片",
    "imageGeneration": "生成图片",
}
# Exclude code, paths, raw identifiers, credentials and likely command lines
# from otherwise public prose. This is a conservative filter, not a secret scanner.
PRIVATE_PROGRESS = re.compile(
    r"[/\\\x60<>{}@|$;=]|(?<![a-z])(?:token|password|secret|api[-_ ]?key|bearer)(?![a-z])"
    r"|(?:密钥|密码|令牌|验证码|配对码)|[a-z0-9_-]{30,}|\b(?:\d{1,3}\.){3}\d{1,3}\b"
    r"|(?<![a-z])(?:bash|sh|zsh|curl|wget|ssh|scp|sudo|sbatch|srun|git|pip|python\d*|rscript|node|npm|chmod|rm|cd|ls|cat|echo|grep|sed|awk)\s+\S"
    r"|--[a-z0-9]|(?:^|\s)[\w.-]+\.(?:sh|py|txt|log|json|csv|pdf|tsv|png|jpg|sql)\b",
    re.I,
)


def progress_step(item):
    """Project an allowlisted observation. Never serialize any RPC item itself."""
    if not isinstance(item, dict) or item.get("delivery") is not None or item.get("questions"):
        return None
    kind = item.get("type")
    if isinstance(kind, str) and kind in TOOL_STEPS:
        return dict(kind="tool", text=TOOL_STEPS[kind])
    if kind != "agentMessage" or item.get("phase") != "commentary":
        return None
    moderation = item.get("moderation")
    if moderation is not None:
        if not isinstance(moderation, dict) or moderation.get("moderated") is not False:
            return None
        display = moderation.get("display")
        if display is not None and (not isinstance(display, dict) or display.get("mode") != "show"):
            return None
    text = item.get("text")
    if not isinstance(text, str) or len(text) > 4096 or not text.isprintable():
        return None
    if not text.strip() or PRIVATE_VALUE.search(text) or PRIVATE_PROGRESS.search(text):
        return None
    text = " ".join(text.split())
    return dict(kind="commentary", text=text if len(text) <= 180 else text[:179] + "…")


def progress_active(row, identifier, kind):
    try:
        with mobile_db() as db:
            return (
                db is not None
                and db.execute(
                    """SELECT 1 FROM progress_runs WHERE scope=? AND session=? AND id=? AND kind=?""",
                    (row["scope"], row["session"], identifier, kind),
                ).fetchone()
                is not None
            )
    except BRIDGE_ERRORS:
        return False


class ReplyProgress:
    """Independent, bounded buffer. A burst must not displace a completion event."""

    def __init__(self, cfg, row, jid):
        self.cfg, self.row, self.jid = cfg, row, jid
        self.pending = deque(maxlen=12)
        self.sent = deque(maxlen=12)
        self.deadline = 0
        self.disabled = False

    def observe(self, turn, item):
        if self.disabled:
            return
        step = progress_step(item)
        if step and step not in self.sent and (turn, step) not in self.pending:
            self.pending.append((turn, step))

    def flush(self, turn, *, final=False):
        if self.disabled or not self.pending or (not final and time.monotonic() < self.deadline):
            return
        steps = [step for tid, step in self.pending if tid == turn]
        self.pending.clear()
        if not steps:
            return
        self.deadline = time.monotonic() + PROGRESS_INTERVAL
        try:
            verify_tracking(self.cfg, self.row)
            if not progress_active(self.row, self.jid, "reply"):
                self.disabled = True
                return
            task = dict(task_ref(self.row, self.jid, "reply"), progress=steps)
            result = heartbeat(self.cfg, [task], progress_only=True)
            if not result or self.jid not in result.get("progress_received", []):
                self.disabled = True
            else:
                self.sent.extend(steps)
        except (TypeError, *BRIDGE_ERRORS):
            # Progress is best-effort. Never block the normal result or replay an input.
            pass


def heartbeat(cfg, tasks, *, probe=False, progress_only=False):
    # A probe is always metadata-only. Downgrades can still accept the base heartbeat.
    data = dict(action="heartbeat", source=cfg[2], tasks=tasks)
    if probe:
        data["probe"] = True
    if progress_only:
        data["progress_only"] = True
    code, result = api(cfg[0], "/api/messages", cfg[1], data)
    if code == 422 and not probe:
        if not progress_only and any("desktop_link" in item for item in tasks):
            return heartbeat(
                cfg, [{k: v for k, v in item.items() if k != "desktop_link"} for item in tasks]
            )
        if not progress_only and any("progress" in item for item in tasks):
            plain = [{k: v for k, v in item.items() if k != "progress"} for item in tasks]
            return heartbeat(cfg, plain)
        return None
    require(code == 200 and isinstance(result.get("active"), list), "未确认任务跟踪状态。")
    return result


def verify_tracking(cfg, row):
    require(
        configuration() == cfg and bindings(cfg, session=row["session"]).get(row["session"]) == row,
        "会话或授权已变化，暂停跟踪。",
    )


def release_tracking(jid):
    with mobile_db() as db:
        db.execute("DELETE FROM tracking WHERE id=?", (jid,))
        db.execute("DELETE FROM progress_runs WHERE id=? AND kind='reply'", (jid,))


def track_turn(job, turn):
    with mobile_db() as db:
        updated = db.execute(
            "UPDATE runs SET turn=? WHERE id=? AND turn IS NULL", (turn, job["id"])
        )
        require(updated.rowcount == 1, "回合已记录，未重复处理。")


def finish_tracked(cfg, row, job, turn, text):
    verify_tracking(cfg, row)
    send_turn(cfg, row, row["thread"], turn, stop_id(cfg, row["thread"], turn), text, job["id"])
    release_tracking(job["id"])


def submit_tracked(agent, cfg, row, job, *, create_access=None):
    if job.get("progress_sync") is True and progress_active(row, job["id"], "reply"):
        agent.progress = ReplyProgress(cfg, row, job["id"])
    # Both callers durably mark the only start attempt. A lost ACK can
    # only trigger a read by exact clientUserMessageId, never replay.
    turn = agent.submit(row, job, create_access=create_access)
    track_turn(job, turn)
    receipt(cfg, job, "running", steerable=bool(row["steer"]))
    return turn, agent.wait(cfg, row, job, turn)


def guard_resume(cfg, job, row, expected, cold):
    # Persist before thread/resume. Even a lost RPC reply or a policy mismatch
    # can leave an idle thread behind. A fresh retry must still pass the cap.
    key = row["session"], row["scope"], row["mid"]
    if not cold:
        with mobile_db() as db:
            prior = db.execute(
                "SELECT epoch FROM resume_checks WHERE session=? AND scope=? AND parent=?", key
            ).fetchone()
        if prior is None:
            return False
        require(
            prior["epoch"] == row["resume_epoch"],
            "上次恢复后授权已改变，请先在电脑原会话完成一轮。",
        )
    require(
        resume_allowed(row) and expected["resume_epoch"] == row["resume_epoch"],
        "恢复授权已变化，请重新核对原节点和权限。",
    )
    check_before_submit(cfg, job, row, cold=True)
    if cold:
        with mobile_db() as db:
            db.execute(
                "INSERT OR REPLACE INTO resume_checks VALUES(?,?,?,?)", (*key, row["resume_epoch"])
            )
    return True


def run_job(cfg, job, expected):
    row = validate_job(cfg, job, "reply", expected)
    file_prompt(row, job)
    with ExitStack() as stack:
        try:
            conn = stack.enter_context(task_daemon())
            agent = LocalCodex(conn, row["thread"])
            if (rid := job.get("after_turn")) is not None:
                # The server knows a phone request UUID, never a Codex turn ID.
                require(
                    job.get("continue_after") and valid_job_id({"id": rid}),
                    "无法核实上一次追问编号。",
                )
                with mobile_db() as db:
                    run = db.execute(
                        """SELECT turn FROM runs WHERE id=? AND session=?
                           AND NOT EXISTS (SELECT 1 FROM tracking WHERE id=runs.id)""",
                        (rid, row["session"]),
                    ).fetchone()
                require(
                    run and canonical_id(run["turn"]) and run["turn"] != row["turn"],
                    "此电脑没有匹配的原回合记录，请核对原节点。",
                )
                agent.failed_turn = (run["turn"], rid)
            agent.attach(
                row, before_resume=lambda cold: guard_resume(cfg, job, row, expected, cold)
            )
            if job.get("model"):
                agent.check_model(job)
                agent.check_latest(row)
            check_before_submit(cfg, job, row, cold=bool(agent.resumed_access))
            with mobile_db() as db:
                db.execute(
                    "INSERT INTO tracking VALUES(?,?,?)", (job["id"], row["scope"], row["mid"])
                )
        except (TypeError, *BRIDGE_ERRORS) as exc:
            reason = (
                str(exc)
                if isinstance(exc, AgentNoteError) and "/" not in str(exc)
                else "无法核对电脑端的会话状态，请检查原节点和连接。"
            )
            raise BeforeSubmitError(reason) from exc
        # Never classify an error from submit or a lost ACK as safe to retry.
        turn, text = submit_tracked(agent, cfg, row, job)
    finish_tracked(cfg, row, job, turn, text)


def run_create(cfg, job, project):
    validate_create(project, job)
    file_prompt(project, job, creating=True)
    check_create_policy(cfg, project, job)
    jid, scope = job["id"], project["scope"]
    # Reserve before thread/start. A lost response may leave an empty thread,
    # but the same request must never start a second thread or a second turn.
    with mobile_db() as db:
        check_create_grant(db, cfg, project)
        saved = db.execute(
            "INSERT OR IGNORE INTO runs VALUES(?,?,NULL,?)", (jid, jid, int(time.time()))
        )
        require(saved.rowcount == 1, "已处理相同的新建请求，请在电脑核对。")
    with task_daemon() as conn:
        agent = LocalCodex(conn, None)
        agent.create(project, job)
        session = session_key(scope, agent.thread)
        with mobile_db() as db:
            check_create_grant(db, cfg, project)
            require(
                not db.execute("SELECT 1 FROM bindings WHERE thread=?", (agent.thread,)).fetchone(),
                "该会话已绑定，未提交新问题。",
            )
        result = post(
            cfg,
            dict(action="create_bind", source=cfg[2], id=jid, session=session, epoch=job["epoch"]),
        )
        require(result.get("ok") is True, "未确认新会话绑定，未提交问题。")
        check_create_policy(cfg, project, job)
        with mobile_db() as db:
            db.execute("BEGIN IMMEDIATE")
            check_create_grant(db, cfg, project)
            # No previous turn exists yet. The request UUID is a temporary
            # anchor for steering and recovery, never a resumable Codex turn.
            db.execute(
                "INSERT INTO bindings VALUES(?,?,?,?,?,?)",
                (session, scope, agent.thread, jid, job["parent_id"], int(time.time())),
            )
            db.execute("UPDATE runs SET session=? WHERE id=?", (session, jid))
            db.execute("INSERT INTO tracking VALUES(?,?,?)", (jid, scope, job["parent_id"]))
            if job.get("progress_sync") is True:
                register_progress(db, scope, session, jid, "reply")
        row = bindings(cfg, session=session)[session]
        turn, text = submit_tracked(agent, cfg, row, job, create_access=project["access"])
    finish_tracked(cfg, row, job, turn, text)


def pending_tasks(cfg):
    with mobile_db() as db:
        if db is None:
            return []
        return db.execute(
            """SELECT r.id,r.session,r.turn,r.started,t.parent,t.scope
            FROM tracking t JOIN runs r ON r.id=t.id JOIN projects p ON p.scope=t.scope
            WHERE p.profile=? ORDER BY r.started""",
            (profile_id(cfg),),
        ).fetchall()


def recover_job(cfg, job, row):
    """Recover a submitted phone job by identity; never issue turn/start."""
    jid = job["id"]
    if row is None or row["scope"] != job["scope"] or row["mid"] != job["parent"]:
        release_tracking(jid)
        return
    verify_tracking(cfg, row)
    require(row["session"] == session_key(row["scope"], row["thread"]), "会话绑定异常。")
    probe = heartbeat(cfg, [task_ref(row, jid, "reply")], probe=True)
    turn = job["turn"]
    expired = jid in probe.get("expired", [])
    if not expired and jid not in probe["active"] and jid not in probe.get("received", []):
        # The final POST may have committed just before the connection died.
        result = probe.get("result_ids", {}).get(jid)
        if turn and result == stop_id(cfg, row["thread"], turn):
            verify_tracking(cfg, row)
            remember_turn(row, result, row["thread"], turn, replyable=True, job_id=jid)
        release_tracking(jid)
        return
    with task_daemon() as conn:
        agent = LocalCodex(conn, row["thread"])
        agent.initialize()
        latest, _ = agent.snapshot(row)
        if not turn:
            # Only an exact local request ID can close the submission/ACK gap.
            # Never infer ownership from prompt contents or timestamps.
            candidate = agent.latest_turn("summary")
            if candidate["id"] != latest["id"] or not first_input_matches(
                candidate.get("items") or [], jid, require_id=True
            ):
                if expired:
                    release_tracking(jid)
                    return
                raise AgentNoteError("尚未确认原追问，未重复提交。")
            turn = latest["id"]
            track_turn(job, turn)
        if latest["id"] != turn:
            if expired:
                # The cloud already closed this claim. Sending a failure for
                # an unverified expired turn would be rejected on every poll.
                release_tracking(jid)
                return
            raise TurnEnded("原会话已进入新回合，无法继续同步旧回合。")
        if expired or jid in probe.get("received", []):
            verify_tracking(cfg, row)
            # Old servers reject unknown receipt fields and never offer expired jobs.
            extra = {"verified_start": True} if expired else {}
            receipt(cfg, job, "running", steerable=bool(row["steer"]), **extra)
        text = agent.wait(cfg, row, job, turn, recovering=True)
    finish_tracked(cfg, row, job, turn, text)


def progress_page(agent, turn):
    """Read only this turn's recent items, with no resume or permission response."""
    try:
        page = agent.call(
            "thread/items/list",
            threadId=agent.thread,
            turnId=turn,
            sortDirection="desc",
            limit=12,
            deferOutput={},
            _timeout=2,
        )
    except AgentNoteError:
        # Older stores may only expose the most recent assistant item in a
        # summary. Do not resume, fetch full logs or assume the latest turn is ours.
        page = agent.call(
            "thread/turns/list",
            threadId=agent.thread,
            itemsView="summary",
            limit=1,
            sortDirection="desc",
            _timeout=1,
        )
        latest = page["data"][0] if page.get("data") else {}
        if latest.get("id") != turn or latest.get("status") != "inProgress":
            return []
        items = latest.get("items")
        if not isinstance(items, list):
            return []
        for item in reversed(items[-12:]):
            step = progress_step(item)
            if step and step["kind"] == "commentary":
                return [step]
        return []
    entries = page["data"]
    if not isinstance(entries, list) or len(entries) > 12:
        return []
    result = []
    for entry in reversed(entries):
        if not isinstance(entry, dict) or entry.get("turnId") != turn:
            continue
        step = progress_step(entry.get("item"))
        if step and step not in result:
            result.append(step)
    return result


def heartbeat_batches(tasks):
    # Preserve the original 40-task bound and account for optional UTF-8 text.
    batch, used = [], 0
    for task in tasks:
        size = len(json.dumps(task, ensure_ascii=False).encode()) + 2
        if batch and (len(batch) == 40 or used + size > 32000):
            yield batch
            batch, used = [], 0
        batch.append(task)
        used += size
    if batch:
        yield batch


def desktop_target(cfg, expected):
    """Resolve only an original, currently observed desktop turn on this node."""
    with mobile_db() as db:
        if db is None or configuration() != cfg:
            return None
        row = db.execute(
            """SELECT d.*,p.cwd,p.project,p.reply,p.steer,i.project_key,l.desktop_steer_epoch
               FROM desktop_runs d JOIN projects p USING(scope)
               JOIN inherited_grants i USING(scope) JOIN desktop_steer_grants l USING(scope)
               WHERE p.profile=? AND p.reply=1 AND p.steer=1 AND d.session=?
               AND NOT EXISTS(SELECT 1 FROM runs r WHERE r.session=d.session AND r.turn=d.turn)
               AND NOT EXISTS(SELECT 1 FROM tracking t JOIN runs r USING(id) WHERE r.session=d.session)
               AND NOT EXISTS(SELECT 1 FROM recovery_receipts c WHERE c.session=d.session)""",
            (profile_id(cfg), expected["session"]),
        ).fetchone()
    if (
        not row
        or any(
            row[k] != expected[k]
            for k in (
                "session",
                "scope",
                "thread",
                "turn",
                "mid",
                "cwd",
                "project",
                "desktop_steer_epoch",
            )
        )
        or session_key(row["scope"], row["thread"]) != row["session"]
        or stop_id(cfg, row["thread"], row["turn"]) != row["mid"]
    ):
        return None
    return row


def desktop_steer(cfg, expected):
    # Unlike a phone turn there is no continuation binding yet. The signed
    # target and running_id are both the desktop Stop UUID, never a raw thread.
    row = desktop_target(cfg, expected)
    if not row:
        return
    mid = row["mid"]
    job = post(cfg, dict(action="claim", sessions=[row["session"]], running_id=mid, source=cfg[2]))[
        "job"
    ]
    if not job:
        return
    try:
        require(
            valid_job_id(job)
            and job.get("mode") == "steer"
            and job.get("parent_id") == mid
            and job.get("running_id") == mid
            and job.get("session") == row["session"]
            and job.get("project") == row["project"]
            and isinstance(job.get("text"), str)
            and 1 <= len(job["text"]) <= 4000
            and job["text"].strip()
            and FILE_MARKER not in job["text"]
            and not job.get("after_turn"),
            "电脑回合已变化，未追加。",
        )
        verify_permission(row, job, "steer", mid)
        with mobile_db() as db:
            # Durable reservation also covers a dropped turn/steer response.
            require(
                db.execute(
                    "INSERT OR IGNORE INTO runs VALUES(?,?,NULL,?)",
                    (job["id"], row["session"], int(time.time())),
                ).rowcount
                == 1,
                "已处理相同消息，请在电脑核对。",
            )
        with daemon() as conn:
            agent = LocalCodex(conn, row["thread"])
            agent.initialize()
            require(content_policy(cfg, row, job_id=job["id"])[1], "追加请求已失效。")
            latest, state = agent.snapshot(row)
            require(
                state == "running"
                and latest["id"] == row["turn"]
                and agent.direct_input
                and desktop_target(cfg, row) == row,
                "电脑回合已结束、等待操作或授权已变化。",
            )
            agent.submit(row, job, row["turn"])
    except Exception as exc:
        report_failure(cfg, job, exc)
    else:
        receipt(cfg, job, "completed")


def finish_watch(cfg, row, agent):
    """An explicit mid-turn link can predate Hook installation."""
    try:
        answer = agent.final_text(row["turn"])
    except TurnEnded:
        # The exact turn completed without a public answer. Close the activity
        # via the normal generic Stop, without creating a reply binding.
        answer = None
    with mobile_db() as db:
        if (
            configuration() != cfg
            or not db.execute(
                """SELECT 1 FROM live_watches w JOIN desktop_runs d USING(session,scope,turn)
               JOIN history_grants h USING(scope,history_epoch) JOIN projects p USING(scope)
               WHERE p.profile=? AND p.reply=1 AND d.mid=? AND d.session=? AND d.turn=?
               AND NOT EXISTS(SELECT 1 FROM delivered_turns WHERE session=d.session AND mid=d.mid)
               AND NOT EXISTS(SELECT 1 FROM tracking JOIN runs USING(id) WHERE session=d.session)""",
                (profile_id(cfg), row["mid"], row["session"], row["turn"]),
            ).fetchone()
        ):
            return
    # The regular Stop and this fallback share the same idempotency key.
    deliver(
        dict(
            hook_event_name="Stop",
            session_id=row["thread"],
            turn_id=row["turn"],
            cwd=row["cwd"],
            last_assistant_message=answer,
        ),
        "Stop",
    )


def observe_desktop(cfg, *, refresh=True, sent=None):
    """Observe exact turns from a local Hook or an explicit verified live link."""
    with mobile_db() as db:
        if db is None:
            return
        rows = db.execute(
            """SELECT d.*,p.cwd,p.project,r.id AS share,w.turn AS watched,l.desktop_steer_epoch
               FROM desktop_runs d JOIN projects p USING(scope)
               LEFT JOIN live_watches w USING(session,scope,turn)
               LEFT JOIN desktop_steer_grants l USING(scope)
               LEFT JOIN progress_runs r ON r.scope=p.scope AND r.session=d.session
                 AND r.id=d.mid AND r.kind='desktop'
               WHERE p.profile=? AND d.started>? AND (? OR r.id IS NOT NULL OR w.turn IS NOT NULL OR l.scope IS NOT NULL)
               ORDER BY d.started DESC""",
            (profile_id(cfg), int(time.time()) - 30 * 86400, refresh),
        ).fetchall()
    if sent is None:
        sent = {}
    for key in sent.keys() - {r["mid"] for r in rows}:
        del sent[key]
    if not rows:
        return
    observations = []
    ended = []
    with daemon() as conn:
        agent = LocalCodex(conn, None)
        agent.initialize()
        for row in rows:
            if row["session"] != session_key(row["scope"], row["thread"]):
                continue
            agent.thread = row["thread"]
            try:
                latest, state = agent.snapshot(row)
            except BRIDGE_ERRORS:
                continue
            if latest["id"] == row["turn"] and latest["status"] in ("failed", "interrupted"):
                ended.append(row)
            elif latest["id"] == row["turn"] and latest["status"] == "completed" and row["watched"]:
                try:
                    finish_watch(cfg, row, agent)
                except BRIDGE_ERRORS:
                    continue
            elif latest["id"] != row["turn"] or latest["status"] == "completed":
                # An asynchronous submit hook can arrive before the turn is visible.
                if time.time() - row["started"] > HEARTBEAT:
                    clear_observation(row["session"], row["turn"])
            elif state:
                if state == "approval":
                    schedule_review(cfg, row, row["turn"])
                else:
                    forget_review(row, row["turn"])
                current = grant(cfg, row["cwd"])
                if current and current["scope"] == row["scope"]:
                    full = refresh or row["watched"] or row["desktop_steer_epoch"]
                    task = task_ref(row, row["mid"], "desktop", state if full else None)
                    if row["desktop_steer_epoch"] and desktop_target(cfg, row):
                        task["desktop_link"] = dict(
                            permission_mode="inherit",
                            key_id=digest(current["project_key"].encode())[:24],
                            steerable=state == "running" and getattr(agent, "direct_input", False),
                        )
                    observations.append((row, task))
        # Status checks have priority. An optional read failure or an oversized
        # item must not prevent heartbeats for the other active conversations.
        until = time.monotonic() + 3
        for row, task in observations:
            if not row["share"] or time.monotonic() >= until:
                continue
            agent.thread = row["thread"]
            try:
                entries = progress_page(agent, row["turn"])
                if entries and sent.get(row["mid"]) != entries:
                    task["progress"] = entries
            except Exception:
                # A WebSocket size error may have closed this optional read.
                # Keep the statuses already collected on the same connection.
                continue
    tasks, updates, pending = [], [], []
    targets = {
        row["mid"]: row
        for row, task in observations
        if task.get("desktop_link", {}).get("steerable")
    }
    for row, task in observations:
        if "progress" in task and not progress_active(row, task["id"], "desktop"):
            task.pop("progress")
        if "state" in task:
            tasks.append(task)
        elif "progress" in task:
            updates.append(task)
    for batch in (*heartbeat_batches(tasks), *heartbeat_batches(updates)):
        require(configuration() == cfg, "配置已变化。")
        result = (
            heartbeat(cfg, batch)
            if "state" in batch[0]
            else heartbeat(cfg, batch, progress_only=True)
        )
        if result and isinstance(result.get("desktop_pending"), list):
            pending.extend(
                task["id"]
                for task in batch
                if task["id"] in targets
                and task["id"] in result["active"]
                and task["id"] in result["desktop_pending"]
            )
        for task in batch:
            if "progress" not in task:
                continue
            if result and task["id"] in result.get("progress_received", []):
                sent[task["id"]] = task["progress"]
            else:
                # Permission was withdrawn or the server downgraded during the turn.
                with mobile_db() as db:
                    db.execute(
                        "DELETE FROM progress_runs WHERE id=? AND kind='desktop'", (task["id"],)
                    )
    for mid in pending:
        try:
            desktop_steer(cfg, targets[mid])
        except BRIDGE_ERRORS:
            continue
    # Interrupt hooks may never run after a daemon failure. Close only the
    # exact observed activity. Keep it for retry if the cloud is unavailable.
    for row in ended:
        require(configuration() == cfg, "配置已变化。")
        current = grant(cfg, row["cwd"])
        if not current or current["scope"] != row["scope"]:
            continue
        result = post(
            cfg,
            dict(
                action="activity",
                id=row["mid"],
                source=cfg[2],
                project=row["project"],
                session=row["session"],
                prompt_allowed=bool(current["epoch"]),
                started_at=row["started"],
                state="interrupted",
            ),
        )
        if result.get("ok") is True:
            clear_observation(row["session"], row["turn"])
            finish_prompt(current, row["session"], row["turn"])
            sent.pop(row["mid"], None)


def stop_id(cfg, thread, turn):
    # Identical on a desktop Stop, a bridge result and a later history import.
    event = dict(hook_event_name="Stop", session_id=thread, turn_id=turn)
    return event_id(event, cfg[1], cfg[2])


class HistoryError(AgentNoteError):
    """A fixed reason code, never an exception message from Codex or HTTP."""


@contextmanager
def history_step(code):
    try:
        yield
    except HistoryError:
        raise
    except Exception as exc:
        if getattr(getattr(exc, "sent", None), "code", None) == 1009:
            code = "oversize"
        raise HistoryError(code) from None


def saved_pages(agent, method, **params):
    cursors = set()
    while True:
        with history_step("list" if method == "thread/list" else "turns"):
            page = agent.call(method, **params)
            yield from page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return
        require(
            isinstance(cursor, str) and cursor not in cursors,
            "电脑端翻页标记异常，已停止本次读取。",
        )
        cursors.add(cursor)
        params["cursor"] = cursor


HISTORY_SOURCES = ("cli", "vscode", "appServer", "exec")


def original_thread(info, row):
    # Codex may list a directory under its symlink and read it under its
    # canonical path. Apply the same exact directory check as the Stop hook.
    cwd = info.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return False
    try:
        directory = str(Path(cwd).resolve(strict=True))
    except (ValueError, RuntimeError, OSError):
        return False
    return (
        canonical_id(info.get("id"))
        and directory == row["cwd"]
        and info.get("source") in HISTORY_SOURCES
        and info.get("ephemeral") is False
        and not info.get("parentThreadId")
        and not info.get("forkedFromId")
        and not info.get("attachedToThreadId")
        and not info.get("agentRole")
        and not info.get("agentNickname")
    )


def saved_threads(agent, row, *, connecting=None):
    # Rebuild the mapping locally on demand. The server never supplies a path,
    # Codex ID or cursor and cannot select a thread outside this exact grant.
    seen = set()
    for archived in (False, True):
        for info in saved_pages(
            agent,
            "thread/list",
            cwd=row["cwd"],
            sourceKinds=list(HISTORY_SOURCES),
            currentAccountOnly=True,
            modelProviders=[],
            sortKey="updated_at",
            limit=50,
            archived=archived,
        ):
            if original_thread(info, row) and info["id"] not in seen:
                seen.add(info["id"])
                session = session_key(row["scope"], info["id"])
                if session == connecting and (archived or info.get("archived")):
                    raise HistoryError("connect_archived")
                yield session, info


def discovery_label(value):
    if not isinstance(value, str) or PRIVATE_VALUE.search(value):
        return ""
    label = " ".join(value.split())
    label = "".join(c for c in label if c.isprintable()).strip()
    if PRIVATE_VALUE.search(label):
        return ""
    return label if len(label) <= 48 else label[:47] + "…"


def discover_history(agent, row, *, titles=False, previews=False):
    for session, info in saved_threads(agent, row):
        uid = UUID(bytes=bytes.fromhex(session[:32]), version=4)
        entry = dict(id=str(uid), session=session, updated=info["updatedAt"])
        if titles:
            # Thread.name is the optional Codex title. Thread.preview is usually
            # the first user input and has a separate, per-request opt-in.
            title = discovery_label(info.get("name"))
            if title:
                entry["title"] = title
            elif not info.get("name") and previews and row["epoch"]:
                preview = discovery_label(info.get("preview"))
                if preview:
                    entry["preview"] = preview
        yield entry


def final_answer(items):
    # Only the explicit final answer, or the terminal assistant text of a legacy turn.
    # Exclude commentary, command output, attachments, reasoning, and structured metadata.
    last = next(
        (
            item
            for item in reversed(items)
            if item.get("type") == "agentMessage" and item.get("phase") == "final_answer"
        ),
        items[-1] if items else {},
    )
    moderation = last.get("moderation") or {}
    answer = last.get("text")
    if (
        last.get("type") != "agentMessage"
        or last.get("phase") not in (None, "final_answer")
        or last.get("delivery")
        or moderation.get("moderated")
        or (moderation.get("display") or {}).get("mode", "show") != "show"
        or not isinstance(answer, str)
        or not answer.strip()
        or PRIVATE_VALUE.search(answer)
    ):
        return None
    return answer.strip()


def history_text(items, prompts):
    answer = final_answer(items)
    if not answer:
        return None
    result = dict(full_text=answer[:120000], truncated=len(answer) > 120000)
    if prompts:
        prompt = "\n".join(
            part["text"]
            for item in items
            if item.get("type") == "userMessage"
            for part in item.get("content", [])
            if part.get("type") == "text" and isinstance(part.get("text"), str)
        )
        if prompt[:PROMPT_LIMIT].strip() and not PRIVATE_VALUE.search(prompt):
            result.update(
                desktop_prompt=prompt[:PROMPT_LIMIT], prompt_truncated=len(prompt) > PROMPT_LIMIT
            )
    return result


def saved_thread(agent, row, wanted, *, connect=False):
    candidates = saved_threads(agent, row, connecting=wanted if connect else None)
    thread = next((info["id"] for key, info in candidates if key == wanted), None)
    if not thread:
        raise HistoryError("not_found")
    with history_step("read"):
        info = agent.call("thread/read", threadId=thread, includeTurns=False)["thread"]
    if not original_thread(info, row) or info["id"] != thread:
        raise HistoryError("changed")
    if connect and info.get("archived"):
        raise HistoryError("connect_archived")
    return info


def first_input_matches(items, rid, *, require_id=False):
    # A later userMessage can represent a steer. Never match on that alone.
    first = next((item for item in items if item.get("type") == "userMessage"), {})
    return first.get("clientId") == rid or (not require_id and first.get("clientId") is None)


def linked_replies(job):
    """Ordinary imports stay read-only, even when a later Stop has advanced the binding."""
    ids = job.get("past_replies")
    if not (
        isinstance(ids, list)
        and 1 <= len(ids) <= 100
        and all(valid_job_id({"id": rid}) for rid in ids)
    ):
        return {}
    marks = ",".join("?" for _ in ids)
    with mobile_db() as db:
        return dict(
            db.execute(
                f"""SELECT turn,id FROM runs WHERE session=? AND turn IS NOT NULL
               AND id IN ({marks}) GROUP BY turn HAVING count(*)=1""",
                (job["session"], *ids),
            )
        )


def saved_turns(agent, cfg, row, job, *, hint=None):
    limit = job.get("limit", 10)
    start, end = job.get("from_ts"), job.get("to_ts")
    require(
        type(limit) is int
        and limit in (10, 30, 100, 0)
        and all(t is None or type(t) is int and t >= 0 for t in (start, end))
        and (start is None or end is None or start < end),
        "历史范围无效。",
    )
    info = saved_thread(agent, row, job.get("session"))
    thread = info["id"]
    status = info.get("status") or {}
    if hint is not None and status.get("type") == "active" and not info.get("archived"):
        hint["live_state"] = (
            "approval" if "waitingOnApproval" in (status.get("activeFlags") or []) else "running"
        )
    replies = linked_replies(job)
    returned = set()
    # Summary includes the final answer, but can omit later user inputs.
    # Read full items when prompts were requested so we can filter all of them.
    prompts = job.get("prompts") is True and bool(row["epoch"])
    for turn in saved_pages(
        agent,
        "thread/turns/list",
        threadId=thread,
        sortDirection="desc",
        limit=2,
        itemsView="full" if prompts else "summary",
    ):
        stamp = turn.get("startedAt") or turn.get("completedAt")
        tid = turn.get("id")
        if (
            turn.get("status") != "completed"
            or not canonical_id(tid)
            or tid in returned
            or type(stamp) is not int
            or stamp <= 0
            or (start is not None and stamp < start)
            or (end is not None and stamp >= end)
        ):
            continue
        rid = replies.get(tid)
        linked = rid and first_input_matches(turn["items"], rid)
        payload = history_text(turn["items"], prompts and not linked)
        if payload:
            if linked:
                payload["past_reply_id"] = rid
            returned.add(tid)
            yield dict(id=stop_id(cfg, thread, tid), created_at=stamp, **payload)
            if limit and len(returned) == limit:
                return


def recovery_run(cfg, row, job):
    """Identify an existing phone turn, never a prompt or a free choice of thread."""
    rid, session = job.get("recover_id"), job.get("session")
    key = row["project_key"]
    if (
        job.get("prompts") is not False
        or not valid_job_id({"id": rid})
        or not valid_job_id({"id": job.get("recover_parent")})
        or not isinstance(session, str)
        or job.get("permission_mode") != permission_mode(row)
        or job.get("key_id") != (digest(key.encode())[:24] if key else None)
    ):
        raise HistoryError("mismatch")
    old = bindings(cfg, session=session).get(session)
    if not (
        old
        and old["scope"] == row["scope"]
        and old["mid"] == job["recover_parent"]
        and canonical_id(old["thread"])
        and canonical_id(old["turn"])
        and session == session_key(row["scope"], old["thread"])
    ):
        raise HistoryError("no_binding")
    with mobile_db() as db:
        run = db.execute(
            """SELECT turn,started FROM runs WHERE id=? AND session=?
               AND NOT EXISTS (SELECT 1 FROM tracking WHERE id=runs.id)""",
            (rid, session),
        ).fetchone()
    if not run or not canonical_id(run["turn"]) or run["turn"] == old["turn"]:
        raise HistoryError("no_run")
    return old, run


def recovery_turn(agent, tid, view, *, verify_terminal=False):
    with history_step("turns"):
        turn = agent.latest_turn(view)
    if turn["id"] != tid:
        raise HistoryError("newer_turn")
    if turn["status"] == "inProgress":
        raise HistoryError("not_ready")
    if turn["status"] != "completed" and not (
        verify_terminal and turn["status"] in ("failed", "interrupted")
    ):
        raise HistoryError("not_completed")
    return turn


def resolve_receipt(cfg, task, recovered_id=None):
    # The server may have committed the answer just before a process/network
    # failure. Probe only the known job. No model request or re-upload here.
    rid = task["id"]
    if recovered_id is None:
        result = heartbeat(cfg, [task_ref(task, rid, "reply")], probe=True)
        recovered_id = result["result_ids"].get(rid)
    match = recovered_id == stop_id(cfg, task["thread"], task["turn"])
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if configuration() != cfg:
            raise HistoryError("access")
        if match:
            # Never re-create a revoked binding or rewind over a newer Stop.
            db.execute(
                """UPDATE bindings SET mid=?,turn=?,updated=?
                   WHERE scope=? AND session=? AND thread=? AND mid=? AND turn=?
                   AND EXISTS(SELECT 1 FROM recovery_receipts WHERE id=? AND scope=bindings.scope
                     AND session=bindings.session AND parent=bindings.mid AND prior_turn=bindings.turn
                     AND turn=?)""",
                (
                    recovered_id,
                    task["turn"],
                    int(time.time()),
                    task["scope"],
                    task["session"],
                    task["thread"],
                    task["parent"],
                    task["prior_turn"],
                    rid,
                    task["turn"],
                ),
            )
        db.execute("DELETE FROM recovery_receipts WHERE id=?", (rid,))
    return match


def history_generation(row, resume_epoch):
    # Include reply and resume consent without adding fields to the legacy
    # claim. Changing either invalidates a connection queued before the change.
    material = row["history_epoch"] + (row["epoch"] or "")
    if row["reply"]:
        material += ":reply:" + (resume_epoch or "")
    return digest(material.encode())[:32]


def connection_slot(db, cfg, task, *, active_turn=None):
    """Compare local consent and the parent before staging and committing."""
    if configuration() != cfg:
        raise HistoryError("access")
    row = management_row(db, profile_id(cfg), task["cwd"])
    if (
        not row
        or not row["reply"]
        or row["scope"] != task["scope"]
        or not row["history_epoch"]
        or history_generation(row, row["resume_epoch"]) != task["generation"]
    ):
        raise HistoryError("access")
    if db.execute(
        """SELECT 1 FROM desktop_runs WHERE session=:session AND (:active IS NULL OR turn!=:active)
           UNION ALL SELECT 1 FROM recovery_receipts WHERE session=:session
           UNION ALL SELECT 1 FROM tracking JOIN runs USING(id) WHERE session=:session""",
        dict(session=task["session"], active=active_turn),
    ).fetchone():
        raise HistoryError("connect_busy")
    old = db.execute("SELECT * FROM bindings WHERE session=?", (task["session"],)).fetchone()
    if old and (old["scope"] != task["scope"] or old["thread"] != task["thread"]):
        raise HistoryError("connect_changed")
    guard = db.execute("SELECT * FROM resume_checks WHERE session=?", (task["session"],)).fetchone()
    if guard and (
        not old
        or guard["parent"] != old["mid"]
        or not resume_allowed(row)
        or guard["epoch"] != row["resume_epoch"]
    ):
        raise HistoryError("connect_resume")
    return row, old["mid"] if old else None


def confirm_connection(cfg, task, receipt=None):
    # The process may have stopped between cloud commit and local promotion.
    # A status probe can only confirm this reservation, never replay the request.
    if receipt is None:
        receipt = post(cfg, dict(action="history_connect_status", id=task["id"], source=cfg[2]))
    require(
        receipt.get("ok") is True and receipt.get("connected_id", "") in (None, task["id"]),
        "无法确认连接回执。",
    )
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("DELETE FROM connection_receipts WHERE id=?", (task["id"],)).rowcount:
            return
        if not receipt["connected_id"]:
            return
        try:
            _, prior = connection_slot(db, cfg, task)
        except HistoryError:
            return
        if prior != task["prior"]:
            return
        # Preserve a pending cold-resume cap. Reject a delayed Stop already
        # represented by this anchor, but never authorize its attachments.
        stamp = int(time.time())
        for mid in (prior, stop_id(cfg, task["thread"], task["turn"])):
            if mid:
                db.execute(
                    "INSERT OR IGNORE INTO delivered_turns VALUES(?,?,?,?)",
                    (task["scope"], task["session"], mid, stamp),
                )
        db.execute(
            "UPDATE resume_checks SET parent=? WHERE session=?",
            (task["id"], task["session"]),
        )
        db.execute(
            """INSERT OR REPLACE INTO bindings(session,scope,thread,turn,mid,updated)
               VALUES(:session,:scope,:thread,:turn,:id,:stamp)""",
            dict(task, stamp=stamp),
        )


class HistoryUpload:
    """One phone request. Recheck the original grants before every upload."""

    def __init__(self, cfg, row, job, generation):
        self.cfg, self.row, self.job = cfg, row, job
        self.generation = generation
        self.budget = 12
        self.tick = time.monotonic()
        self.check_at = 0

    def check(self):
        if time.monotonic() >= self.check_at:
            with history_step("policy"):
                policy = desktop_policy(self.cfg, self.row)
                self.progress_allowed = policy.get("progress_sync") is True
                self.hints_enabled = policy.get("supports_desktop_live") is True
            if not (
                policy.get("sync") is True
                and (self.job["kind"] not in ("recover", "connect") or allowed(self.row, policy)[1])
                and (
                    self.job.get("prompts") is not True
                    or (
                        self.row["epoch"]
                        and policy.get("supports_prompts") is True
                        and policy.get("prompt_sync") is True
                    )
                )
            ):
                raise HistoryError("connect_access" if self.job["kind"] == "connect" else "access")
            self.check_at = time.monotonic() + 12
        with history_step("access"):
            if configuration() != self.cfg or self.row != grant(self.cfg, self.row["cwd"]):
                raise HistoryError("access")

    def send(self, action, **data):
        # Bound bursts so a long transcript leaves quota for live hooks and the phone.
        elapsed = time.monotonic() - self.tick
        self.budget = min(12, self.budget + elapsed * 1.5)
        if self.budget < 1:
            time.sleep((1 - self.budget) / 1.5)
        self.budget = max(0, self.budget - 1)
        self.tick = time.monotonic()
        self.check()
        with history_step("upload"):
            result = post(self.cfg, dict(action=action, id=self.job["id"], **data))
            require(result.get("ok") is True, "历史同步未获确认。")
            return result

    def split(self, record):
        text = record.pop("full_text")
        for index, start in enumerate(range(0, len(text), 5000)):
            self.send(
                "history_part", mid=record["id"], index=index, text=text[start : start + 5000]
            )
        return dict(record, chunks=index + 1)

    def batches(self, key, records):
        # The existing reverse proxy allows 32 KiB per JSON request. The remaining
        # 168 bytes cover the action, job id and array key including whitespace.
        batch, used = [], 0
        for record in records:
            size = len(json.dumps(record, ensure_ascii=False).encode()) + 2
            if batch and (len(batch) == 200 or used + size > 32600):
                self.send("history_batch", **{key: batch})
                batch, used = [], 0
            if size > 32600:
                self.send("history_batch", turns=[self.split(record)])
            else:
                batch.append(record)
                used += size
        if batch:
            self.send("history_batch", **{key: batch})

    def watch(self, agent, task):
        # The most recent completed turn must still be the one visible on
        # the phone. Never treat an imported answer as a new model request.
        cfg, row = self.cfg, self.row
        page = agent.call(
            "thread/turns/list",
            threadId=agent.thread,
            itemsView="summary",
            limit=2,
            sortDirection="desc",
        )["data"]
        if (
            len(page) != 2
            or page[0].get("status") != "inProgress"
            or not canonical_id(page[0].get("id"))
        ):
            raise HistoryError("connect_latest")
        prior = page[1]
        if (
            not canonical_id(prior.get("id"))
            or prior.get("status") != "completed"
            or not final_answer(prior["items"])
        ):
            raise HistoryError("connect_latest")
        turn = page[0]["id"]
        mid = stop_id(cfg, agent.thread, turn)
        started = page[0].get("startedAt")
        if type(started) is not int or started <= 0:
            started = int(time.time())

        def check_slot(db):
            project, old = connection_slot(db, cfg, task, active_turn=turn)
            if (
                db.execute(
                    "SELECT 1 FROM runs WHERE session=? AND turn=?", (task["session"], turn)
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM delivered_turns WHERE session=? AND mid=?",
                    (task["session"], mid),
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM connection_receipts WHERE session=?", (task["session"],)
                ).fetchone()
            ):
                raise HistoryError("connect_busy")
            return project, old

        with mobile_db() as db:
            project, old = check_slot(db)
        self.check_at = 0
        self.check()
        latest, state = agent.snapshot(row)
        if latest["id"] != turn or not state:
            raise HistoryError("connect_changed")
        data = dict(
            source=cfg[2],
            latest_id=stop_id(cfg, agent.thread, prior["id"]),
            permission_mode=permission_mode(row),
            live_id=mid,
            started_at=started,
            state=state,
            steerable=bool(
                state == "running"
                and agent.direct_input
                and project["desktop_steer_epoch"]
                and project["steer"]
                and row["project_key"]
            ),
        )
        if row["project_key"]:
            data["key_id"] = digest(row["project_key"].encode())[:24]
        try:
            receipt = self.send("history_connect", **data)
        except HistoryError as exc:
            if exc.args[0] != "upload":
                raise
            receipt = post(cfg, dict(action="history_connect_status", id=task["id"], source=cfg[2]))
        if receipt.get("ok") is not True or receipt.get("live_id") != mid:
            return
        with mobile_db() as db:
            db.execute("BEGIN IMMEDIATE")
            if check_slot(db) != (project, old):
                return
            db.execute(
                "INSERT OR IGNORE INTO desktop_runs VALUES(?,?,?,?,?,?)",
                (task["session"], task["scope"], agent.thread, turn, mid, started),
            )
            db.execute(
                "INSERT OR REPLACE INTO live_watches VALUES(?,?,?,?)",
                (task["session"], task["scope"], turn, row["history_epoch"]),
            )
            if project["progress"] and self.progress_allowed:
                register_progress(db, task["scope"], task["session"], mid, "desktop")

    def connect(self, agent):
        """Prepare an independent composer. No thread/resume or model calls here."""
        cfg, row, job = self.cfg, self.row, self.job
        session = job.get("session")
        if (
            not isinstance(session, str)
            or not re.fullmatch("[0-9a-f]{64}", session)
            or not valid_job_id({"id": job.get("latest_id")})
            or job.get("prompts")
            or type(job.get("live", False)) is not bool
            or set(job)
            - {"id", "project", "kind", "session", "prompts", "latest_id", "limit", "live"}
        ):
            raise HistoryError("connect_changed")

        info = saved_thread(agent, row, session, connect=True)
        agent.thread = info["id"]
        task = dict(
            id=job["id"],
            cwd=row["cwd"],
            scope=row["scope"],
            session=session,
            thread=agent.thread,
            generation=self.generation,
            stamp=int(time.time()),
        )
        if job.get("live") and (info.get("status") or {}).get("type") == "active":
            return self.watch(agent, task)
        with mobile_db() as db:
            project, task["prior"] = connection_slot(db, cfg, task)

        def check_idle(info):
            state = info.get("status") or {}
            if state.get("activeFlags") or state.get("type") not in ("idle", "notLoaded"):
                raise HistoryError("connect_busy")
            if state["type"] == "notLoaded" and not resume_allowed(project):
                raise HistoryError("connect_resume")
            agent.check_thread(info, project, allow_saved=True)

        check_idle(info)
        turn = agent.latest_turn("summary")
        if turn.get("status") != "completed":
            raise HistoryError("connect_latest")
        if not history_text(turn["items"], False):
            raise HistoryError("no_answer")
        task["turn"] = turn["id"]
        data = dict(
            source=cfg[2],
            latest_id=stop_id(cfg, agent.thread, task["turn"]),
            permission_mode=permission_mode(row),
        )
        if row["project_key"]:
            data["key_id"] = digest(row["project_key"].encode())[:24]

        self.check_at = 0
        self.check()
        check_idle(saved_thread(agent, row, session, connect=True))
        with history_step("connect_latest"):
            agent.check_latest(task)
        with mobile_db() as db:
            db.execute("BEGIN IMMEDIATE")
            _, prior = connection_slot(db, cfg, task)
            if (
                prior != task["prior"]
                or not db.execute(
                    """INSERT OR IGNORE INTO connection_receipts
                   VALUES(:id,:scope,:session,:thread,:turn,:prior,:generation,:stamp)""",
                    task,
                ).rowcount
            ):
                raise HistoryError("connect_changed")
        try:
            receipt = self.send("history_connect", **data)
        except HistoryError as exc:
            if exc.args[0] == "upload":
                # Unknown outcome. Keep the reservation until the next status probe.
                return
            with mobile_db() as db:
                db.execute("DELETE FROM connection_receipts WHERE id=?", (task["id"],))
            raise
        confirm_connection(cfg, task, receipt)

    def recover(self, agent):
        cfg, row, job = self.cfg, self.row, self.job
        old, run = recovery_run(cfg, row, job)
        rid = job["recover_id"]
        info = saved_thread(agent, row, old["session"])
        if info["id"] != old["thread"]:
            raise HistoryError("mismatch")
        agent.thread = old["thread"]
        # A summary of just one turn avoids earlier images, logs and file contents.
        turn = recovery_turn(
            agent, run["turn"], "summary", verify_terminal=job.get("verify_terminal") is True
        )
        if (info.get("status") or {}).get("type") == "active":
            raise HistoryError("not_ready")
        if not first_input_matches(turn["items"], rid):
            raise HistoryError("mismatch")
        if turn["status"] != "completed":
            if not terminal_thread_matches(info, turn):
                raise HistoryError("not_ready")
            if not confirmed_end(turn, run["turn"], rid):
                raise HistoryError("mismatch")
            self.check_at = 0
            self.check()
            current, record = recovery_run(cfg, row, job)
            if old != current or record["turn"] != run["turn"]:
                raise HistoryError("changed")
            latest = recovery_turn(agent, run["turn"], "notLoaded", verify_terminal=True)
            if latest["status"] != turn["status"]:
                raise HistoryError("changed")
            self.send("history_finish", status="failed", error="not_completed", terminal=True)
            return
        answer = history_text(turn["items"], False)
        if not answer:
            raise HistoryError("no_answer")
        mid = stop_id(cfg, agent.thread, run["turn"])
        record = dict(
            id=mid, recover_id=rid, created_at=turn.get("startedAt") or run["started"], **answer
        )
        if len(json.dumps(record, ensure_ascii=False).encode()) + 2 > 32600:
            record = self.split(record)
        # Recheck the live header and original grants after a slow chunk upload.
        self.check_at = 0
        self.check()
        recovery_turn(agent, run["turn"], "notLoaded")
        task = dict(
            id=rid,
            scope=old["scope"],
            session=old["session"],
            thread=old["thread"],
            prior_turn=old["turn"],
            parent=old["mid"],
            turn=run["turn"],
            project=old["project"],
        )
        with mobile_db() as db:
            db.execute("BEGIN IMMEDIATE")
            if configuration() != cfg or project_row(db, profile_id(cfg), row["cwd"]) != row:
                raise HistoryError("access")
            stored = db.execute(
                """INSERT INTO recovery_receipts
                   SELECT r.id,b.scope,r.session,b.mid,b.turn,r.turn
                   FROM runs r JOIN bindings b USING(session)
                   WHERE r.id=:id AND r.turn=:turn AND r.session=:session AND b.scope=:scope
                   AND b.thread=:thread AND b.turn=:prior_turn AND b.mid=:parent
                   AND NOT EXISTS (SELECT 1 FROM tracking WHERE id=r.id)""",
                task,
            )
            if not stored.rowcount:
                raise HistoryError("no_binding")
        try:
            confirmed = self.send("history_batch", turns=[record]).get("recovered_id")
        except HistoryError as exc:
            if exc.args[0] != "upload":
                raise
            confirmed = None
        with history_step("upload"):
            if not resolve_receipt(cfg, task, confirmed):
                raise HistoryError("upload")

    def run(self):
        self.check()
        with history_step("daemon"), task_daemon(history=True) as conn:
            agent = LocalCodex(conn, None)
            agent.initialize()
            self.check_at = 0
            if self.job["kind"] == "recover":
                with history_step("turns"):
                    return self.recover(agent)
            if self.job["kind"] == "connect":
                with history_step("connect_changed"):
                    return self.connect(agent)
            hint = {}
            if self.job["kind"] == "discover":
                with history_step("list"):
                    entries = discover_history(
                        agent,
                        self.row,
                        titles=self.job.get("titles") is True,
                        previews=self.job.get("prompts") is True,
                    )
                    self.batches("entries", entries)
            else:
                with history_step("turns"):
                    self.batches(
                        "turns", saved_turns(agent, self.cfg, self.row, self.job, hint=hint)
                    )
        self.send("history_finish", status="completed", **(hint if self.hints_enabled else {}))


def history_once(cfg):
    profile = profile_id(cfg)
    with mobile_db() as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM history_advertised WHERE profile=?", (profile,)
            ).fetchone()
        ):
            return
        db.execute("BEGIN")
        rows = {row["project"]: row for row in project_rows(db, profile, history=True)}
        resumes = dict(
            db.execute(
                """SELECT scope,resume_epoch FROM resume_grants JOIN projects USING(scope)
               WHERE profile=?""",
                (profile,),
            )
        )
        connections = db.execute(
            """SELECT a.*,p.cwd FROM connection_receipts a JOIN projects p USING(scope)
               WHERE p.profile=? AND p.reply=1 LIMIT 8""",
            (profile,),
        ).fetchall()
        receipts = db.execute(
            """SELECT a.*,p.project,b.thread FROM recovery_receipts a
               JOIN projects p USING(scope) JOIN bindings b USING(scope,session)
               WHERE p.profile=? AND p.reply=1 LIMIT 8""",
            (profile,),
        ).fetchall()
    require(configuration() == cfg, "配置已变化，请核对后重启桥接。")
    for task in connections:
        # Jobs expire after an hour. A downgraded server may not understand
        # the receipt probe. It must not prevent unrelated history requests.
        if task["stamp"] <= int(time.time()) - 3600:
            confirm_connection(cfg, task, {"ok": True, "connected_id": None})
            continue
        try:
            confirm_connection(cfg, task)
        except BRIDGE_ERRORS:
            continue
    for task in receipts:
        resolve_receipt(cfg, task)
    # An off-on cycle, even entirely between polls, invalidates requests from
    # the previous grant. Never advertise the local grant or key itself.
    projects = [
        dict(
            project=label,
            prompts=bool(row["epoch"]),
            generation=history_generation(row, resumes.get(row["scope"])),
        )
        for label, row in rows.items()
    ]
    claim = dict(action="history_claim", source=cfg[2], projects=projects)
    try:
        job = post(cfg, dict(claim, live=True))["job"]
    except AgentNoteError as exc:
        # Older services reject the optional capability before claiming a job.
        if "HTTP 422" not in str(exc):
            raise
        job = post(cfg, claim)["job"]
    if not rows:
        with mobile_db() as db:
            db.execute(
                """DELETE FROM history_advertised WHERE profile=? AND NOT EXISTS (
                SELECT 1 FROM projects JOIN history_grants USING(scope) WHERE profile=?)""",
                (profile, profile),
            )
        return
    if job is None:
        return
    require(isinstance(job, dict) and valid_job_id(job), "历史识别码无效。")
    try:
        row = rows.get(job.get("project"))
        require(
            row is not None
            and job.get("kind") in ("discover", "sync", "recover", "connect")
            and type(job.get("prompts", False)) is bool,
            "未授权该历史请求。",
        )
        with keep_alive(cfg[0]):
            HistoryUpload(cfg, row, job, history_generation(row, resumes.get(row["scope"]))).run()
    except Exception as exc:
        # Report only our own fixed codes, never free-form exception text.
        code = exc.args[0] if isinstance(exc, HistoryError) else "unknown"
        print(f"历史请求未完成（{code}）。", file=sys.stderr)
        post(
            cfg,
            dict(
                action="history_finish",
                id=job["id"],
                status="failed",
                error=code,
            ),
        )


MEDIA_CHUNK = 23 * 1024
MEDIA_BYTES = 8 * 1024 * 1024


class MediaFailure(AgentNoteError):
    """Only fixed codes may cross the relay boundary."""


class MediaRelay:
    """Choose one authenticated route before claiming a ticket, never replay a POST."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.actions = False
        self.probe_at = 0

    def post(self, operation, payload):
        url, token, _ = self.cfg
        # Old IP gateways only forward the original sender endpoint. A newer
        # server explicitly advertises the corresponding actions. Keep the
        # selected route fixed throughout all lanes of one file transfer.
        if operation != "upload" and time.monotonic() >= self.probe_at:
            code, info = api(url, "/api/version?media=1")
            self.actions = code == 200 and info.get("media_actions") is True
            self.probe_at = time.monotonic() + 300
        if self.actions:
            path = "/api/messages"
            payload = dict(payload, action="media_" + operation)
        else:
            path = "/api/media/" + operation
        code, result = api(url, path, token, payload)
        if operation == "claim" and code in (403, 404, 405, 422):
            # Upgrade or rollback while Bridge is running. A denial still
            # ends this poll and follows the regular error backoff.
            self.probe_at = 0
        return code, result


def media_dimensions(data, extension):
    """Inspect raster dimensions without decoding pixels on the research server."""
    if extension == ".png":
        if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) >= 33:
            return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
    if extension == ".webp" and len(data) >= 30:
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            kind = data[12:16]
            if kind == b"VP8X" and not data[20] & 2:
                return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(
                    data[27:30], "little"
                ) + 1
            if kind == b"VP8L" and data[20] == 47:
                dims = int.from_bytes(data[21:25], "little")
                return (dims & 0x3FFF) + 1, ((dims >> 14) & 0x3FFF) + 1
            if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
                return tuple(int.from_bytes(data[i : i + 2], "little") & 0x3FFF for i in (26, 28))
    if extension in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8"):
        pos = 2
        while pos + 9 <= len(data) and data[pos] == 255:
            marker = data[pos + 1]
            if marker == 255:
                pos += 1
                continue
            segment = int.from_bytes(data[pos + 2 : pos + 4])
            if marker == 0xDA or segment < 2 or pos + 2 + segment > len(data):
                break
            if marker in (0xC0, 0xC1, 0xC2) and segment >= 8:
                return int.from_bytes(data[pos + 7 : pos + 9]), int.from_bytes(
                    data[pos + 5 : pos + 7]
                )
            pos += 2 + segment
    raise MediaFailure("format")


def media_file(cwd, ref):
    """Descend by directory descriptor, including *all* ancestors of the grant.

    No canonicalize-then-open race, intermediate symlinks, magic files, hidden
    credentials or additional hard links. Resolve encoded characters only once.
    """
    decoded = unquote(ref, errors="strict")
    if (
        not decoded.isprintable()
        or decoded.startswith("//")
        or PRIVATE_VALUE.search(decoded)
        or any(c in decoded for c in ("\\", ":", "#", "?"))
    ):
        raise MediaFailure("unavailable")
    root = Path(cwd)
    name = Path(decoded)
    relative = name.relative_to(root) if name.is_absolute() else name
    if (
        not root.is_absolute()
        or not relative.parts
        or any(part.startswith(".") for part in relative.parts)
        or any(part in (".ssh", ".config", ".codex", ".gnupg", ".git") for part in root.parts)
    ):
        raise MediaFailure("unavailable")
    extension = relative.suffix.lower()
    if extension not in (".png", ".jpg", ".jpeg", ".webp", ".pdf"):
        raise MediaFailure("format")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open("/", flags | os.O_DIRECTORY)
    try:
        for component in (root / relative).parent.parts[1:]:
            child = os.open(component, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        before = os.stat(relative.name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_uid != os.getuid():
            raise MediaFailure("unavailable")
        if not 0 < before.st_size <= MEDIA_BYTES:
            raise MediaFailure("size")
        with os.fdopen(os.open(relative.name, flags, dir_fd=fd), "rb") as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise MediaFailure("unavailable")
            data = stream.read(before.st_size + 1)
            if (
                len(data) != before.st_size
                or os.fstat(stream.fileno()).st_ctime_ns != before.st_ctime_ns
            ):
                raise MediaFailure("unavailable")
    finally:
        os.close(fd)
    if extension == ".pdf":
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise MediaFailure("format")
    else:
        width, height = media_dimensions(data, extension)
        if not (0 < width <= 8192 and 0 < height <= 8192 and width * height <= 16_000_000):
            raise MediaFailure("format")
    return data


def media_grant(cfg, job):
    ref = job.get("ref")
    if not (
        canonical_id(job.get("mid"))
        and isinstance(job.get("session"), str)
        and isinstance(job.get("project"), str)
        and isinstance(ref, str)
        and 0 < len(ref) <= 1024
        and ref.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".pdf"))
        and configuration() == cfg
    ):
        raise MediaFailure("denied")
    with mobile_db() as db:
        row = db.execute(
            """SELECT p.cwd,p.scope,g.media_epoch FROM projects p
            JOIN media_grants g USING(scope) JOIN media_refs r USING(media_epoch)
            WHERE p.profile=? AND p.project=? AND r.session=? AND r.mid=?
            AND NOT EXISTS (SELECT 1 FROM file_grants f WHERE f.scope=p.scope)
            AND r.fingerprint=? AND r.stamp>?""",
            (
                profile_id(cfg),
                job["project"],
                job["session"],
                job["mid"],
                hashlib.sha256(ref.encode()).hexdigest(),
                int(time.time()) - 30 * 86400,
            ),
        ).fetchone()
        if not row:
            raise MediaFailure("denied")
        # An older attachment link from an ancestor cannot expose a nested
        # project that has since enabled the encrypted channel.
        candidate = Path(row["cwd"]) / unquote(ref)
        if any(
            candidate.is_relative_to(item[0])
            for item in db.execute("SELECT cwd FROM projects JOIN file_grants USING(scope)")
        ):
            raise MediaFailure("denied")
    return row


def upload_media(relay, job, grant_row, data):
    # Three bounded keep-alive lanes cover higher-latency links without blocking
    # receipt, history or approval traffic. Validate the epoch before every part.
    cfg = relay.cfg
    lanes = min(3, (len(data) + MEDIA_CHUNK - 1) // MEDIA_CHUNK)
    stopped = threading.Event()

    def upload(lane):
        with keep_alive(cfg[0]):
            try:
                for offset in range(lane * MEDIA_CHUNK, len(data), lanes * MEDIA_CHUNK):
                    if stopped.is_set():
                        return
                    if (
                        configuration() != cfg
                        or media_epoch(grant_row["scope"]) != grant_row["media_epoch"]
                    ):
                        raise MediaFailure("denied")
                    part = dict(
                        id=job["id"],
                        size=len(data),
                        index=offset // MEDIA_CHUNK,
                        data=base64.b64encode(data[offset : offset + MEDIA_CHUNK]).decode("ascii"),
                    )
                    code, result = relay.post("upload", part)
                    if code != 200 or result.get("ok") is not True:
                        raise MediaFailure("transfer")
            except BRIDGE_ERRORS:
                stopped.set()
                raise

    with ThreadPoolExecutor(max_workers=lanes) as pool:
        list(pool.map(upload, range(lanes)))


def media_once(cfg, relay=None):
    with mobile_db() as db:
        if (
            db is None
            or not db.execute(
                "SELECT 1 FROM projects JOIN media_grants USING(scope) WHERE profile=? LIMIT 1",
                (profile_id(cfg),),
            ).fetchone()
        ):
            return
    relay = relay or MediaRelay(cfg)
    require(configuration() == cfg == relay.cfg, "账户已变化。")
    code, result = relay.post("claim", {"source": cfg[2]})
    if code != 200:
        # A temporary rollback or an older server must not trigger rapid retry.
        return 120 if code in (404, 405) else 30
    job = result.get("job")
    if not isinstance(job, dict) or not valid_job_id(job):
        return
    try:
        row = media_grant(cfg, job)
        try:
            data = media_file(row["cwd"], job["ref"])
        except (ValueError, OSError):
            raise MediaFailure("unavailable") from None
        upload_media(relay, job, row, data)
    except BRIDGE_ERRORS as exc:
        error = exc.args[0] if isinstance(exc, MediaFailure) else "transfer"
        relay.post("upload", dict(id=job["id"], error=error))


# Encrypted project files use a separate key per browser and per grant. This
# is a symmetric channel between trusted endpoints; the web origin must be
# trusted to serve the reviewed JavaScript. No key is published by the relay.
FILE_CHUNK = 22 * 1024
FILE_LIMIT = 12 * 1024 * 1024 + 28


def file_crypto():
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    except ImportError:
        raise AgentNoteError("文件加密组件不可用。请更新电脑端依赖后再授权。") from None
    return AESGCM, HKDF, hashes.SHA256


def file_pair_code(db, row):
    file_crypto()
    stamp = int(time.time())
    epoch = row["epoch"]
    db.execute("DELETE FROM file_peers WHERE phone='' AND stamp<=?", (stamp - 600,))
    count = db.execute("SELECT count(*) FROM file_peers WHERE epoch=?", (epoch,)).fetchone()[0]
    require(count < 12, "每个项目最多配对 12 台终端，请先撤销旧终端。")
    peer, secret = secrets.token_hex(16), secrets.token_hex(32)
    db.execute(
        "INSERT INTO file_peers(peer,epoch,secret,stamp) VALUES(?,?,?,?)",
        (peer, epoch, secret, stamp),
    )
    return "anf_" + peer + secret


def file_grant(scope, peer=None):
    """Snapshot for file ops. Never hand a raw key to the dispatcher."""
    with mobile_db() as db:
        if db is None:
            return
        row = db.execute(
            """SELECT f.*,p.project,p.cwd,p.profile
            FROM file_grants f JOIN projects p USING(scope)
            WHERE f.scope=? AND p.profile=? AND f.node=?
            AND (? IS NULL OR EXISTS (SELECT 1 FROM file_peers
               WHERE peer=? AND epoch=f.epoch AND phone<>''))""",
            (scope, profile_id(configuration()), listener_node(), peer, peer),
        ).fetchone()
    if row:
        return dict(dict(row), roots=json.loads(row["roots"]), peer=peer)


def file_revoke(cfg, peers):
    """Local revocation is authoritative even if the relay is offline."""
    if peers and configuration() == cfg:
        try:
            api(
                cfg[0],
                "/api/messages",
                cfg[1],
                dict(action="file_revoke", source=cfg[2], peers=list(peers)),
            )
        except BRIDGE_ERRORS:
            pass


def file_context(job, secret, direction):
    # HKDF separates directions and tickets. The browser contributes a
    # fresh request id and binds its actual local login, not a server hint.
    AESGCM, HKDF, SHA256 = file_crypto()
    aad = json.dumps(
        [
            "agentnote.files.v1",
            direction,
            job["id"],
            job["credential"],
            job["device"],
            job["project"],
        ],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    hkdf = HKDF(algorithm=SHA256(), length=32, salt=bytes.fromhex(job["peer"]), info=aad)
    return AESGCM(hkdf.derive(bytes.fromhex(secret))), aad


def file_peer(cfg, job):
    require(configuration() == cfg, "账号已变化。")
    with mobile_db() as db:
        row = (
            db
            and db.execute(
                """SELECT k.*,g.scope,p.project FROM file_peers k JOIN file_grants g USING(epoch)
            JOIN projects p USING(scope) WHERE k.peer=? AND g.node=? AND p.profile=?
            AND p.project=? AND ((k.phone='' AND k.stamp>?) OR k.phone=?)""",
                (
                    job["peer"],
                    listener_node(),
                    profile_id(cfg),
                    job["project"],
                    int(time.time()) - 600,
                    job["credential"],
                ),
            ).fetchone()
        )
    require(row, "此文件授权已失效。")
    return row


def file_accept(cfg, job, row, wire):
    # Never parse or dispatch any part of a message before verifying the tag.
    from cryptography.exceptions import InvalidTag

    cipher, aad = file_context(job, row["secret"], "request")
    try:
        clear = cipher.decrypt(wire[:12], wire[12:], aad)
    except InvalidTag:
        raise AgentNoteError("文件请求验证失败。") from None
    request = json.loads(clear)
    require(
        isinstance(request, dict)
        and isinstance(request.get("payload"), dict)
        and type(request.get("time")) is int,
        "无效文件请求。",
    )
    payload = request["payload"]
    replacement = request.get("enroll")
    if row["phone"]:
        require(not replacement, "请使用新的配对码。")
    else:
        require(
            payload == {"op": "status"}
            and isinstance(replacement, str)
            and re.fullmatch("[0-9a-f]{64}", replacement)
            and replacement != row["secret"],
            "文件配对失败。",
        )
    require(configuration() == cfg, "账号已变化。")
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        stamp = int(time.time())
        require(stamp - 600 < request["time"] <= stamp + 90, "文件请求超时，请检查设备时间。")
        valid = db.execute(
            """SELECT 1 FROM file_peers k JOIN file_grants g USING(epoch)
             JOIN projects p USING(scope)
             WHERE k.peer=? AND k.secret=? AND k.epoch=? AND k.phone=? AND p.profile=?
             AND g.node=? AND g.scope=? AND (k.phone<>'' OR k.stamp>?)""",
            (
                job["peer"],
                row["secret"],
                row["epoch"],
                row["phone"],
                profile_id(cfg),
                listener_node(),
                row["scope"],
                stamp - 600,
            ),
        ).fetchone()
        require(valid, "授权已变化。")
        if replacement:
            # Burn the enrollment secret and bind the new, browser-generated
            # key to this phone credential in the same transaction.
            db.execute(
                "UPDATE file_peers SET phone=?,secret=? WHERE peer=?",
                (job["credential"], replacement, job["peer"]),
            )
        # A consumed id cannot run twice even across service/bridge restarts.
        # Retain it beyond the complete window including positive clock skew.
        db.execute("DELETE FROM file_receipts WHERE stamp<?", (stamp - 720,))
        saved = db.execute(
            "INSERT OR IGNORE INTO file_receipts VALUES(?,?,?)", (job["peer"], job["id"], stamp)
        )
        require(saved.rowcount == 1, "请求已被使用。")
    grant = file_grant(row["scope"], job["peer"])
    require(grant and grant["epoch"] == row["epoch"], "授权已变化。")
    return grant, payload, replacement or row["secret"]


def file_post(cfg, action, **fields):
    status, result = api(cfg[0], "/api/messages", cfg[1], dict(action=action, **fields))
    require(status == 200, "文件通道暂不可用。")
    return result


def file_transfer(cfg, job, row, output=None):
    size = len(output) if output is not None else job["size"]
    require(type(size) is int and 29 <= size <= FILE_LIMIT, "无效文件长度。")
    count = (size + FILE_CHUNK - 1) // FILE_CHUNK
    lanes = min(count, 3)
    data = bytearray(size) if output is None else None
    stop = threading.Event()

    def transfer(lane):
        try:
            with keep_alive(cfg[0]):
                for index in range(lane, count, lanes):
                    if stop.is_set():
                        return
                    current = file_peer(cfg, job)
                    require(current["epoch"] == row["epoch"], "文件授权已变化。")
                    start = index * FILE_CHUNK
                    end = min(start + FILE_CHUNK, size)
                    if output is None:
                        part = file_post(cfg, "file_read", id=job["id"], index=index)
                        block = base64.b64decode(part["data"], validate=True)
                        require(len(block) == end - start, "文件传输不完整。")
                        data[start:end] = block
                    else:
                        part = base64.b64encode(output[start:end]).decode("ascii")
                        reply = file_post(
                            cfg, "file_result", id=job["id"], index=index, size=size, data=part
                        )
                        require(reply.get("ok") is True, "文件传输中断。")
        except Exception:
            stop.set()
            raise

    if lanes == 1:
        transfer(0)
    else:
        with ThreadPoolExecutor(max_workers=lanes) as pool:
            list(pool.map(transfer, range(lanes)))
    if data is not None:
        return bytes(data)


def file_handle(cfg, job):
    row = file_peer(cfg, job)
    wire = file_transfer(cfg, job, row)
    grant, payload, secret = file_accept(cfg, job, row, wire)
    del wire
    # Check cancellation, token and server-side device state before dispatch.
    status = file_post(cfg, "file_commit", id=job["id"])
    require(status.get("ok") is True, "文件请求已取消。")
    file_peer(cfg, job)
    try:
        result = {"value": file_dispatch(cfg, grant, payload)}
    except AgentNoteError as exc:
        result = {"error": str(exc)[:200]}
    except Exception:
        # Never forward absolute paths, OS errors or file contents.
        result = {"error": "文件操作未完成，请检查文件、版本及权限。"}
    clear = json.dumps(result, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(clear) > FILE_LIMIT - 28:
        clear = b'{"error":"Result too large"}'
    cipher, aad = file_context(job, secret, "response")
    iv = secrets.token_bytes(12)
    encrypted = iv + cipher.encrypt(iv, clear, aad)
    file_transfer(cfg, job, row, encrypted)


def file_once(cfg):
    if configuration() != cfg:
        return
    with mobile_db() as db:
        peers = (
            [
                r[0]
                for r in db.execute(
                    """SELECT peer FROM file_peers k JOIN file_grants g USING(epoch)
            JOIN projects p USING(scope) WHERE p.profile=? AND g.node=?
            AND (k.phone<>'' OR k.stamp>?)""",
                    (profile_id(cfg), listener_node(), int(time.time()) - 600),
                )
            ]
            if db
            else []
        )
    for pos in range(0, len(peers), 512):
        batch = peers[pos : pos + 512]
        result = file_post(cfg, "file_claim", source=cfg[2], peers=batch)
        job = result.get("job")
        if not job:
            continue
        if not (
            isinstance(job, dict)
            and valid_job_id(job)
            and job.get("peer") in batch
            and isinstance(job.get("credential"), str)
            and re.fullmatch("[0-9a-f]{64}", job["credential"])
            and isinstance(job.get("device"), str)
            and isinstance(job.get("project"), str)
        ):
            continue
        try:
            file_handle(cfg, job)
        except Exception:
            # All validation and stale-key failures look the same on the wire.
            try:
                file_post(cfg, "file_reject", id=job["id"])
            except AgentNoteError:
                pass  # A cancelled request no longer has a mailbox to reject.
        return True
    return False


def file_worker(cfg, watch):
    while bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            if not file_once(cfg):
                time.sleep(2)
        except (TypeError, *BRIDGE_ERRORS):
            time.sleep(10)


def media_worker(cfg, watch):
    relay = MediaRelay(cfg)
    while bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            delay = media_once(cfg, relay)
        except BRIDGE_ERRORS:
            delay = 30
        time.sleep(delay or 6)


def history_worker(cfg, watch=None):
    while watch is None or bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            history_once(cfg)
        except (
            AgentNoteError,
            OSError,
            http.client.HTTPException,
            ValueError,
            KeyError,
            sqlite3.Error,
        ):
            print("未能确认历史同步，请核对云端版本、连接和项目授权。", file=sys.stderr)
        time.sleep(4)


def notice_worker(cfg, watch):
    while bridge_continue(watch):
        try:
            if configuration() != cfg:
                return
            retry_notice(cfg)
        except BRIDGE_ERRORS:
            pass
        time.sleep(6)


def observe_worker(cfg, watch):
    sent = {}
    next_beat = 0
    while bridge_continue(watch):
        try:
            if cfg != configuration():
                return
            refresh = time.monotonic() >= next_beat
            if refresh:
                next_beat = time.monotonic() + HEARTBEAT
            observe_desktop(cfg, refresh=refresh, sent=sent)
        except BRIDGE_ERRORS:
            print("暂时无法确认电脑任务状态，将稍后重试。", file=sys.stderr)
        time.sleep(4)


def handle_task(cfg, job, row, recovery):
    try:
        if recovery:
            recover_job(cfg, job, row)
        elif job.get("mode") == "create":
            run_create(cfg, job, row)
        else:
            run_job(cfg, job, row)
    except Exception as exc:
        # Once a request may have reached Codex, transport failure is not
        # evidence of a failed task. Leave its marker for a read-only probe.
        if not isinstance(exc, TurnEnded) and (
            recovery or any(p["id"] == job.get("id") for p in pending_tasks(cfg))
        ):
            print("等待重新连接并核对原回合，未重复提交。", file=sys.stderr)
            return
        report_failure(cfg, dict(job), exc)
        if isinstance(exc, TurnEnded):
            release_tracking(job["id"])


def bridge_presence(cfg, current):
    """One bounded metadata call, no thread/read, no waking or resuming sessions."""
    online = False
    loaded = set()
    complete = False
    try:
        with daemon() as conn:
            agent = LocalCodex(conn, None)
            agent.initialize()
            online = True
            if current:
                page = agent.call("thread/loaded/list", limit=100, _timeout=3)
                loaded = set(page["data"])
                complete = not page.get("nextCursor")
    except DaemonOffline:
        complete = True
    except (TypeError, AttributeError, *BRIDGE_ERRORS):
        pass
    states = {}
    for key, row in current.items():
        if row["thread"] in loaded:
            states[key] = "loaded"
        elif not complete:
            states[key] = "unknown"
        else:
            states[key] = "saved" if resume_allowed(row) else "manual"
    return dict(source=cfg[2], node=node_label(), daemon=online, sessions=states)


def codex_quota(agent):
    account = agent.call("account/read", refreshToken=False, _timeout=4)["account"]
    if account is None:
        return {"kind": "signedOut"}
    if account["type"] == "apiKey":
        return {"kind": "apiKey"}
    if account["type"] != "chatgpt":
        return {"kind": "unknown"}
    result = dict(kind="chatgpt")
    email = account.get("email")
    if isinstance(email, str) and re.fullmatch(r"[a-zA-Z0-9][^@]+@[^@]+", email):
        result["initial"] = email[0]
    plan = account.get("planType")
    if plan in ("free", "go", "plus", "pro", "prolite", "team", "business", "enterprise", "edu"):
        result["plan"] = plan
    try:
        data = agent.call("account/rateLimits/read", _timeout=5)
        limits = (data.get("rateLimitsByLimitId") or {}).get("codex") or data["rateLimits"]
        if limits.get("limitId") not in (None, "codex"):
            return result
        for key in ("primary", "secondary"):
            window = limits.get(key)
            if not isinstance(window, dict):
                continue
            used = window.get("usedPercent")
            if type(used) is not int or not 0 <= used <= 100:
                continue
            item = dict(remaining=100 - used)
            for field, source, maximum in (
                ("minutes", "windowDurationMins", 525600),
                ("reset", "resetsAt", 9999999999),
            ):
                value = window.get(source)
                if type(value) is int and 0 < value <= maximum:
                    item[field] = value
            result[key] = item
    except (TypeError, AttributeError, *BRIDGE_ERRORS):
        pass
    return result


class QuotaReader:
    """A separate connection keeps slow account requests out of the claim loop."""

    def __init__(self):
        self.worker = None
        self.snapshot = None
        self.retry = 0

    def read(self):
        try:
            with daemon() as conn:
                agent = LocalCodex(conn, None)
                agent.initialize()
                result = codex_quota(agent)
        except (TypeError, AttributeError, *BRIDGE_ERRORS):
            result = {"kind": "unknown"}
        self.snapshot = dict(result, sampled=int(time.time()))

    def poll(self, now):
        if now >= self.retry and not (self.worker and self.worker.is_alive()):
            self.retry = now + 60
            self.worker = threading.Thread(target=self.read, daemon=True)
            self.worker.start()
        return self.snapshot


class BridgeWorkers:
    """A single claim loop owns all slots. Sessions never share a Codex socket."""

    def __init__(self, cfg, *, advertise=False):
        self.cfg = cfg
        self.advertise = advertise
        self.presence_at = self.probe_at = 0
        self.presence_supported = False
        self.version_supported = False
        self.quota_supported = False
        self.quota_reader = None
        self.followup_models = False
        self.workers = {}
        self.retry_at = {}
        self.create_at = self.models_at = 0
        self.models = []

    def presence(self, now, current):
        if not self.advertise or now < self.presence_at:
            return None
        self.presence_at = now + 16
        consent = quota_file(self.cfg).is_file()
        if not current and not consent and not config_file().with_name("mobile.sqlite3").exists():
            return None
        if now >= self.probe_at:
            self.probe_at = now + 300
            try:
                code, info = api(self.cfg[0], "/api/version?bridge=1")
                self.presence_supported = code == 200 and info.get("bridge_presence") is True
                self.quota_supported = info.get("supports_quota") is True
                self.version_supported = info.get("supports_bridge_version") is True
                self.followup_models = (
                    self.presence_supported and info.get("supports_followup_models") is True
                )
            except BRIDGE_ERRORS:
                self.probe_at = now + 30
                return None
        if self.presence_supported:
            report = bridge_presence(self.cfg, current)
            if self.quota_supported and report["daemon"] and consent:
                if self.quota_reader is None:
                    self.quota_reader = QuotaReader()
                snapshot = self.quota_reader.poll(now)
                if snapshot:
                    report["quota"] = snapshot
            else:
                self.quota_reader = None
            if self.version_supported:
                report["version"] = CLIENT_VERSION
            if current and report["daemon"] and self.followup_models:
                report["models"] = self.catalog(now)
            return report
        return None

    def catalog(self, now):
        if now >= self.models_at:
            self.models_at = now + 300
            try:
                with daemon() as conn:
                    agent = LocalCodex(conn, None)
                    agent.initialize()
                    self.models = agent.models()
            except (TypeError, AttributeError, *BRIDGE_ERRORS):
                # An old daemon may still support starting with desktop defaults.
                self.models = []
                self.models_at = now + 30
        return self.models

    def claim_create(self, now):
        if now < self.create_at:
            return None
        self.create_at = now + 6
        profile = profile_id(self.cfg)
        with mobile_db() as db:
            if db is None:
                return None
            projects = create_projects(db, profile)
            sent = db.execute(
                "SELECT 1 FROM create_advertised WHERE profile=?", (profile,)
            ).fetchone()
            if not sent:
                if not projects:
                    return None
                db.execute("INSERT OR IGNORE INTO create_advertised VALUES(?)", (profile,))
        models = self.catalog(now) if projects else []
        if not self.followup_models:
            # A pre-v0.9.9 create_claim schema accepts only the original levels.
            models = [
                dict(m, efforts=[e for e in m["efforts"] if e not in ("max", "ultra")])
                for m in models
            ]
        payload = dict(
            action="create_claim",
            source=self.cfg[2],
            projects=[create_offer(row) for row in projects.values()],
            models=models,
        )
        require(configuration() == self.cfg, "配置已变化，请核对后重启桥接。")
        code, result = api(self.cfg[0], "/api/messages", self.cfg[1], payload)
        if code == 422:
            # A pre-0.9 server can still handle replies and other work.
            self.create_at = now + 300
            return None
        require(code == 200 and "job" in result, "未确认新建对话状态。")
        if not projects:
            with mobile_db() as db:
                db.execute(
                    """DELETE FROM create_advertised WHERE profile=? AND NOT EXISTS (
                       SELECT 1 FROM projects JOIN create_grants USING(scope) WHERE profile=?)""",
                    (profile, profile),
                )
            return None
        job = result["job"]
        if job is None:
            return None
        require(
            isinstance(job, dict)
            and valid_job_id(job)
            and job["id"] not in self.workers
            and job.get("mode") == "create"
            and isinstance(job.get("project"), str),
            "无效的新建对话回执。",
        )
        return job, projects.get(job["project"])

    def _work(self, job, row, recovery):
        try:
            handle_task(self.cfg, job, row, recovery)
        except Exception:
            # Never log untrusted response bodies or remote error details.
            print("任务回执暂不可用，请核对电脑端和云端连接。", file=sys.stderr)

    def poll(self, once=False):
        self.workers = {key: t for key, t in self.workers.items() if t.is_alive()}
        if len(self.workers) >= MAX_PARALLEL:
            if self.advertise and time.monotonic() >= self.presence_at:
                presence = self.presence(time.monotonic(), bindings(self.cfg))
                if presence:
                    post(self.cfg, dict(action="claim", sessions=[], presence=presence))
            return False
        # A final answer may already be visible on the phone while the local
        # receipt is being reconciled. Leave its next question queued.
        with mobile_db() as db:
            blocked = (
                {
                    r[0]
                    for r in db.execute(
                        "SELECT session FROM recovery_receipts UNION ALL SELECT session FROM connection_receipts"
                    )
                }
                if db
                else set()
            )
        current = bindings(self.cfg)
        pending = pending_tasks(self.cfg)
        blocked.update(r["session"] for r in pending)
        self.retry_at = {k: v for k, v in self.retry_at.items() if k in blocked}
        now = time.monotonic()
        job = next(
            (
                dict(r)
                for r in pending
                if r["session"] not in self.workers
                and r["id"] not in self.workers
                and self.retry_at.get(r["session"], 0) <= now
            ),
            None,
        )
        recovery = job is not None
        try:
            created = None if recovery else self.claim_create(now)
        except BRIDGE_ERRORS:
            # An unavailable creation endpoint must not starve existing replies,
            # even if its timeout exceeds the normal polling interval.
            self.create_at = time.monotonic() + 30
            raise
        if created:
            # The opaque session does not exist until the local thread is known.
            job, row = created
            key = job["id"]
        elif recovery:
            # A long-running turn may leave the latest 100 eligible sessions while
            # it is active. Recover its exact binding without widening new claims.
            key = job["session"]
            row = current.get(key) or bindings(self.cfg, session=key).get(key)
        else:
            available = [s for s in current if s not in self.workers and s not in blocked]
            request = dict(action="claim", sessions=available)
            presence = self.presence(now, current)
            if presence:
                request["presence"] = presence
            elif not available:
                return False
            if self.followup_models:
                request["model_node"] = node_label()
            job = post(self.cfg, request)["job"]
            if job is None:
                return False
            require(
                isinstance(job, dict)
                and job.get("mode") == "reply"
                and job.get("session") in available
                and valid_job_id(job),
                "无效的任务领取回执。",
            )
            key = job["session"]
            row = current[key]
        args = job, row, recovery
        if once:
            handle_task(self.cfg, *args)
        else:
            if recovery:
                self.retry_at[key] = now + 30
            worker = threading.Thread(target=self._work, args=args, daemon=True)
            self.workers[key] = worker
            worker.start()
        return True


def bridge(once=False, check=False, *, background=False):
    cfg = configuration()
    # Never take pending work before checking that this account can reach the daemon.
    with daemon() as conn:
        LocalCodex(conn, None).initialize()
    if check:
        code, data = api(cfg[0], "/api/version")
        require(
            code == 200 and compatible_service(data.get("version"), 4),
            "请检查云端版本与 HTTPS。",
        )
        with mobile_db() as db:
            history_count = len(list(project_rows(db, profile_id(cfg), history=True))) if db else 0
            create_count = len(create_projects(db, profile_id(cfg)))
        require(
            not history_count or compatible_service(data["version"], 7),
            "历史同步需要 v0.7 至 v0.15 云端。",
        )
        code, _ = api(cfg[0], "/api/questions/" + str(uuid4()), cfg[1])
        require(code == 404, f"发送端权限检查失败，HTTP {code}。")
        print("已连接 Codex daemon 和 AgentNote 服务，发送端鉴权通过。")
        print(
            f"本机已绑定会话数 {len(bindings(cfg))}，历史项目数 {history_count}。未领取消息或启动模型。"
        )
        if create_count:
            print(f"本机允许手机新建对话的项目数 {create_count}。")
            if not compatible_service(data["version"], 9):
                print("新建对话需将云端升级至 v0.9。现有追问可继续使用。")
        return data["version"]
    lock = config_file().with_name("bridge.lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        watch = bridge_watch(fp, background)
        print("手机会话桥接已启动。等待已授权目录的手机请求，按 Ctrl+C 停止。", flush=True)
        workers = BridgeWorkers(cfg, advertise=not once)
        if not once:
            for worker in (
                history_worker,
                notice_worker,
                observe_worker,
                media_worker,
                file_index_worker,
                file_worker,
                file_worker,  # Two independent slots for previews and user actions.
                approval_worker,
                interrupt_worker,
            ):
                threading.Thread(target=worker, args=(cfg, watch), daemon=True).start()
        while bridge_continue(watch):
            require(cfg == configuration(), "配置已变化，请核对后重启桥接。")
            try:
                claimed = workers.poll(once=once)
                if once and not claimed:
                    history_once(cfg)
                    media_once(cfg)
                    file_once(cfg)
            except BRIDGE_ERRORS:
                if once:
                    raise
                print("领取或回报失败，请检查服务与设备授权。未自动重放操作。", file=sys.stderr)
                claimed = False
            if once:
                return
            if not claimed:
                time.sleep(4)


class DaemonOffline(AgentNoteError):
    """A missing/refused local endpoint, distinct from an unsafe or incompatible one."""


def launch_daemon(probe):
    try:
        subprocess.run(
            ["codex", "app-server", "daemon", "start"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            cwd=Path.home(),
            env={**os.environ, "CODEX_HOME": str(CODEX)},
        )
    except (OSError, subprocess.SubprocessError):
        raise AgentNoteError("启动 Codex 后台服务失败，请核对本机 codex 命令和环境。") from None
    # Another terminal may have started it concurrently. Check the socket and
    # complete the real handshake, regardless of the CLI's exit status.
    for _ in range(25):
        try:
            return probe()
        except DaemonOffline:
            time.sleep(0.2)
    raise AgentNoteError("未能启动 Codex daemon，请检查 codex app-server daemon version。")


_wake_lock = threading.Lock()
_wake_after = 0


def probe_daemon():
    with daemon() as conn:
        LocalCodex(conn, None).initialize()


def wake_daemon():
    """Serialize offline recovery across workers. Never restart an untrusted endpoint."""
    global _wake_after
    with _wake_lock:
        try:
            probe_daemon()
        except DaemonOffline:
            require(time.monotonic() >= _wake_after, "Codex 后台服务暂不可用，请稍后重试。")
            try:
                launch_daemon(probe_daemon)
            except Exception:
                _wake_after = time.monotonic() + 30
                raise
        _wake_after = 0


def check_start():
    try:
        return bridge(check=True)
    except DaemonOffline:
        print("正在启动本机 Codex daemon…", flush=True)
    return launch_daemon(lambda: bridge(check=True))


def bridge_files():
    paths = ("manage.py", "agentnote_common.py", "agentnote_hook.py")
    return tuple((s.st_dev, s.st_ino, s.st_mtime_ns) for s in ((HERE / p).stat() for p in paths))


def bridge_host():
    # A shared home directory does not mean the Unix daemon is on this node.
    return digest(os.fsencode(os.uname().nodename) + b"\0" + os.fsencode(CODEX.resolve()))


def node_label():
    return bridge_host()[:12]


def bridge_watch(fp, background):
    # Only the holder of bridge.lock publishes its identity. Never signal a PID:
    # a late stop request can only affect the run that generated this ticket.
    st = os.fstat(fp.fileno())
    require(
        stat.S_ISREG(st.st_mode)
        and st.st_uid == os.getuid()
        and st.st_nlink == 1
        and stat.S_IMODE(st.st_mode) == 0o600,
        "请核对 bridge.lock 的类型、归属及 600 权限。",
    )
    ticket = uuid4().hex if background else None
    fp.seek(0)
    fp.write(encode(dict(host=bridge_host(), ticket=ticket, recover=True, version=CLIENT_VERSION)))
    fp.truncate()
    fp.flush()
    return (ticket, bridge_files()) if background else None


def bridge_continue(watch):
    if watch is None:
        return True
    ticket, files = watch
    return (
        files == bridge_files() and read(config_file().with_name("bridge.stop")) != ticket.encode()
    )


def bridge_state():
    lock = config_file().with_name("bridge.lock")
    try:
        lock.parent.lstat()
        directory(lock.parent, private=True)
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r+b") as fp:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raw = fp.read(1024)
            if not raw:
                return {}  # Pre-0.7.2 foreground bridge.
            state = json.loads(raw)
            if state["host"] != bridge_host():
                host = state["host"]
                label = host[:12] if re.fullmatch("[0-9a-f]{64}", host) else "未知"
                raise AgentNoteError(
                    f"其他节点或 CODEX_HOME 的桥接正在运行（{label}），"
                    f"当前节点为 {node_label()}。请在原节点核对。"
                )
            return state
    return None


SERVICE = "agentnote-bridge.service"


def service_path():
    return Path.home() / ".config" / "systemd" / "user" / SERVICE


def service_marker(body):
    return f"# AgentNote v1 {node_label()} {digest(body)}\n".encode()


def managed_service():
    unit = read(service_path())
    if unit is None:
        return False
    header, _, body = unit.partition(b"\n")
    require(
        header + b"\n" == service_marker(body),
        f"用户服务文件来自其他节点、配置或已修改，请在原节点核对。当前节点 {node_label()}。",
    )
    return True


def service_unit():
    import shutil

    def quote(path):
        value = str(path)
        require(
            path.is_absolute() and value.isprintable() and not set(value).intersection('"\\$%:'),
            "服务路径含特殊字符，请使用 bridge --start。",
        )
        return f'"{value}"'

    # Only persist the tools we need. In particular don't save shell variables,
    # credentials or relative PATH entries in the unit.
    codex_path = shutil.which("codex")
    require(codex_path, "请先安装 codex 并检查 PATH。")
    folders = []
    for tool in (codex_path, shutil.which("node")):
        if tool:
            directory_path = Path(tool).parent
            quote(directory_path)
            if directory_path not in folders:
                folders.append(directory_path)
    search = ":".join(map(str, folders)) + ":/usr/local/bin:/usr/bin:/bin"
    # Keep the Codex daemon and its independent jobs alive on service stop.
    body = f"""[Unit]
Description=AgentNote user bridge

[Service]
Type=simple
UMask=0077
Environment="PATH={search}"
Environment="CODEX_HOME={quote(CODEX)[1:-1]}"
ExecStart={quote(Path(sys.executable))} -IB {quote(HERE / "manage.py")} bridge --service-node {node_label()}
Restart=on-failure
RestartSec=30
KillMode=process
StandardOutput=null
StandardError=null

[Install]
WantedBy=default.target
""".encode()
    return service_marker(body) + body


def user_systemctl(*args):
    require(
        sys.platform == "linux"
        and os.getuid() == os.geteuid() != 0
        and (os.getenv("XDG_CONFIG_HOME") or str(Path.home() / ".config"))
        == str(Path.home() / ".config"),
        "需要使用默认配置目录的 Linux 普通账号，其他环境请用 bridge --start。",
    )
    try:
        result = subprocess.run(
            ["/usr/bin/systemctl", "--user", "--no-ask-password", "--no-pager", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        raise AgentNoteError("无法访问 systemd 用户服务，可使用 bridge --start。") from None
    require(
        result.returncode == 0,
        f"用户服务操作 {args[0]} 失败，请核对 systemctl --user 状态或使用 bridge --start。",
    )
    return result.stdout


def verify_service():
    result = user_systemctl("show", "--all", "--property=FragmentPath,DropInPaths", SERVICE)
    require(
        set(result.splitlines())
        == {b"DropInPaths=", b"FragmentPath=" + os.fsencode(service_path())},
        "用户服务路径不符或存在附加配置，请手动核对。",
    )


def install_service():
    require(bridge_state() is None, "请在任务结束后先停止已有桥接，再安装用户服务。")
    unit = service_path()
    require(not managed_service(), "已安装用户服务，请使用 bridge --start。")
    user_systemctl("show", "--property=Version")
    body = service_unit()
    check_start()
    for folder in (unit.parents[2], unit.parents[1], unit.parent):
        directory(folder)
    # Link a complete file without ever replacing an existing user unit.
    with tempfile.NamedTemporaryFile(dir=unit.parent) as tmp:
        tmp.write(body)
        tmp.flush()
        os.link(tmp.name, unit)
    enabled = False
    try:
        user_systemctl("daemon-reload")
        verify_service()
        enabled = True
        user_systemctl("enable", "--now", SERVICE)
        wait_bridge()
    except Exception:
        if managed_service():
            if enabled:
                user_systemctl("disable", "--now", SERVICE)
            unit.unlink()
            user_systemctl("daemon-reload")
        raise
    print(f"已安装并启动用户服务，节点 {node_label()}。下次用户管理器启动时自动运行。")


def remove_service():
    if not managed_service():
        print("未安装 AgentNote 用户服务。")
        return
    verify_service()
    user_systemctl("disable", "--now", SERVICE)
    if managed_service():
        service_path().unlink()
    user_systemctl("daemon-reload")
    print("已停用并移除用户服务，保留客户端配置、授权和 Codex。")


def run_service(node):
    # A shared home can enable the same user unit on several machines.
    # On other nodes exit successfully before touching any Codex socket.
    if node != node_label() or not managed_service() or current_bridge():
        return
    check_start()
    bridge(background=True)


def bridge_control(stop=False):
    print(f"本机节点代号 {node_label()}。")
    state = bridge_state()
    if managed_service():
        if stop:
            verify_service()
            user_systemctl("stop", SERVICE)
            state = bridge_state()
            print("已停止用户服务，保留自动启动设置。")
        else:
            print("已安装 systemd 用户服务。")
    if state is None:
        print("桥接未运行。")
    elif not state.get("ticket"):
        print("已有手动或旧版桥接，请在原终端按 Ctrl+C 停止。")
    elif stop:
        ticket = state["ticket"]
        require(re.fullmatch("[a-f0-9]{32}", ticket), "无法确认后台桥接的运行标识。")
        atomic(config_file().with_name("bridge.stop"), ticket.encode())
        print("已请求后台桥接退出，可用 bridge --status 核对。")
        print("不会停止 Codex。进行中的任务将暂停跟踪，重启桥接后再核对。")
    else:
        if state.get("version") == CLIENT_VERSION:
            print(f"后台桥接正在运行，版本 v{CLIENT_VERSION}。")
        else:
            print("旧版后台桥接正在运行，请在任务结束后停止并重启。")


def maintenance_stop():
    """Called only by the local updater, which verifies this file before launch."""
    state = bridge_state()
    if state is None:
        print("AGENTNOTE_BRIDGE=idle")
        return
    ticket = state.get("ticket")
    require(ticket, "前台桥接正在运行，请先在原终端停止。")
    cfg = configuration()
    with start_guard(cfg):
        require(not pending_tasks(cfg), "仍有手机任务在跟踪，请等任务结束后再更新。")
        # Never send a stop signal to another process, or follow a replaced worker.
        require(bridge_state() == state, "桥接状态发生变化，请重试。")
        if managed_service():
            verify_service()
            user_systemctl("stop", SERVICE)
        else:
            require(re.fullmatch("[a-f0-9]{32}", ticket), "无法确认后台桥接的运行标识。")
            atomic(config_file().with_name("bridge.stop"), ticket.encode())
        deadline = time.monotonic() + 20
        while bridge_state() is not None:
            require(time.monotonic() < deadline, "桥接尚未退出，请用 bridge --status 核对。")
            time.sleep(0.2)
    print("AGENTNOTE_BRIDGE=restart")


def current_bridge():
    # A process can hold the lock briefly before publishing its capabilities.
    state = bridge_state()
    for _ in range(3):
        if state != {}:
            break
        time.sleep(0.05)
        state = bridge_state()
    if state is None:
        return False
    if state.get("ticket"):
        require(
            read(config_file().with_name("bridge.stop")) != state["ticket"].encode(),
            "后台桥接正在退出，请稍后重试。",
        )
        require(
            state.get("recover") is True and state.get("version") == CLIENT_VERSION,
            "旧版后台桥接仍在运行，请先执行 agentnote-client bridge --stop，退出后再启动。",
        )
    else:
        require(
            state.get("recover") is True and state.get("version") == CLIENT_VERSION,
            "旧版前台桥接仍在运行，请先在原终端按 Ctrl+C 停止，再重新启动。",
        )
    return True


def ensure_bridge():
    if current_bridge():
        print("已复用正在运行的桥接。")
        return
    if managed_service():
        verify_service()
        user_systemctl("start", SERVICE)
        wait_bridge()
        return
    child = subprocess.Popen(
        [sys.executable, "-IB", str(HERE / "manage.py"), "bridge", "--background"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=Path.home(),
        env={**os.environ, "CODEX_HOME": str(CODEX)},
    )
    wait_bridge(child)


def wait_bridge(child=None):
    deadline = time.monotonic() + 32
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if current_bridge():
            print("后台桥接已启动。停止请用 agentnote-client bridge --stop。")
            return
        if child is not None and child.poll() is not None:
            break
    raise AgentNoteError(
        "未确认后台桥接启动，请用 bridge --status 和 manage.py bridge --check 核对。"
    )


def add_history_grant(db, profile, scope):
    count = db.execute(
        "SELECT count(*) FROM projects JOIN history_grants USING(scope) WHERE profile=?",
        (profile,),
    ).fetchone()[0]
    require(count < 100, "本设备已授权 100 个历史项目，请先停用不用的项目。")
    db.execute("INSERT INTO history_grants VALUES(?,?)", (scope, uuid4().hex))
    db.execute("INSERT OR IGNORE INTO history_advertised VALUES(?)", (profile,))


def project_name(cwd, db, profile):
    base = "".join(c if c.isprintable() and c != chr(92) else "-" for c in cwd.name)
    base = "项目" if PRIVATE_VALUE.search(base) else base.strip()[:60].rstrip() or "项目"
    used = {row["project"] for row in project_rows(db, profile)} if db is not None else set()
    name, number = base, 2
    while name in used:
        suffix = f"-{number}"
        name = base[: 60 - len(suffix)] + suffix
        number += 1
    return name


def authorize_start(cfg, cwd, name):
    profile = profile_id(cfg)
    scope = uuid4().hex
    key = "anp_" + secrets.token_urlsafe(18)
    with mobile_db(create=True) as db:
        db.execute("BEGIN IMMEDIATE")
        require(
            configuration() == cfg
            and Path.cwd().resolve(strict=True) == cwd
            and project_row(db, profile, str(cwd)) is None
            and project_name(cwd, db, profile) == name,
            "目录、项目或账户已更改，请核对后重试。",
        )
        db.execute("INSERT INTO projects VALUES(?,?,?,?,1,1)", (scope, profile, str(cwd), name))
        db.execute("INSERT INTO inherited_grants(scope,project_key) VALUES(?,?)", (scope, key))
        db.execute("INSERT INTO prompt_grants VALUES(?,?)", (scope, uuid4().hex))
        add_history_grant(db, profile, scope)
    require_private_terminal()
    print("项目验证码长期有效，仅在自己的手机输入。勿发给 Codex 或他人。")
    print(key, flush=True)


def start_hooks(prompts, *, approvals=False):
    # Registration is not proof of trust. Preserve existing Codex choices and
    # point to the appropriate installer only when the expected command is absent.
    try:
        entries = parse(read(HOOKS))["hooks"]
    except (AgentNoteError, OSError, ValueError):
        print("无法检查 hooks.json，请在 Codex /hooks 确认同步命令和信任状态。")
        return

    cmd = shlex.join([sys.executable, "-IB", str(HERE / "manage.py"), "hooks"])
    if not hook_registered(entries, "Stop"):
        print(f"未检测到此客户端的 Stop，自动同步回答需要安装并信任 Hook。可运行 {cmd} install")
    if prompts and not all(hook_registered(entries, e) for e in PROMPT_EVENTS):
        print(f"同步电脑输入需要附加 Hook，请在安装 Stop 后运行 {cmd} prompts")
    if approvals and not approval_installed(entries):
        print(f"原生审批需同节点新版 Bridge。旧版回退可在安装普通权限提醒后运行 {cmd} approvals")
    print("请在 Codex /hooks 核对并信任所需命令。")


@contextmanager
def start_guard(cfg):
    directory(config_file().parent, private=True)
    with os.fdopen(
        os.open(
            config_file().with_name("start.lock"), os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600
        ),
        "r+b",
    ) as fp:
        try:
            fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise AgentNoteError("另一个终端正在启动，请稍后重试。") from None
        require(configuration() == cfg, "发送端配置已变化，请重新核对。")
        # Check the shared-home owner before launching a daemon on this node.
        bridge_state()
        managed_service()
        yield


def start():
    require_private_terminal()
    cfg = configuration()
    cwd = Path.cwd().resolve(strict=True)
    profile = profile_id(cfg)
    with mobile_db() as db:
        old = project_row(db, profile, str(cwd)) if db is not None else None
        name = old["project"] if old else project_name(cwd, db, profile)
        approvals = bool(
            old
            and db.execute(
                "SELECT 1 FROM approval_grants WHERE scope=?", (old["scope"],)
            ).fetchone()
        )
    print(f"当前项目「{name}」 · 仅限 {str(cwd)!r} · 同步至 {cfg[0]}。")
    start_hooks(old is None or bool(old["epoch"]), approvals=approvals)
    if old is None:
        print("将公开项目简称，同步最终回答和电脑输入（每轮最多 4000 字，可能实时上传）。")
        print("手机可按需查找标题和提问预览、读取历史问答，包括以前未上传或已从云端删除的输入。")
        print("允许手机追问和追加，继承原会话权限，可能产生费用、写文件、执行命令或联网。")
        print("原会话可能具有完全访问权限或无需审批。服务器管理员和收件箱读者能查看同步内容。")
        print("请核对目录、服务器、MCP 和 Hook。勿在此目录输入密钥或其他敏感信息。")
        if input("确认开启以上全部权限并启动？[y/N]  ").strip().lower() != "y":
            print("已取消，未授权或启动。")
            return
    else:
        print("沿用已有授权，保留原绑定、验证码和各项开关。")
    with start_guard(cfg):
        version = check_start()
        if old is None:
            require(compatible_service(version, 7), "按需读取历史需要 v0.7 至 v0.15 云端。")
            require(
                post(cfg, {"action": "policy", "project": name}).get("supports_inherit") is True,
                "服务器不支持继承电脑权限，请先升级。",
            )
        ensure_bridge()
        if old is None:
            authorize_start(cfg, cwd, name)
        else:
            require(
                configuration() == cfg and grant(cfg, str(cwd)) == old,
                "项目或账户已更改，请核对后重试。",
            )
        require(Path.cwd().resolve(strict=True) == cwd, "目录已变化，请重新启动。")
    sys.stdout.flush()
    os.execvp("codex", ["codex", "--remote", "unix://", "-C", str(cwd)])


def main():
    parser = argparse.ArgumentParser(description="AgentNote 发送端")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("start", help="在当前项目启动手机桥接和 Codex")
    for cmd in ("configure", "pair", "register", "status"):
        commands.add_parser(cmd)
    commands.add_parser("hooks").add_argument(
        "action",
        choices=[
            "install",
            "rollback",
            "prompts",
            "prompts-rollback",
            "approvals",
            "approvals-rollback",
        ],
    )
    commands.add_parser("test").add_argument("kind", choices=list(EVENTS))
    mobile = commands.add_parser("mobile", help="当前目录的手机同步授权")
    operation = mobile.add_subparsers(dest="operation", required=True)
    operation.add_parser("manage", help="交互管理各项目的手机授权")
    create = operation.add_parser("create", help="允许手机在当前项目新建对话")
    create.add_argument("mode", choices=["off", "readonly", "workspace"])
    enable = operation.add_parser("enable")
    enable.add_argument("--project", required=True, help="在手机上显示的项目简称")
    enable.add_argument("--reply", action="store_true", help="允许手机追问本目录已同步的会话")
    enable.add_argument("--steer", action="store_true", help="允许在手机发起的轮次中追加消息")
    enable.add_argument(
        "--inherit", action="store_true", help="开启追问并继承原会话权限，需在本机确认"
    )
    permissions = operation.add_parser("permissions", help="切换当前已授权项目的续聊权限")
    permissions.add_argument("mode", choices=["readonly", "inherit"])
    prompts = operation.add_parser("prompts", help="当前项目是否同步电脑端提示词")
    prompts.add_argument("mode", choices=["on", "off"])
    history = operation.add_parser("history", help="允许手机按需查找并读取本项目历史")
    history.add_argument("mode", choices=["on", "off"])
    progress = operation.add_parser("progress", help="是否同步本项目新回合的公开运行过程")
    progress.add_argument("mode", choices=["on", "off"])
    media = operation.add_parser("media", help="允许手机按需查看新回答引用的项目图片和 PDF")
    media.add_argument("mode", choices=["on", "off"])
    files = operation.add_parser("files", help="管理当前项目的端到端加密文件授权")
    files.add_argument(
        "mode",
        choices=["status", "readonly", "upload", "pair", "revoke", "off", "audit"],
        nargs="?",
        default="status",
    )
    files.add_argument(
        "--allow", action="append", default=[], help="允许阅读的相对子目录，可多次指定"
    )
    files.add_argument("--inbox", default="", help="允许上传新文件的独立相对目录")
    files.add_argument("--peer", default="", help="要撤销的配对编号")
    operation.add_parser("key", help="查看当前项目的手机验证码")
    operation.add_parser("disable")
    operation.add_parser("list")
    options = commands.add_parser(
        "bridge", help="运行手机会话桥接进程"
    ).add_mutually_exclusive_group()
    options.add_argument("--once", action="store_true", help="最多处理一次领取请求后退出")
    options.add_argument("--check", action="store_true", help="检查 daemon、服务与配置，不领取消息")
    options.add_argument("--status", action="store_true", help="检查本机桥接运行状态")
    options.add_argument("--start", action="store_true", help="启动后台桥接，不打开 Codex 窗口")
    options.add_argument("--stop", action="store_true", help="请求本机后台桥接退出")
    options.add_argument("--install-service", action="store_true", help="安装并启用 Linux 用户服务")
    options.add_argument("--remove-service", action="store_true", help="停用并移除 Linux 用户服务")
    options.add_argument("--maintenance-stop", action="store_true", help=argparse.SUPPRESS)
    options.add_argument("--service-node", help=argparse.SUPPRESS)
    options.add_argument("--background", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.command == "start":
        return start()
    os.umask(0o077)
    if args.command in ("configure", "pair"):
        configure(args.command == "pair")
    elif args.command == "mobile":
        mobile_project(args)
    elif args.command == "bridge":
        if args.status or args.stop:
            bridge_control(args.stop)
        elif args.maintenance_stop:
            maintenance_stop()
        elif args.remove_service:
            remove_service()
        elif args.service_node is not None:
            run_service(args.service_node)
        elif args.start or args.install_service:
            with start_guard(configuration()):
                if args.install_service:
                    install_service()
                else:
                    check_start()
                    ensure_bridge()
                    print(f"本机节点代号 {node_label()}。未打开交互窗口，未修改项目授权。")
        else:
            bridge(args.once, args.check, background=args.background)
    elif args.command == "register":
        register()
    elif args.command == "hooks":
        hooks(args.action)
    elif args.command == "status":
        configuration()
        print("发送端配置可读，MCP 已注册 =", registered())
        entries = parse(read(HOOKS))["hooks"]
        for event in (*EVENTS.values(), *PROMPT_EVENTS):
            print(event, "配置数 =", entries.get(event, []).count(group(event)))
        print("PermissionRequest 兼容审批 Hook 已安装 =", approval_installed(entries))
        print("仅核对本机文件，信任和启用状态请在 /hooks 查看。")
    else:
        event = EVENTS[args.kind]
        state = deliver({"hook_event_name": event, "tool_name": "Bash"}, event, testing=True)
        print("模拟事件", event, "delivery =", state)


# Project files. Browser-supplied IDs only resolve through this computer's
# per-grant catalog. No user-facing error or log includes an absolute path.
_FILE_DENIED = "文件不存在、已移走或无权访问。"
_FILE_CHANGED = "文件或目录已变化，请刷新后复核当前版本。"
_FILE_REVOKED = "文件授权已变化，请在原电脑重新核对。"
_FILE_FORMAT = "文件格式无效、受保护或超过安全预览上限。"
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_FILE_SEGMENT = 256 * 1024
_FILE_MIMES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
_FILE_UPLOAD = frozenset(_FILE_MIMES) | {".csv", ".tsv", ".txt", ".md", ".markdown"}
_FILE_SENSITIVE = re.compile(
    r"(?:^|[._ -])(?:id_(?:rsa|dsa|ecdsa|ed25519)|authorized_keys|known_hosts|"
    r"credentials?|passwords?|passwd|secrets?|tokens?|private[_-]?keys?|api[_-]?keys?|"
    r"auth|cookies?|netrc|shadow|kubeconfig|client\.json|mobile\.sqlite3)(?:[._ -]|$)"
    r"|\.(?:pem|key|crt|cer|pfx|p12|der|jks|keystore|gpg|kdbx|env|ovpn|ssh|pub)$",
    re.I,
)


class FileAccessError(AgentNoteError):
    """Safe to return through the authenticated file channel."""


def _file_assert(test, message=_FILE_DENIED):
    if not test:
        raise FileAccessError(message)


def _file_component(value):
    return (
        isinstance(value, str)
        and value.isprintable()
        and value
        and value.strip() == value
        and not value.startswith((".", "-"))
        and not any(c in value for c in '/\\:*?"<>|%#\x00')
        and len(value.encode()) <= 240
        and not PRIVATE_VALUE.search(value)
        and not _FILE_SENSITIVE.search(value)
    )


def _file_path(path):
    return (
        isinstance(path, str)
        and path.isprintable()
        and len(path.encode()) <= 1024
        and path.count("/") < 32
        and all(_file_component(p) for p in path.split("/"))
    )


def _file_kind(path):
    ext = Path(path).suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".csv", ".tsv", ".xlsx"):
        return "table"
    if ext in _FILE_MIMES:
        return "image"
    if ext in (".log", ".out", ".err"):
        return "log"
    if ext in (
        ".txt",
        ".md",
        ".markdown",
        ".json",
        ".yaml",
        ".yml",
        ".py",
        ".r",
        ".sh",
        ".bash",
        ".js",
        ".ts",
        ".toml",
        ".sql",
        ".rs",
        ".c",
        ".cpp",
        ".h",
        ".java",
        ".xml",
        ".ini",
        ".rst",
    ):
        return "text"
    return "other"


def _file_identity(st):
    return f"{st.st_dev}:{st.st_ino}"


def _file_version(st):
    fields = (_file_identity(st), st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    return hashlib.sha256(str(fields).encode()).hexdigest()[:32]


def _file_number(req, key, default=0, maximum=2**53 - 1):
    value = req.get(key, default)
    _file_assert(type(value) is int and 0 <= value <= maximum, "文件分页或筛选参数无效。")
    return value


@contextmanager
def _file_folder(cwd, rel="", pins=None):
    # Start at / and descend solely by descriptor. Pin the project and all
    # explicit read/write roots, including named intermediate directories.
    root = Path(cwd)
    _file_assert(
        root.is_absolute() and str(root) == cwd and len(root.parts) > 1 and root.anchor == "/"
    )
    _file_assert(all(not p.startswith(".") for p in root.parts[1:]))
    _file_assert(not rel or _file_path(rel))
    fd = os.open("/", _FILE_FLAGS | os.O_DIRECTORY)
    try:
        path = ""
        for idx, part in enumerate(root.parts[1:] + Path(rel).parts, start=1):
            child = os.open(part, _FILE_FLAGS | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if idx < len(root.parts) - 1:
                continue
            if idx >= len(root.parts):
                path = f"{path}/{part}" if path else part
            st = os.fstat(fd)
            _file_assert(st.st_uid == os.getuid())
            if pins is not None and path in pins:
                _file_assert(pins[path] == _file_identity(st), _FILE_CHANGED)
        yield fd
    finally:
        os.close(fd)


def _file_roots(cwd, roots, upload):
    _file_assert(
        isinstance(roots, list)
        and 1 <= len(roots) <= 32
        and all(r == "." or _file_path(r) for r in roots),
        "至少指定一个已存在的项目相对目录。请核对隐藏目录、保留名称与路径。",
    )
    _file_assert(
        isinstance(upload, str) and (not upload or (_file_path(upload) and upload not in roots)),
        "请选择单独的上传子目录，不可使用项目根目录。",
    )
    forbidden = {"bin", "sbin", "hooks", "autostart", "startup", "cron.d", "site-packages"}
    _file_assert(
        not forbidden.intersection(upload.casefold().split("/")),
        "上传目录不得是自动运行或程序安装目录。",
    )
    pins = {"": None}
    for name in roots + ([upload] if upload else []):
        part = ""
        for segment in Path(name).parts:
            part = f"{part}/{segment}" if part else segment
            pins[part] = None
    try:
        for path in pins:
            with _file_folder(cwd, path) as fd:
                st = os.fstat(fd)
                _file_assert(
                    not upload or path != upload or not st.st_mode & 0o022,
                    "上传目录不得允许组或其他用户写入。",
                )
                pins[path] = _file_identity(st)
    except (OSError, ValueError, TypeError):
        raise FileAccessError("请核对授权目录是否存在、属于当前用户且不是软链接。") from None
    return pins


def file_validate_roots(cwd, roots, upload=""):
    _file_roots(cwd, roots, upload)


def _file_blocks(db, cwd):
    # A nested project always has its own policy. Do not leak its name in
    # ancestor listings, even if the profile associated with it is different.
    prefix = cwd + "/"
    return {
        row[0][len(prefix) :]
        for row in db.execute("SELECT cwd FROM projects")
        if row[0].startswith(prefix)
    }


def file_pin_roots(db, scope, cwd, roots, upload="", *, reviewed=None):
    pins = _file_roots(cwd, roots, upload)
    _file_assert(reviewed is None or pins == reviewed, "确认后目录已变化，请重新核对。")
    _file_assert(
        not _file_blocks(db, cwd).intersection(pins), "所选目录包含独立项目，请在子项目内单独授权。"
    )
    db.executemany(
        """INSERT INTO file_roots(epoch,path,identity)
                      SELECT epoch,?,? FROM file_grants WHERE scope=?""",
        [(path, identity, scope) for path, identity in pins.items()],
    )


def _file_active(grant):
    fresh = file_grant(grant["scope"], grant.get("peer"))
    _file_assert(
        fresh
        and all(
            fresh.get(k) == grant.get(k)
            for k in ("scope", "cwd", "epoch", "profile", "node", "roots", "upload")
        ),
        _FILE_REVOKED,
    )


def file_audit(grant, op, ok, name=""):
    epoch = grant["epoch"]
    ops = {
        "list",
        "search",
        "recent",
        "stat",
        "preview",
        "thumb",
        "download",
        "upload",
        "turn",
        "prepare",
        "status",
        "audit",
        "reference",
        "origin",
        "pair",
        "revoke",
    }
    if not isinstance(op, str) or op not in ops:
        op = "denied"
    # Never persist user-supplied denied paths, queries or file contents.
    name = name if ok and _file_component(name) else ""
    with mobile_db() as db:
        if db is None:
            return
        db.execute(
            """INSERT INTO file_audit SELECT epoch,?,?,?,?,? FROM file_grants WHERE epoch=?""",
            (int(time.time()), (grant.get("peer") or "")[:12], op, int(ok), name, epoch),
        )
        db.execute(
            """DELETE FROM file_audit WHERE rowid IN
            (SELECT rowid FROM file_audit WHERE epoch=? ORDER BY rowid DESC LIMIT -1 OFFSET 1000)""",
            (epoch,),
        )


class _FileView:
    def __init__(self, grant):
        _file_active(grant)
        self.grant = grant
        self.epoch = grant["epoch"]
        self.cwd = grant["cwd"]
        self.upload = grant["upload"]
        self.roots = ["" if root == "." else root for root in grant["roots"]]
        if self.upload:
            self.roots.append(self.upload)
        with mobile_db() as db:
            self.blocks = _file_blocks(db, self.cwd)
            self.pins = dict(
                db.execute("SELECT path,identity FROM file_roots WHERE epoch=?", (self.epoch,))
            )
        _file_assert(
            "" in self.pins and all(root in self.pins for root in self.roots), _FILE_REVOKED
        )

    def allowed(self, path):
        if not path:
            return True
        if not _file_path(path):
            return False
        # Do not expose ancestors of another grant as a file, even if
        # a user has replaced the original directory.
        if any(path == b or path.startswith(b + "/") for b in self.blocks):
            return False
        return path in self.pins or any(not r or path.startswith(r + "/") for r in self.roots)

    def children(self, path, fd):
        # Above the selected roots show only the explicitly pinned route.
        # Don't enumerate sibling names or leak their number via a cursor.
        if any(not r or path == r or path.startswith(r + "/") for r in self.roots):
            with os.scandir(fd) as files:
                for child in files:
                    yield child.name
        else:
            for part in sorted(self.pins):
                if part and part.rpartition("/")[0] == path:
                    yield part.rpartition("/")[2]

    def folder(self, path):
        _file_assert(self.allowed(path))
        return _file_folder(self.cwd, path, self.pins)

    def resolve(self, handle):
        if handle == "":
            return ""
        _file_assert(isinstance(handle, str) and re.fullmatch("[a-f0-9]{32}", handle))
        with mobile_db() as db:
            row = db.execute(
                "SELECT path FROM file_handles WHERE epoch=? AND handle=? AND stamp>?",
                (self.epoch, handle, int(time.time()) - 30 * 86400),
            ).fetchone()
        _file_assert(row and self.allowed(row["path"]))
        return row["path"]

    def handles(self, items):
        # Store opaque addresses only for the small returned page. Searching a
        # large tree never inserts a full project index or exposes a read API for paths.
        pairs = [(item["path"], item["path"].rpartition("/")[0]) for item in items]
        paths = {p for pair in pairs for p in pair if p}
        ids = {"": ""}
        now = int(time.time())
        if paths:
            with mobile_db() as db:
                _file_assert(self.blocks == _file_blocks(db, self.cwd), _FILE_CHANGED)
                db.executemany(
                    """INSERT INTO file_handles VALUES(?,?,?,?)
                   ON CONFLICT(epoch,path) DO UPDATE SET stamp=excluded.stamp""",
                    [(self.epoch, uuid4().hex, p, now) for p in paths],
                )
                for p in paths:
                    ids[p] = db.execute(
                        "SELECT handle FROM file_handles WHERE epoch=? AND path=?", (self.epoch, p)
                    ).fetchone()[0]
                db.execute(
                    """DELETE FROM file_handles WHERE epoch=? AND stamp<=?""",
                    (self.epoch, now - 30 * 86400),
                )
                if (
                    db.execute(
                        "SELECT count(*) FROM file_handles WHERE epoch=?", (self.epoch,)
                    ).fetchone()[0]
                    > 16000
                ):
                    db.execute(
                        """DELETE FROM file_handles WHERE rowid IN
                     (SELECT rowid FROM file_handles WHERE epoch=? ORDER BY stamp,rowid LIMIT 1000)""",
                        (self.epoch,),
                    )
        for item, (path, parent) in zip(items, pairs):
            item.update(id=ids[path], parent=ids[parent])
        _file_active(self.grant)
        return items

    def entry(self, path, st=None):
        _file_assert(self.allowed(path))
        if st is None:
            if path:
                parent, _, name = path.rpartition("/")
                with self.folder(parent) as fd:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            else:
                with self.folder("") as fd:
                    st = os.fstat(fd)
        isdir = stat.S_ISDIR(st.st_mode)
        _file_assert(
            st.st_uid == os.getuid() and (isdir or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1))
        )
        if path in self.pins:
            _file_assert(isdir and _file_identity(st) == self.pins[path], _FILE_CHANGED)
        kind = "dir" if isdir else _file_kind(path)
        return dict(
            name=path.rsplit("/", 1)[-1] or self.grant["project"],
            path=path,
            kind=kind,
            version=_file_version(st),
            size=0 if isdir else st.st_size,
            mtime=int(st.st_mtime),
            download=kind not in ("dir", "other") and st.st_size <= MEDIA_BYTES,
            upload=bool(path and path == self.upload and isdir and not st.st_mode & 0o022),
        )

    def checked(self, req):
        path = self.resolve(req.get("id"))
        item = self.entry(path)
        if "version" in req:
            _file_assert(req["version"] == item["version"], _FILE_CHANGED)
        return item

    def scan(self, req):
        base = self.resolve(req.get("id", ""))
        directory = self.entry(base)
        _file_assert(directory["kind"] == "dir")
        op = req["op"]
        q = req.get("q", "")
        _file_assert(isinstance(q, str) and len(q) <= 128)
        q = q.casefold().strip()
        offset = _file_number(req, "offset", 0, 10000)
        skip = _file_number(req, "scan", 0, 100000)
        since = _file_number(req, "since")
        until = _file_number(req, "until") or 2**53 - 1
        key = req.get("sort", "time" if op == "recent" else "name")
        column = {"name": "name", "time": "mtime", "size": "size"}.get(key, "name")
        pending = deque([base])
        count = 0
        found = []
        start = time.monotonic()
        partial = False
        while pending:
            here = pending.popleft()
            try:
                with self.folder(here) as fd:
                    for child in self.children(here, fd):
                        if count >= skip + 10000 or (
                            count % 100 == 0 and time.monotonic() - start >= 3
                        ):
                            partial = True
                            break
                        count += 1
                        path = f"{here}/{child}" if here else child
                        if not self.allowed(path):
                            continue
                        try:
                            item = self.entry(
                                path, os.stat(child, dir_fd=fd, follow_symlinks=False)
                            )
                        except (OSError, FileAccessError):
                            continue
                        if op != "list" and item["kind"] == "dir":
                            pending.append(path)
                            if op == "recent":
                                continue
                        if (
                            count <= skip
                            or q not in child.casefold()
                            or not since <= item["mtime"] < until
                        ):
                            continue
                        if req.get("kind") and item["kind"] != req["kind"]:
                            continue
                        found.append(item)
            except (FileAccessError, OSError):
                if here == base:
                    raise
                continue
            if partial:
                break
        found.sort(key=lambda r: r["path"])
        found.sort(
            key=lambda r: r[column].casefold() if column == "name" else r[column],
            reverse=bool(req.get("desc", op == "recent")),
        )
        if op != "recent":
            found.sort(key=lambda r: r["kind"] != "dir")
        items = found[offset : offset + 50]
        parents = [
            self.entry("" if str(p) == "." else p.as_posix()) for p in reversed(Path(base).parents)
        ]
        upload = None
        if self.upload:
            try:
                upload = self.entry(self.upload)
            except (OSError, FileAccessError):
                pass
        self.handles(items + [directory] + parents + ([upload] if upload else []))
        return dict(
            items=items,
            dir=directory,
            parents=parents,
            uploadDir=upload,
            more=offset + len(items) < len(found),
            partial=partial,
            scan=count if partial and skip < count <= 100000 else 0,
        )

    def read(self, item, req):
        op = req["op"]
        path = item["path"]
        version = item["version"]
        _file_assert(item["kind"] not in ("dir", "other"), "此格式仅支持查看文件属性。")
        if item["kind"] != "log" or op == "download":
            _file_assert(req.get("version") == version, _FILE_CHANGED)
        parent, _, name = path.rpartition("/")
        with self.folder(parent) as fd:
            with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=fd), "rb") as f:
                st = os.fstat(f.fileno())
                _file_assert(self.entry(path, st)["version"] == version, _FILE_CHANGED)
                if op == "preview" and item["kind"] in ("log", "text"):
                    result = _file_text(f, item, req, st)
                elif (
                    op == "preview"
                    and item["kind"] == "table"
                    and path.lower().endswith((".csv", ".tsv"))
                ):
                    result = _file_csv(f, item, req)
                else:
                    _file_assert(item["download"], "原件超过 8 MiB 传输上限。")
                    data = f.read(st.st_size + 1)
                    _file_assert(len(data) == st.st_size, _FILE_CHANGED)
                    result = _file_content(data, name, req)
                if item["kind"] != "log" or op == "download":
                    _file_assert(self.entry(path)["version"] == version, _FILE_CHANGED)
                else:
                    # A busy log may append while we read a fixed range.
                    after = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    self.entry(path, after)
                    _file_assert(
                        os.path.samestat(st, after) and after.st_size >= st.st_size, _FILE_CHANGED
                    )
        self.handles([item])
        return dict(item=item, **result)

    def upload_file(self, req):
        _file_assert(
            self.upload and self.resolve(req.get("id")) == self.upload, "请核对上传目录与新增授权。"
        )
        name = req.get("name")
        _file_assert(
            _file_component(name)
            and Path(name).suffix.lower() in _FILE_UPLOAD
            and name.casefold()
            not in (
                "agents.md",
                "agents.override.md",
                "claude.md",
                "skill.md",
                "gemini.md",
                "requirements.txt",
                "constraints.txt",
                "copilot-instructions.md",
            )
            and not re.search(
                r"\.(?:exe|sh|js|bat|cmd|ps1|py|php|com|dll|vbs|scr|hta)\.", name, re.I
            ),
            "文件名或上传类型不允许。",
        )
        path = f"{self.upload}/{name}"
        _file_assert(self.allowed(path))
        reqid = req.get("requestId")
        _file_assert(isinstance(reqid, str) and re.fullmatch("[a-zA-Z0-9_-]{16,96}", reqid))
        raw = req.get("data")
        _file_assert(
            isinstance(raw, str) and 0 < len(raw) <= 4 * ((MEDIA_BYTES + 2) // 3),
            "单文件上传上限为 8 MiB。",
        )
        data = base64.b64decode(raw, validate=True)
        _file_assert(0 < len(data) <= MEDIA_BYTES, "单文件上传上限为 8 MiB。")
        _file_content(data, name, req)
        digest = hashlib.sha256(data).hexdigest()
        with self.folder(self.upload) as fd:
            _file_assert(not os.fstat(fd).st_mode & 0o022, "上传目录不得允许组或其他用户写入。")
            with mobile_db() as db:
                item = self.upload_receipt(db, reqid, digest, path, len(data))
            if not item:
                temp = ".agentnote-upload-" + uuid4().hex
                flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
                out = os.open(temp, flags, 0o600, dir_fd=fd)
                try:
                    # A slow disk must not hold a database lock needed by
                    # revocation, approvals, or another running task.
                    with os.fdopen(out, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                        original = os.fstat(f.fileno())
                    with mobile_db() as db:
                        db.execute("BEGIN IMMEDIATE")
                        _file_active(self.grant)
                        item = self.upload_receipt(db, reqid, digest, path, len(data))
                        if not item:
                            self.publish(fd, temp, original, name)
                            temp = None
                            item = self.entry(path)
                            _file_assert(item["size"] == len(data), _FILE_CHANGED)
                            db.execute(
                                "DELETE FROM file_writes WHERE stamp<=?",
                                (int(time.time()) - 86400,),
                            )
                            db.execute(
                                "INSERT INTO file_writes VALUES(?,?,?,?,?,?,?)",
                                (
                                    self.epoch,
                                    reqid,
                                    int(time.time()),
                                    len(data),
                                    digest,
                                    path,
                                    item["version"],
                                ),
                            )
                finally:
                    if temp:
                        os.unlink(temp, dir_fd=fd)
        self.handles([item])
        return dict(item=item)

    def upload_receipt(self, db, reqid, digest, path, size):
        _file_assert(
            not any(path == b or path.startswith(b + "/") for b in _file_blocks(db, self.cwd))
        )
        receipt = db.execute(
            "SELECT * FROM file_writes WHERE epoch=? AND request=?", (self.epoch, reqid)
        ).fetchone()
        if receipt:
            _file_assert(
                receipt["digest"] == digest and receipt["path"] == path,
                "请求编号已使用，请复核上传记录。",
            )
            item = self.entry(path)
            _file_assert(item["version"] == receipt["version"], _FILE_CHANGED)
            return item
        count, total = db.execute(
            """SELECT count(*),coalesce(sum(size),0)
                                   FROM file_writes WHERE epoch=? AND stamp>?""",
            (self.epoch, int(time.time()) - 86400),
        ).fetchone()
        _file_assert(
            count < 100 and total + size <= 64 * 1024 * 1024, "已达到项目近 24 小时上传限额。"
        )

    def publish(self, fd, temp, original, name):
        # A link in the checked directory publishes a complete file atomically
        # and never replaces a conflicting file, folder or symbolic link.
        with self.folder(self.upload) as fresh:
            _file_assert(os.path.samestat(os.fstat(fd), os.fstat(fresh)), _FILE_CHANGED)
            _file_assert(not os.fstat(fresh).st_mode & 0o022)
            current = os.stat(temp, dir_fd=fd, follow_symlinks=False)
            _file_assert(
                current.st_nlink == 1 and _file_version(current) == _file_version(original)
            )
            try:
                os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fresh, follow_symlinks=False)
            except FileExistsError:
                raise FileAccessError("目标目录已有同名文件，请另存为新名称。") from None
            os.unlink(temp, dir_fd=fd)


def _file_secret_guard(text):
    _file_assert(
        not PRIVATE_VALUE.search(text)
        and not re.search(
            r"(?im)(?:^|\s)(?:password|api[_-]?key|access[_-]?token|secret[_-]?key)\s*[:=]\s*\S+"
            r"|anf_[a-zA-Z0-9_-]{24,}|gh[pousr]_[a-zA-Z0-9]{28,}",
            text,
        ),
        "检测到可能的凭据，已阻止文件传输。",
    )


def _file_text(f, item, req, st):
    size = st.st_size
    islog = item["kind"] == "log"
    tail = islog and "offset" not in req
    offset = _file_number(req, "offset", max(0, size - _FILE_SEGMENT) if tail else 0)
    _file_assert(offset <= size, _FILE_CHANGED)
    if islog and offset and not tail:
        # A short trailing fingerprint also detects truncate-and-regrow
        # on the same inode, without reading the entire log.
        _file_assert(
            req.get("cursor") == _file_cursor(f, st, offset),
            "日志已轮转或截断，请从最新末尾重新打开。",
        )
    f.seek(offset)
    data = f.read(min(size - offset, _FILE_SEGMENT))
    _file_assert(b"\x00" not in data, _FILE_FORMAT)
    end = offset + len(data)
    if tail:
        data = b"".join(data.splitlines(keepends=True)[-200:])
        offset = end - len(data)
    # Don't split a UTF-8 sequence between consecutive reads.
    if end < size:
        import codecs

        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text = decoder.decode(data, final=False)
        end -= len(decoder.getstate()[0])
    else:
        text = data.decode("utf-8", errors="replace")
    _file_secret_guard(text)
    return dict(
        text=text,
        offset=offset,
        next=end,
        more=end < size,
        cursor=_file_cursor(f, st, end) if islog else "",
    )


def _file_cursor(f, st, end):
    f.seek(max(0, end - 128))
    return hashlib.sha256(_file_identity(st).encode() + f.read(min(end, 128))).hexdigest()[:32]


def _file_columns(rows, req):
    start = _file_number(req, "column", 0, 16383)
    columns = max((len(r) for r in rows), default=0)
    visible = []
    truncated = False
    budget = 2_000_000
    # Keep even a full page of wide spreadsheet cells bounded in the relay.
    for row in rows:
        part = row[start : start + 50]
        values = []
        for value in part:
            # A workbook can reference a single large shared string in
            # thousands of cells. Bound total work independently of ZIP size.
            budget -= len(value)
            _file_assert(budget >= 0, _FILE_FORMAT)
            _file_secret_guard(value)
            if len(value) > 512:
                truncated = True
                value = value[:511] + "…"
            values.append(value)
        visible.append(values)
    return dict(rows=visible, columns=columns, column=start, truncated=truncated)


def _file_csv(f, item, req):
    import csv

    size = item["size"]
    offset = _file_number(req, "offset")
    _file_assert(offset <= size, _FILE_CHANGED)
    delimiter = "\t" if item["name"].lower().endswith(".tsv") else ","
    record_start = 0

    def lines():
        # CSV records may span physical lines. Remember byte positions after
        # complete records rather than splitting a quoted field on newline.
        while f.tell() < size:
            line = f.readline(min(_FILE_SEGMENT + 1, size - f.tell()))
            if not line or f.tell() - record_start > _FILE_SEGMENT or b"\x00" in line:
                raise csv.Error
            yield line.decode("utf-8-sig")

    reader = csv.reader(lines(), delimiter=delimiter, strict=True)
    try:
        header = next(reader, [])
        if offset:
            _file_assert(f.tell() <= offset, _FILE_CHANGED)
            f.seek(offset)
        rows = [header] if header else []
        start = f.tell()
        while f.tell() - start < _FILE_SEGMENT and len(rows) < 101:
            record_start = f.tell()
            row = next(reader, None)
            if row is None:
                break
            rows.append(row)
        pos = f.tell()
        return dict(**_file_columns(rows, req), next=pos, more=pos < size, sheets=[], sheet=0)
    except (csv.Error, UnicodeError):
        result = _file_text(f, item, req, os.fstat(f.fileno()))
        result["text"] = "表格编码或记录格式异常，仅显示文本片段。\n\n" + result["text"]
        return result


def _file_image(data, ext, op):
    import io

    try:
        w, h = media_dimensions(data, ext)
        _file_assert(0 < w <= 8192 and 0 < h <= 8192 and w * h <= 16_000_000, _FILE_FORMAT)
        try:
            from PIL import Image
        except ImportError:
            _file_assert(op != "upload", "请在原电脑安装 Pillow 后再上传图片。")
            _file_assert(
                op != "thumb" or len(data) <= 96 * 1024, "此电脑未安装缩略图组件，请手动打开原图。"
            )
            return data, _FILE_MIMES[ext]
        fmt = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[ext]
        with Image.open(io.BytesIO(data), formats=[fmt]) as img:
            _file_assert(
                img.size == (w, h) and not getattr(img, "is_animated", False), _FILE_FORMAT
            )
            if op == "thumb":
                img.thumbnail((480, 480))
                rgb = img.convert("RGBA")
                canvas = Image.new("RGB", rgb.size, "white")
                canvas.paste(rgb, mask=rgb.getchannel("A"))
                for q in (85, 65, 40):
                    out = io.BytesIO()
                    canvas.save(out, format="JPEG", quality=q)
                    if out.tell() <= 96 * 1024:
                        return out.getvalue(), "image/jpeg"
                raise FileAccessError(_FILE_FORMAT)
            if op == "upload":
                img.load()
            else:
                img.verify()
        return data, _FILE_MIMES[ext]
    except FileAccessError:
        raise
    except Exception:
        raise FileAccessError(_FILE_FORMAT) from None


def _file_content(data, name, req):
    ext = Path(name).suffix.lower()
    op = req["op"]
    mime = _FILE_MIMES.get(ext, "text/plain")
    kind = _file_kind(name)
    if op == "thumb":
        _file_assert(kind == "image", _FILE_FORMAT)
    if kind == "image":
        data, mime = _file_image(data, ext, op)
    elif ext == ".pdf":
        _file_assert(data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:], _FILE_FORMAT)
    elif ext == ".xlsx":
        try:
            value = _file_xlsx(data, req)
        except Exception:
            raise FileAccessError(_FILE_FORMAT) from None
        if op == "preview":
            return value
    else:
        _file_assert(kind in ("text", "table", "log") and b"\0" not in data, _FILE_FORMAT)
        text = data.decode("utf-8-sig")
        _file_secret_guard(text)
        if op == "upload":
            _file_assert(
                not text.lstrip().startswith(("#!", "<html", "<!DOCTYPE html")), _FILE_FORMAT
            )
    if op == "upload":
        return {}
    return dict(data=base64.b64encode(data).decode("ascii"), mime=mime)


def _file_xlsx(data, req):
    """Bounded, value-only OOXML reader. Never evaluate formulas, follow
    relationships off-device, expand entities or extract files to disk."""
    import io
    import xml.etree.ElementTree as ET
    import zipfile

    _file_assert(data.startswith(b"PK\x03\x04"))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = archive.infolist()
        _file_assert(len(files) <= 256 and sum(z.file_size for z in files) <= 16 * 1024 * 1024)
        _file_assert(len({z.filename.casefold() for z in files}) == len(files))
        parts = {}
        for z in files:
            name = z.filename
            _file_assert(
                z.file_size <= MEDIA_BYTES
                and not z.flag_bits & 1
                and z.compress_type in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                and not name.startswith(("/", "\\"))
                and ".." not in Path(name).parts
                and "\\" not in name
                and not re.search(
                    r"(?i)(?:vbaProject|/activeX/|/embeddings/|/externalLinks/|\.bin$)", name
                )
            )
            if not name.lower().endswith((".xml", ".rels")):
                continue
            raw = archive.read(z)
            _file_assert(b"<!" not in raw and b"\x00" not in raw and raw.count(b"<") < 300000)
            _file_assert(
                not re.search(b"(?i)macroenabled|vbaproject|targetmode\\s*=\\s*['\"]external", raw)
            )
            parts[name] = raw.decode("utf-8-sig")

    def parse(name):
        return ET.fromstring(parts[name])

    def text(node):
        return "".join(el.text or "" for el in node.iterfind(".//{*}t"))

    _file_assert("spreadsheetml.sheet.main+xml" in parts["[Content_Types].xml"])
    rels = {
        x.get("Id"): x.get("Target", "")
        for x in parse("xl/_rels/workbook.xml.rels")
        if x.get("Type", "").endswith("/worksheet") and not x.get("TargetMode")
    }
    sheets = []
    for node in parse("xl/workbook.xml").iterfind("./{*}sheets/{*}sheet"):
        if node.get("state", "visible") != "visible":
            continue
        rel_id = node.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        target = rels.get(rel_id, "")
        _file_assert(re.fullmatch(r"(?:/?xl/)?worksheets/sheet\d+\.xml", target))
        _file_assert(len(node.get("name", "")) <= 128)
        sheets.append((node.get("name", ""), "xl/worksheets/" + target.rsplit("/", 1)[-1]))
    index = _file_number(req, "sheet")
    _file_assert(index < len(sheets) <= 64)
    offset = _file_number(req, "offset", 0, 1_048_576)
    shared = []
    if "xl/sharedStrings.xml" in parts:
        shared = [text(elem) for elem in parse("xl/sharedStrings.xml").findall("{*}si")]
    records = []
    more = False
    for idx, row in enumerate(parse(sheets[index][1]).iterfind("./{*}sheetData/{*}row")):
        if idx and idx <= offset:
            continue
        if len(records) >= 101:
            more = True
            break
        values = []
        for cell in row.iterfind("{*}c"):
            match = re.fullmatch(r"([A-Z]{1,3})[1-9]\d{0,6}", cell.get("r", ""))
            _file_assert(match)
            col = 0
            for c in match[1]:
                col = 26 * col + ord(c) - 64
            _file_assert(len(values) < col <= 16384)
            value = cell.findtext("{*}v", "")
            kind = cell.get("t")
            if kind == "s":
                _file_assert(value.isdecimal())
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = text(cell)
            elif kind == "b":
                value = "TRUE" if value == "1" else "FALSE"
            values.extend([""] * (col - len(values) - 1))
            values.append(value)
        records.append(values)
    return dict(
        **_file_columns(records, req),
        sheet=index,
        sheets=[s[0] for s in sheets],
        next=offset + max(len(records) - 1, 0),
        more=more,
    )


def file_entry_map(grant, paths, *, as_of=None):
    """Trusted local provenance only. Never accept paths directly over RPC."""
    _file_assert(len(paths) <= 64)
    view = _FileView(grant)
    result = {}
    for rel in paths:
        try:
            if not isinstance(rel, str) or not view.allowed(rel):
                continue
            if rel:
                parent, _, name = rel.rpartition("/")
                with view.folder(parent) as fd:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if as_of is not None and st.st_ctime_ns > as_of:
                    continue
                result[rel] = view.entry(rel, st)
            else:
                result[rel] = view.entry("")
        except (FileAccessError, OSError, ValueError):
            continue
    view.handles(list(result.values()))
    return result


def file_entry(grant, rel, *, as_of=None):
    try:
        entry = file_entry_map(grant, [rel], as_of=as_of).get(rel)
        _file_assert(entry)
        return entry
    except (OSError, ValueError, TypeError, AgentNoteError, sqlite3.Error):
        raise FileAccessError(_FILE_DENIED) from None


def file_reference_map(grant, refs):
    """Check versions in one bounded batch, omitting unavailable handles."""
    _file_assert(len(refs) <= 64)
    view = _FileView(grant)
    result = {}
    with mobile_db() as db:
        addresses = {}
        for ref in refs:
            handle = ref.get("id")
            if isinstance(handle, str) and re.fullmatch("[a-f0-9]{32}", handle):
                row = db.execute(
                    "SELECT path FROM file_handles WHERE epoch=? AND handle=? AND stamp>?",
                    (view.epoch, handle, int(time.time()) - 30 * 86400),
                ).fetchone()
                if row:
                    addresses[handle] = (row["path"], ref.get("version"))
    for handle, (path, version) in addresses.items():
        try:
            item = view.entry(path)
            if item["version"] == version and item["kind"] != "dir":
                result[handle] = item
        except (FileAccessError, OSError, ValueError):
            continue
    view.handles(list(result.values()))
    return {h: item for h, item in result.items() if item["id"] == h}


def file_check_reference(grant, id, version):
    try:
        item = file_reference_map(grant, [{"id": id, "version": version}]).get(id)
        _file_assert(item)
        return item["path"]
    except (OSError, ValueError, TypeError, AgentNoteError, sqlite3.Error):
        raise FileAccessError(_FILE_DENIED) from None


def file_rpc(grant, req):
    op = req.get("op") if isinstance(req, dict) else None
    ok = False
    name = ""
    try:
        view = _FileView(grant)
        if op in ("list", "search", "recent"):
            result = view.scan(req)
        elif op == "upload":
            result = view.upload_file(req)
        elif op == "audit":
            with mobile_db() as db:
                events = db.execute(
                    """SELECT op,stamp as time,ok,name,peer FROM file_audit
                                     WHERE epoch=? ORDER BY rowid DESC LIMIT 100""",
                    (grant["epoch"],),
                )
                result = dict(items=[dict(e) for e in events])
        elif op in ("preview", "thumb", "download", "stat"):
            item = view.checked(req)
            result = dict(item=view.handles([item])[0]) if op == "stat" else view.read(item, req)
        else:
            raise FileAccessError("此电脑不支持该文件操作。")
        _file_active(grant)
        name = result.get("item", {}).get("name", "")
        ok = True
        return result
    except FileAccessError:
        raise
    except (OSError, ValueError, TypeError, AgentNoteError, sqlite3.Error):
        raise FileAccessError(_FILE_DENIED) from None
    finally:
        try:
            file_audit(grant, op, ok, name)
        except (AgentNoteError, OSError, sqlite3.Error):
            if ok:
                raise FileAccessError("本机访问记录无法写入，请核对操作状态。") from None


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("已停止。若有正在进行的会话，请先在原 Codex 核对状态。")
    except AgentNoteError as exc:
        sys.exit(str(exc))
    except getpass.GetPassWarning:
        sys.exit("未获得隐藏输入终端，请在交互式终端运行。")
    except (
        ValueError,
        sqlite3.Error,
        TypeError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        http.client.HTTPException,
        EOFError,
    ) as exc:
        sys.exit(f"操作失败（{type(exc).__name__}）。检查文件权限、Codex、网络及 TLS 证书。")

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
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import warnings
from collections import deque
from contextlib import contextmanager
from pathlib import Path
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
    mobile_db,
    origin,
    permission_mode,
    profile_id,
    project_row,
    project_rows,
    read_owned,
    remember_turn,
    session_key,
    validate,
)
from agentnote_hook import (
    PRIVATE_VALUE,
    PROMPT_EVENTS,
    PROMPT_LIMIT,
    allowed,
    content_policy,
    deliver,
    desktop_policy,
    event_id,
    post,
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
        code == 200
        and isinstance(version, str)
        and re.fullmatch(r"0\.(?:2|[3-7]\.(?:0|[1-9][0-9]{0,5}))", version),
        f"需要兼容的 AgentNote 服务（0.2 至 0.7.x），HTTP {code}。",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if pair:
            require(
                version.startswith(("0.4.", "0.5.", "0.6.", "0.7.")),
                "配对需要 0.4.x 至 0.7.x 服务。",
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
            for table in ("prompt_grants", "history_grants", "tracking", "desktop_runs"):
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
    events = PROMPT_EVENTS if optional else tuple(EVENTS.values())
    extra_backup = CODEX / "agentnote-prompts.backup.json"
    path = extra_backup if optional else BACKUP
    fd = os.open(CODEX / ".agentnote-hooks.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raw = read(HOOKS)
        backup = read(path)
        if not optional and read(extra_backup) is not None:
            if action == "install" and all(group(e) in parse(raw)["hooks"][e] for e in events):
                print("原有两条 Hook 已安装。")
                return
            raise AgentNoteError("请先执行 hooks prompts-rollback 还原附加 Hook。")
        if action in ("rollback", "prompts-rollback"):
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
                    digest(raw) == saved["after"], "hooks.json 后续有修改，保留备份，请手动合并。"
                )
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
        if optional:
            require(
                any(
                    isinstance(h, dict) and h.get("command") == group("Stop")["hooks"][0]["command"]
                    for g in entries["Stop"]
                    if isinstance(g, dict) and isinstance(g.get("hooks"), list)
                    for h in g.get("hooks", [])
                ),
                "请先安装原有 Stop 和 PermissionRequest 两条 Hook。",
            )
        for event in events:
            require(isinstance(entries.setdefault(event, []), list), "原有事件组结构异常。")
        if backup is not None:
            require(
                json.loads(backup)["after"] == digest(raw)
                and all(group(e) in entries[e] for e in events),
                "有未还原的备份或已有改动，请核对 hooks.json 和对应备份。",
            )
            print("已安装", "、".join(events))
            return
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


def project_list(db, profile):
    for row in project_rows(db, profile):
        mode = "仅全文"
        if row["reply"]:
            mode = "继承电脑权限" if permission_mode(row) == "inherit" else "只读追问"
        if row["steer"]:
            mode += "，可追加"
        mode += "，电脑提示词已授权" if row["epoch"] else "，电脑提示词关闭"
        mode += "，可按需查找历史" if row["history_epoch"] else "，历史同步关闭"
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
            configuration() == cfg and project_row(db, profile_id(cfg), row["cwd"]) == row,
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
            configuration() == cfg and project_row(db, profile, row["cwd"]) == row,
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


def mobile_project(args):
    cfg = configuration()
    profile = profile_id(cfg)
    cwd = str(Path.cwd().resolve(strict=True))
    with mobile_db(create=True) as db:
        if args.operation == "list":
            return project_list(db, profile)
        old = project_row(db, profile, cwd)
        if args.operation == "disable":
            db.execute("DELETE FROM projects WHERE profile=? AND cwd=?", (profile, cwd))
            print("已关闭此目录的授权。已开始的任务请在原 Codex 检查。")
            return
    if args.operation == "prompts":
        return prompt_permission(cfg, old, args.mode == "on")
    if args.operation == "history":
        return history_permission(cfg, old, args.mode == "on")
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
            require_private_terminal()
            if input(f"在本机显示「{old['project']}」验证码？输入 SHOW  ") == "SHOW":
                print(old["project_key"])
            return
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
        if old["epoch"]:
            print("将同时关闭本机提示词同步，如需继续，请重新运行 mobile prompts on。")
        if old["history_epoch"]:
            print("将同时关闭历史同步，如需继续，请重新运行 mobile history on。")
    if not (args.operation == "permissions" and not inherit):
        confirm = "INHERIT" if inherit else "ENABLE"
        if input(f"确认授权请输入 {confirm}  ") != confirm:
            print("已取消，未修改授权。")
            return
    require(configuration() == cfg, "发送端配置已变化，请重新核对。")
    scope = uuid4().hex
    with mobile_db() as db:
        db.execute("BEGIN IMMEDIATE")
        require(project_row(db, profile, cwd) == old, "授权已变化，请核对后重试。")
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


def verify_permission(row, job, mode, running_id):
    """A phone can acknowledge an existing grant, never create or widen one."""
    local = permission_mode(row)
    require(
        job.get("permission_mode", "readonly") == local,
        "项目权限已更改，请在电脑发起新一轮，再从最新回复继续。",
    )
    proof = job.get("proof")
    if local == "readonly":
        require(proof is None, "只读项目不接受继承请求。")
        return
    require(
        job.get("running_id") == running_id
        and (mode == "steer") == bool(running_id)
        and isinstance(proof, str)
        and re.fullmatch("[0-9a-f]{64}", proof)
        and re.fullmatch(r"anp_[a-zA-Z0-9_-]{24}", row["project_key"]),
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
    data = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    signature = hmac.new(row["project_key"].encode(), data, hashlib.sha256).hexdigest()
    require(hmac.compare_digest(proof, signature), "手机验证失败，未向 Codex 提交本轮请求。")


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
    return row


def receipt(cfg, job, status, **kw):
    response = post(cfg, dict(action="receipt", id=job["id"], status=status, **kw))
    require(response.get("ok") is True, "未确认消息回执。")


def check_before_submit(cfg, job, row):
    # Attaching to the daemon can take several round trips. Recheck remote
    # revocation first, then the local grant immediately before submission.
    require(
        content_policy(cfg, row, job_id=job["id"])[1],
        "追问已失效，请检查项目设置和设备授权。",
    )
    require(
        bindings(cfg, session=row["session"]).get(row["session"]) == row and configuration() == cfg,
        "会话或设备已变化。",
    )


def report_failure(cfg, job, exc):
    reason = (
        str(exc)
        if isinstance(exc, AgentNoteError) and "/" not in str(exc)
        else "未确认结果，请先在原 Codex 核对，不要重复提交。"
    )
    print(reason, file=sys.stderr)
    if isinstance(job, dict) and valid_job_id(job):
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


class LocalCodex:
    """One WebSocket JSON-RPC peer on the existing Unix control socket."""

    def __init__(self, conn, thread):
        self.conn = conn
        self.thread = thread
        self.index = 0
        self.events = deque(maxlen=64)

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
            return obj
        elif obj.get("method") in ("item/completed", "turn/completed"):
            params = obj["params"]
            if params.get("threadId") == self.thread:
                if obj["method"] == "turn/completed":
                    self.events.append(("turn", params["turn"]["id"], params["turn"]["status"]))
                else:
                    item = params["item"]
                    if item.get("type") == "agentMessage" and item.get("phase") in (
                        "final_answer",
                        None,
                    ):
                        self.events.append(("message", params["turnId"], item["text"]))
        return obj

    def call(self, method, **params):
        self.index += 1
        self.write(dict(id=self.index, method=method, params=params))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            response = self.read(deadline)
            if response is None:
                break
            if response.get("id") == self.index and "method" not in response:
                require("result" in response, "Codex 未接受请求，请在原终端核对会话与版本。")
                return response["result"]
        raise AgentNoteError("未确认 Codex 响应，请在原终端核对。")

    def check_thread(self, thread, row):
        require(
            thread["id"] == self.thread
            and thread["status"]["type"] == "idle"
            and not thread.get("ephemeral")
            and not thread.get("parentThreadId")
            and not thread.get("forkedFromId")
            and str(Path(thread["cwd"]).resolve(strict=True)) == row["cwd"],
            "只支持本机 daemon 中空闲的原会话。请核对目录、会话和当前任务。",
        )

    def initialize(self):
        self.call(
            "initialize", clientInfo=dict(name="agentnote", title="AgentNote", version="0.7.3")
        )
        self.write({"method": "initialized"})

    def attach(self, row):
        self.initialize()
        self.check_thread(self.call("thread/read", threadId=self.thread)["thread"], row)
        # Do not silently reload an unloaded conversation or downgrade the user's live settings.
        response = self.call("thread/resume", threadId=self.thread, excludeTurns=True)
        self.check_thread(response["thread"], row)
        if permission_mode(row) == "readonly":
            sandbox = response["sandbox"]
            require(
                sandbox["type"] == "readOnly"
                and sandbox.get("networkAccess", False) is False
                and response.get("approvalsReviewer") == "user",
                "项目为只读。请使用禁用沙箱网络、人工审批的只读会话，或在电脑为该目录授权继承。",
            )
        latest = self.call(
            "thread/turns/list",
            threadId=self.thread,
            itemsView="notLoaded",
            limit=1,
            sortDirection="desc",
        )["data"]
        require(
            latest and latest[0]["id"] == row["turn"] and latest[0]["status"] == "completed",
            "当前回合已变化，请只从最新的已完成回复继续。",
        )

    def submit(self, row, job, turn=None):
        params = dict(
            threadId=self.thread,
            input=[dict(type="text", text=job["text"])],
            clientUserMessageId=job["id"],
        )
        if turn:
            result = self.call("turn/steer", expectedTurnId=turn, **params)
            require(result["turnId"] == turn, "未确认追加到当前回合。")
            return
        # Overrides can persist beyond one turn. In inherit mode send only the
        # text and identifiers; Codex applies its live policy and reviewer.
        if permission_mode(row) == "readonly":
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
                        raise TurnEnded("Codex 回合已中断或失败，请在原终端核对。")
                    if isinstance(answer, str) and answer.strip():
                        return answer
                    return self.final_text(turn)
            now = time.monotonic()
            if now >= beat or (recovering and now >= check):
                verify_tracking(cfg, row)
                latest, state = self.snapshot(row)
                if latest["id"] != turn:
                    raise TurnEnded("原会话已进入新回合，已停止跟踪。")
                if latest["status"] == "completed":
                    return self.final_text(turn)
                if latest["status"] in ("failed", "interrupted"):
                    raise TurnEnded("Codex 回合已中断或失败，请在原终端核对。")
                require(state, "暂未确认回合运行状态。")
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


HEARTBEAT = 60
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


def task_ref(row, mid, kind, state=None):
    task = dict(kind=kind, id=mid, session=row["session"], project=row["project"])
    if state:
        task["state"] = state
    return task


def heartbeat(cfg, tasks, *, probe=False):
    # Backwards-compatible while upgrading the service. No paths, thread IDs,
    # model output, local grant keys or prompts are part of this protocol.
    data = dict(action="heartbeat", source=cfg[2], tasks=tasks)
    if probe:
        data["probe"] = True
    code, result = api(cfg[0], "/api/messages", cfg[1], data)
    if code == 422 and not probe:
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


def run_job(cfg, job, expected):
    row = validate_job(cfg, job, "reply", expected)
    with daemon() as conn:
        agent = LocalCodex(conn, row["thread"])
        agent.attach(row)
        check_before_submit(cfg, job, row)
        # The recovery marker precedes the only start attempt. A lost ACK
        # can only trigger a read by exact clientUserMessageId, never replay.
        with mobile_db() as db:
            db.execute("INSERT INTO tracking VALUES(?,?,?)", (job["id"], row["scope"], row["mid"]))
        turn = agent.submit(row, job)
        track_turn(job, turn)
        receipt(cfg, job, "running", steerable=bool(row["steer"]))
        text = agent.wait(cfg, row, job, turn)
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
    if jid not in probe["active"] and jid not in probe.get("received", []):
        # The final POST may have committed just before the connection died.
        result = probe.get("result_ids", {}).get(jid)
        if turn and result == stop_id(cfg, row["thread"], turn):
            verify_tracking(cfg, row)
            remember_turn(row, result, row["thread"], turn, replyable=True)
        release_tracking(jid)
        return
    with daemon() as conn:
        agent = LocalCodex(conn, row["thread"])
        agent.initialize()
        latest, _ = agent.snapshot(row)
        if not turn:
            # Only an exact local request ID can close the submission/ACK gap.
            # Never infer ownership from prompt contents or timestamps.
            candidate = agent.latest_turn("summary")
            require(
                candidate["id"] == latest["id"]
                and any(
                    item.get("type") == "userMessage" and item.get("clientId") == jid
                    for item in candidate["items"]
                ),
                "尚未确认原追问，未重复提交。",
            )
            turn = latest["id"]
            track_turn(job, turn)
        if latest["id"] != turn:
            raise TurnEnded("原会话已进入新回合，无法继续同步旧回合。")
        if jid in probe.get("received", []):
            receipt(cfg, job, "running", steerable=bool(row["steer"]))
        text = agent.wait(cfg, row, job, turn, recovering=True)
    finish_tracked(cfg, row, job, turn, text)


def observe_desktop(cfg):
    """Only observe exact desktop turns reported by a local Hook."""
    with mobile_db() as db:
        if db is None:
            return
        rows = db.execute(
            """SELECT d.*,p.cwd,p.project FROM desktop_runs d JOIN projects p USING(scope)
               WHERE p.profile=? AND d.started>? ORDER BY d.started DESC""",
            (profile_id(cfg), int(time.time()) - 30 * 86400),
        ).fetchall()
    if not rows:
        return
    tasks = []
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
            if latest["id"] != row["turn"] or latest["status"] in (
                "completed",
                "failed",
                "interrupted",
            ):
                # An asynchronous submit hook can arrive before the turn is visible.
                if time.time() - row["started"] > HEARTBEAT:
                    with mobile_db() as db:
                        db.execute(
                            "DELETE FROM desktop_runs WHERE session=? AND turn=?",
                            (row["session"], row["turn"]),
                        )
            elif state:
                current = grant(cfg, row["cwd"])
                if current and current["scope"] == row["scope"]:
                    tasks.append(task_ref(row, row["mid"], "desktop", state))
    # Even escaped, full-length project labels fit the existing HTTPS gateway.
    for i in range(0, len(tasks), 40):
        require(configuration() == cfg, "配置已变化。")
        heartbeat(cfg, tasks[i : i + 40])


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


def saved_threads(agent, row):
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
                yield session_key(row["scope"], info["id"]), info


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


def saved_thread(agent, row, wanted):
    thread = next((info["id"] for key, info in saved_threads(agent, row) if key == wanted), None)
    if not thread:
        raise HistoryError("not_found")
    with history_step("read"):
        info = agent.call("thread/read", threadId=thread, includeTurns=False)["thread"]
    if not original_thread(info, row) or info["id"] != thread:
        raise HistoryError("changed")
    return info


def first_input_matches(items, rid):
    # A later userMessage can represent a steer. Never match on that alone.
    first = next((item for item in items if item.get("type") == "userMessage"), {})
    return first.get("clientId") in (None, rid)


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


def saved_turns(agent, cfg, row, job):
    limit = job.get("limit", 10)
    start, end = job.get("from_ts"), job.get("to_ts")
    require(
        type(limit) is int
        and limit in (10, 30, 100, 0)
        and all(t is None or type(t) is int and t >= 0 for t in (start, end))
        and (start is None or end is None or start < end),
        "历史范围无效。",
    )
    thread = saved_thread(agent, row, job.get("session"))["id"]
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


def recovery_turn(agent, tid, view):
    with history_step("turns"):
        turn = agent.latest_turn(view)
    if turn["id"] != tid:
        raise HistoryError("newer_turn")
    if turn["status"] == "inProgress":
        raise HistoryError("not_ready")
    if turn["status"] != "completed":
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


class HistoryUpload:
    """One phone request. Recheck the original grants before every upload."""

    def __init__(self, cfg, row, job):
        self.cfg, self.row, self.job = cfg, row, job
        self.budget = 12
        self.tick = time.monotonic()
        self.check_at = 0

    def check(self):
        if time.monotonic() >= self.check_at:
            with history_step("policy"):
                policy = desktop_policy(self.cfg, self.row)
            if not (
                policy.get("sync") is True
                and (self.job["kind"] != "recover" or allowed(self.row, policy)[1])
                and (
                    self.job.get("prompts") is not True
                    or (
                        self.row["epoch"]
                        and policy.get("supports_prompts") is True
                        and policy.get("prompt_sync") is True
                    )
                )
            ):
                raise HistoryError("access")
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

    def recover(self, agent):
        cfg, row, job = self.cfg, self.row, self.job
        old, run = recovery_run(cfg, row, job)
        rid = job["recover_id"]
        info = saved_thread(agent, row, old["session"])
        if info["id"] != old["thread"]:
            raise HistoryError("mismatch")
        agent.thread = old["thread"]
        # A summary of just one turn avoids earlier images, logs and file contents.
        turn = recovery_turn(agent, run["turn"], "summary")
        if (info.get("status") or {}).get("type") == "active":
            raise HistoryError("not_ready")
        if not first_input_matches(turn["items"], rid):
            raise HistoryError("mismatch")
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
        with history_step("daemon"), daemon(history=True) as conn:
            agent = LocalCodex(conn, None)
            agent.initialize()
            self.check_at = 0
            if self.job["kind"] == "recover":
                with history_step("turns"):
                    return self.recover(agent)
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
                    self.batches("turns", saved_turns(agent, self.cfg, self.row, self.job))
        self.send("history_finish", status="completed")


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
        rows = {row["project"]: row for row in project_rows(db, profile, history=True)}
        receipts = db.execute(
            """SELECT a.*,p.project,b.thread FROM recovery_receipts a
               JOIN projects p USING(scope) JOIN bindings b USING(scope,session)
               WHERE p.profile=? AND p.reply=1 LIMIT 8""",
            (profile,),
        ).fetchall()
    require(configuration() == cfg, "配置已变化，请核对后重启桥接。")
    for task in receipts:
        resolve_receipt(cfg, task)
    # An off-on cycle, even entirely between polls, invalidates requests from
    # the previous grant. Never advertise the local grant or key itself.
    projects = [
        dict(
            project=label,
            prompts=bool(row["epoch"]),
            generation=digest((row["history_epoch"] + (row["epoch"] or "")).encode())[:32],
        )
        for label, row in rows.items()
    ]
    job = post(cfg, dict(action="history_claim", source=cfg[2], projects=projects))["job"]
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
            and job.get("kind") in ("discover", "sync", "recover")
            and type(job.get("prompts", False)) is bool,
            "未授权该历史请求。",
        )
        with keep_alive(cfg[0]):
            HistoryUpload(cfg, row, job).run()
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


def observe_worker(cfg, watch):
    while bridge_continue(watch):
        try:
            if cfg != configuration():
                return
            observe_desktop(cfg)
        except BRIDGE_ERRORS:
            print("暂时无法确认电脑任务状态，将稍后重试。", file=sys.stderr)
        time.sleep(HEARTBEAT)


def handle_task(cfg, job, row, recovery):
    try:
        if recovery:
            recover_job(cfg, job, row)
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


class BridgeWorkers:
    """A single claim loop owns all slots. Sessions never share a Codex socket."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.workers = {}
        self.retry_at = {}

    def _work(self, job, row, recovery):
        try:
            handle_task(self.cfg, job, row, recovery)
        except Exception:
            # Never log untrusted response bodies or remote error details.
            print("任务回执暂不可用，请核对电脑端和云端连接。", file=sys.stderr)

    def poll(self, once=False):
        self.workers = {key: t for key, t in self.workers.items() if t.is_alive()}
        if len(self.workers) >= MAX_PARALLEL:
            return False
        # A final answer may already be visible on the phone while the local
        # receipt is being reconciled. Leave its next question queued.
        with mobile_db() as db:
            blocked = (
                {r[0] for r in db.execute("SELECT session FROM recovery_receipts")} if db else set()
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
                if r["session"] not in self.workers and self.retry_at.get(r["session"], 0) <= now
            ),
            None,
        )
        recovery = job is not None
        if not recovery:
            available = [s for s in current if s not in self.workers and s not in blocked]
            if not available:
                return False
            job = post(self.cfg, dict(action="claim", sessions=available))["job"]
            if job is None:
                return False
            require(
                isinstance(job, dict) and job.get("session") in available and valid_job_id(job),
                "无效的任务领取回执。",
            )
        key = job["session"]
        # A long-running turn may leave the latest 100 eligible sessions while
        # it is active. Recover its exact binding without widening new claims.
        row = current.get(key)
        if recovery and row is None:
            row = bindings(self.cfg, session=key).get(key)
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
            code == 200
            and str(data.get("version", "")).startswith(("0.4.", "0.5.", "0.6.", "0.7.")),
            "请检查云端版本与 HTTPS。",
        )
        with mobile_db() as db:
            history_count = len(list(project_rows(db, profile_id(cfg), history=True))) if db else 0
        require(not history_count or data["version"].startswith("0.7."), "历史同步需要 v0.7 云端。")
        code, _ = api(cfg[0], "/api/questions/" + str(uuid4()), cfg[1])
        require(code == 404, f"发送端权限检查失败，HTTP {code}。")
        print("已连接 Codex daemon 和 AgentNote 服务，发送端鉴权通过。")
        print(
            f"本机已绑定会话数 {len(bindings(cfg))}，历史项目数 {history_count}。未领取消息或启动模型。"
        )
        return data["version"]
    lock = config_file().with_name("bridge.lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        watch = bridge_watch(fp, background)
        print("手机会话桥接已启动。等待已授权目录的手机请求，按 Ctrl+C 停止。", flush=True)
        workers = BridgeWorkers(cfg)
        if not once:
            for worker in (history_worker, observe_worker):
                threading.Thread(target=worker, args=(cfg, watch), daemon=True).start()
        while bridge_continue(watch):
            require(cfg == configuration(), "配置已变化，请核对后重启桥接。")
            try:
                claimed = workers.poll(once=once)
                if once and not claimed:
                    history_once(cfg)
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


def check_start():
    try:
        return bridge(check=True)
    except DaemonOffline:
        print("正在启动本机 Codex daemon…", flush=True)
    subprocess.run(
        ["codex", "app-server", "daemon", "start"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    # Another terminal may have started it concurrently. Check the socket and
    # complete the real handshake, regardless of the CLI's exit status.
    for _ in range(25):
        try:
            return bridge(check=True)
        except DaemonOffline:
            time.sleep(0.2)
    raise AgentNoteError("未能启动 Codex daemon，请检查 codex app-server daemon version。")


def bridge_files():
    paths = ("manage.py", "agentnote_common.py", "agentnote_hook.py")
    return tuple((s.st_dev, s.st_ino, s.st_mtime_ns) for s in ((HERE / p).stat() for p in paths))


def bridge_host():
    # A shared home directory does not mean the Unix daemon is on this node.
    return digest(os.fsencode(os.uname().nodename) + b"\0" + os.fsencode(CODEX.resolve()))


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
    fp.write(encode(dict(host=bridge_host(), ticket=ticket, recover=True)))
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
            require(
                state["host"] == bridge_host(),
                "其他节点或 CODEX_HOME 的桥接正在运行，请先在原终端核对。",
            )
            return state
    return None


def bridge_control(stop=False):
    state = bridge_state()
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
        print("后台桥接正在运行。")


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
            state.get("recover") is True,
            "旧版后台桥接仍在运行，请先执行 agentnote-client bridge --stop，退出后再启动。",
        )
    else:
        require(
            state.get("recover") is True,
            "旧版前台桥接仍在运行，请先在原终端按 Ctrl+C 停止，再重新启动。",
        )
    return True


def ensure_bridge():
    if current_bridge():
        print("已复用正在运行的桥接。")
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
    deadline = time.monotonic() + 32
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if current_bridge():
            print("后台桥接已启动。停止请用 agentnote-client bridge --stop。")
            return
        if child.poll() is not None:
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


def start_hooks(prompts):
    # Registration is not proof of trust. Preserve existing Codex choices and
    # point to the appropriate installer only when the expected command is absent.
    try:
        entries = parse(read(HOOKS))["hooks"]
    except (AgentNoteError, OSError, ValueError):
        print("无法检查 hooks.json，请在 Codex /hooks 确认同步命令和信任状态。")
        return

    def installed(event):
        if not isinstance(entries.get(event), list):
            return False
        expected = group(event)["hooks"][0]["command"]
        return any(
            isinstance(h, dict) and h.get("command") == expected
            for item in entries[event]
            if isinstance(item, dict) and isinstance(item.get("hooks"), list)
            for h in item["hooks"]
        )

    cmd = shlex.join([sys.executable, "-IB", str(HERE / "manage.py"), "hooks"])
    if not installed("Stop"):
        print(f"未检测到此客户端的 Stop，自动同步回答需要安装并信任 Hook。可运行 {cmd} install")
    if prompts and not all(installed(e) for e in PROMPT_EVENTS):
        print(f"同步电脑输入需要附加 Hook，请在安装 Stop 后运行 {cmd} prompts")
    print("请在 Codex /hooks 核对并信任所需命令。")


def start():
    require_private_terminal()
    cfg = configuration()
    cwd = Path.cwd().resolve(strict=True)
    profile = profile_id(cfg)
    with mobile_db() as db:
        old = project_row(db, profile, str(cwd)) if db is not None else None
        name = old["project"] if old else project_name(cwd, db, profile)
    print(f"当前项目「{name}」 · 仅限 {str(cwd)!r} · 同步至 {cfg[0]}。")
    start_hooks(old is None or bool(old["epoch"]))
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
        version = check_start()
        if old is None:
            require(version.startswith("0.7."), "按需读取历史需要 v0.7 云端。")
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
        "action", choices=["install", "rollback", "prompts", "prompts-rollback"]
    )
    commands.add_parser("test").add_argument("kind", choices=list(EVENTS))
    mobile = commands.add_parser("mobile", help="当前目录的手机同步授权")
    operation = mobile.add_subparsers(dest="operation", required=True)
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
    operation.add_parser("key", help="查看当前项目的手机验证码")
    operation.add_parser("disable")
    operation.add_parser("list")
    options = commands.add_parser(
        "bridge", help="运行手机会话桥接进程"
    ).add_mutually_exclusive_group()
    options.add_argument("--once", action="store_true", help="最多处理一次领取请求后退出")
    options.add_argument("--check", action="store_true", help="检查 daemon、服务与配置，不领取消息")
    options.add_argument("--status", action="store_true", help="检查本机桥接运行状态")
    options.add_argument("--stop", action="store_true", help="请求本机后台桥接退出")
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
        print("仅核对本机文件，信任和启用状态请在 /hooks 查看。")
    else:
        event = EVENTS[args.kind]
        state = deliver({"hook_event_name": event, "tool_name": "Bash"}, event, testing=True)
        print("模拟事件", event, "delivery =", state)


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

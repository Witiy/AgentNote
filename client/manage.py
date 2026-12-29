"""Configure AgentNote for Codex CLI. Run with your private virtual environment."""

import argparse
import base64
import fcntl
import getpass
import hashlib
import http.client
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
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
    mobile_db,
    origin,
    profile_id,
    read_owned,
    session_key,
    validate,
)
from agentnote_hook import content_policy, deliver, post, send_turn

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
        and re.fullmatch(r"0\.(?:2|[34]\.(?:0|[1-9][0-9]{0,5}))", version),
        f"需要兼容的 AgentNote 服务（0.2、0.3.x 或 0.4.x），HTTP {code}。",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if pair:
            require(version.startswith("0.4."), "配对需要 0.4.x 服务。")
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
        validate(cfg)
    except ValueError:
        raise AgentNoteError("检查设备简称及 an_agent_ 开头的发送端令牌。") from None
    # A new random question id should be authenticated but absent.
    code, _ = api(url, "/api/questions/" + str(uuid4()), token)
    require(code == 404, f"发送端检查失败，HTTP {code}。请检查令牌和出口 IP。")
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
    return {"hooks": [{"type": "command", "command": cmd, "async": True, "timeout": 7}]}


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
    fd = os.open(CODEX / ".agentnote-hooks.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raw = read(HOOKS)
        backup = read(BACKUP)
        if action == "rollback":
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
            BACKUP.unlink()
            print("已恢复升级前的 Hook 文件。请重启 Codex CLI。")
            return

        configuration()
        obj = parse(raw)
        entries = obj["hooks"]
        if backup is not None:
            require(
                json.loads(backup)["after"] == digest(raw)
                and all(group(e) in entries[e] for e in EVENTS.values()),
                "有未还原的备份或已有改动，请核对后执行 hooks rollback。",
            )
            print("两条 Hook 已安装。")
            return
        for event in EVENTS.values():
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
        atomic(BACKUP, encode(info))
        require(read(HOOKS) == raw, "hooks.json 已变化，未写入。")
        atomic(HOOKS, after)
        print("已保留原配置，备份路径", BACKUP)
        print("请重启 Codex CLI，在 /hooks 中核对并信任两条 agentnote_hook.py 命令。")


def mobile_project(args):
    cfg = configuration()
    profile = profile_id(cfg)
    cwd = str(Path.cwd().resolve(strict=True))
    if args.operation == "enable":
        name = args.project.strip()
        require(
            1 <= len(name) <= 60 and name.isprintable() and "/" not in name and chr(92) not in name,
            "请输入 1 到 60 字的公开项目简称，勿填写路径。",
        )
        require(not args.steer or args.reply, "--steer 须与 --reply 一起使用。")
        print(f"将把 {cwd} 下启动的 Codex 最终回复同步至 {cfg[0]}。")
        print(f"仅精确匹配当前目录。项目简称为 {name}。有权访问该收件箱的人可查看同步内容。")
        if args.reply:
            print("允许收件箱向绑定的本机只读会话提交输入。可能产生模型费用。")
            print("请确保文件、外部工具权限、已安装的 Hook 和 MCP 均适合此用途。")
        if args.steer:
            print("允许向手机发起的进行中轮次追加输入。")
        if input("确认授权并重置此目录的旧会话绑定？输入 ENABLE  ") != "ENABLE":
            return
    with mobile_db(create=True) as db:
        if args.operation == "list":
            for row in db.execute(
                "SELECT * FROM projects WHERE profile=? ORDER BY project", (profile,)
            ):
                mode = "全文和追问" if row["reply"] else "仅全文"
                if row["steer"]:
                    mode += "，可追加"
                print(row["project"], mode, row["cwd"])
            return
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM projects WHERE profile=? AND cwd=?", (profile, cwd))
        if args.operation == "disable":
            print("已关闭此目录的授权。已开始的任务请在原 Codex 检查。")
            return
        require(
            not db.execute(
                "SELECT 1 FROM projects WHERE profile=? AND project=?", (profile, name)
            ).fetchone(),
            "当前设备上已有同名项目。",
        )
        db.execute(
            "INSERT INTO projects VALUES(?,?,?,?,?,?)",
            (uuid4().hex, profile, cwd, name, args.reply, args.steer),
        )
        print("已授权。请检查 /hooks 中的 Stop，从此目录开始新一轮对话。")
        if args.reply:
            print("在另一终端运行 manage.py bridge，原 Codex 请使用只读沙箱和本机 daemon。")


def valid_job_id(job):
    key = job.get("id")
    return canonical_id(key) and UUID(key).version == 4


def validate_job(cfg, job, mode, expected):
    """The remote peer can send text only. Never use a thread ID or cwd from a request."""
    row = bindings(cfg).get(job.get("session"))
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
    require(content_policy(cfg, row)[1], "项目当前未允许手机追问。")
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
    except AgentNoteError:
        raise
    except (OSError, RuntimeError):
        raise AgentNoteError(
            "无法读取 Codex 控制入口或套接字，请确认两个终端在同一节点、同一账户且 daemon 正在运行。"
        ) from None


@contextmanager
def daemon():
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
            max_size=8 * 1024 * 1024,
        )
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
        # Never approve operations, answer elicitation requests or touch another thread.
        if "method" in obj and "id" in obj:
            self.write({"id": obj["id"], "error": {"code": -32601, "message": "Not supported"}})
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
            "initialize", clientInfo=dict(name="agentnote", title="AgentNote", version="0.4.1")
        )
        self.write({"method": "initialized"})

    def attach(self, row):
        self.initialize()
        self.check_thread(self.call("thread/read", threadId=self.thread)["thread"], row)
        # Do not silently reload an unloaded conversation or downgrade the user's live settings.
        response = self.call("thread/resume", threadId=self.thread, excludeTurns=True)
        self.check_thread(response["thread"], row)
        sandbox = response["sandbox"]
        require(
            sandbox["type"] == "readOnly"
            and not sandbox.get("networkAccess")
            and response.get("approvalsReviewer", "user") == "user",
            "请先在本机为此会话启用只读沙箱、关闭网络访问并保留人工审批。",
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

    def submit(self, job, turn=None):
        params = dict(
            threadId=self.thread,
            input=[dict(type="text", text=job["text"])],
            clientUserMessageId=job["id"],
        )
        if turn:
            result = self.call("turn/steer", expectedTurnId=turn, **params)
            require(result["turnId"] == turn, "未确认追加到当前回合。")
            return
        result = self.call(
            "turn/start", sandboxPolicy=dict(type="readOnly", networkAccess=False), **params
        )
        tid = result["turn"]["id"]
        require(canonical_id(tid), "Codex 返回的回合编号无法验证。")
        return tid

    def wait(self, cfg, row, job, turn):
        deadline = time.monotonic() + 600
        check = time.monotonic() + 4
        answer = None
        while time.monotonic() < deadline:
            while self.events:
                kind, tid, data = self.events.popleft()
                if tid != turn:
                    continue
                if kind == "message":
                    answer = data
                else:
                    require(
                        data == "completed" and isinstance(answer, str) and answer.strip(),
                        "Codex 未正常结束或没有返回可同步的正文。",
                    )
                    return answer
            if time.monotonic() >= check:
                if row["steer"]:
                    self.try_steer(cfg, row, job, turn)
                check = time.monotonic() + 4
            self.read(min(deadline, check))
        raise AgentNoteError("等待超过 10 分钟，请在原终端查看，任务可能仍在执行。")

    def try_steer(self, cfg, row, parent, turn):
        try:
            job = post(
                cfg, dict(action="claim", sessions=[row["session"]], running_id=parent["id"])
            )["job"]
            if job is None:
                return
            try:
                validate_job(cfg, job, "steer", row)
                self.submit(job, turn)
            except Exception as exc:
                report_failure(cfg, job, exc)
            else:
                receipt(cfg, job, "completed")
        except (AgentNoteError, OSError, http.client.HTTPException, ValueError, KeyError):
            print("未能确认追加状态。请在原终端核对。", file=sys.stderr)


def run_job(cfg, job, expected):
    row = validate_job(cfg, job, "reply", expected)
    with daemon() as conn:
        agent = LocalCodex(conn, row["thread"])
        agent.attach(row)
        require(
            bindings(cfg).get(row["session"]) == row and configuration() == cfg,
            "会话或设备已变化。",
        )
        turn = agent.submit(job)
        with mobile_db() as db:
            db.execute("UPDATE runs SET turn=? WHERE id=?", (turn, job["id"]))
        receipt(cfg, job, "running", steerable=bool(row["steer"]))
        text = agent.wait(cfg, row, job, turn)
    require(
        bindings(cfg).get(row["session"]) == row and configuration() == cfg,
        "会话已变化，未上传本轮回答。",
    )
    send_turn(cfg, row, row["thread"], turn, str(uuid4()), text, job["id"])


def bridge_once(cfg):
    current = bindings(cfg)
    if not current:
        return
    job = post(cfg, dict(action="claim", sessions=list(current)))["job"]
    if job is None:
        return
    try:
        run_job(cfg, job, current.get(job.get("session")))
    except Exception as exc:
        report_failure(cfg, job, exc)


def bridge(once=False, check=False):
    cfg = configuration()
    # Never take pending work before checking that this account can reach the daemon.
    with daemon() as conn:
        LocalCodex(conn, None).initialize()
    if check:
        code, data = api(cfg[0], "/api/version")
        require(
            code == 200 and str(data.get("version", "")).startswith("0.4."),
            "请检查云端版本与 HTTPS。",
        )
        code, _ = api(cfg[0], "/api/questions/" + str(uuid4()), cfg[1])
        require(code == 404, f"发送端权限检查失败，HTTP {code}。")
        print("已连接 Codex daemon 和 AgentNote 服务，发送端鉴权通过。")
        print(f"本机已绑定会话数 {len(bindings(cfg))}。未领取消息或启动模型。")
        return
    lock = config_file().with_name("bridge.lock")
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600), "r+b") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("手机会话桥接已启动。等待已授权目录的回合结束事件，按 Ctrl+C 停止。", flush=True)
        while True:
            require(cfg == configuration(), "配置已变化，请核对后重启桥接。")
            try:
                bridge_once(cfg)
            except (AgentNoteError, OSError, http.client.HTTPException, ValueError, KeyError):
                if once:
                    raise
                print("领取或回报失败，请检查服务与设备授权。未自动重放操作。", file=sys.stderr)
            if once:
                return
            time.sleep(4)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="AgentNote 发送端")
    commands = parser.add_subparsers(dest="command", required=True)
    for cmd in ("configure", "pair", "register", "status"):
        commands.add_parser(cmd)
    commands.add_parser("hooks").add_argument("action", choices=["install", "rollback"])
    commands.add_parser("test").add_argument("kind", choices=list(EVENTS))
    mobile = commands.add_parser("mobile", help="当前目录的手机同步授权")
    operation = mobile.add_subparsers(dest="operation", required=True)
    enable = operation.add_parser("enable")
    enable.add_argument("--project", required=True, help="在手机上显示的项目简称")
    enable.add_argument("--reply", action="store_true", help="允许手机追问本目录已同步的会话")
    enable.add_argument("--steer", action="store_true", help="允许在手机发起的轮次中追加消息")
    operation.add_parser("disable")
    operation.add_parser("list")
    options = commands.add_parser(
        "bridge", help="运行手机会话桥接进程"
    ).add_mutually_exclusive_group()
    options.add_argument("--once", action="store_true", help="最多处理一次领取请求后退出")
    options.add_argument("--check", action="store_true", help="检查 daemon、服务与配置，不领取消息")
    args = parser.parse_args()
    if args.command in ("configure", "pair"):
        configure(args.command == "pair")
    elif args.command == "mobile":
        mobile_project(args)
    elif args.command == "bridge":
        bridge(args.once, args.check)
    elif args.command == "register":
        register()
    elif args.command == "hooks":
        hooks(args.action)
    elif args.command == "status":
        configuration()
        print("发送端配置可读，MCP 已注册 =", registered())
        entries = parse(read(HOOKS))["hooks"]
        for event in EVENTS.values():
            print(event, "配置数 =", entries[event].count(group(event)))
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

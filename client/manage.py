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
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agentnote_common import (
    AgentNoteError,
    api,
    config_file,
    configuration,
    origin,
    read_owned,
    validate,
)
from agentnote_hook import deliver

HERE = Path(__file__).resolve().parent
CODEX = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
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


def configure():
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
    source = input("设备简称（1 至 40 字）  ").strip()
    code, data = api(url, "/api/version")
    version = data.get("version")
    require(
        code == 200
        and isinstance(version, str)
        and re.fullmatch(r"0\.(?:2|3\.(?:0|[1-9][0-9]{0,5}))", version),
        f"需要兼容的 AgentNote 服务（0.2 或 0.3.x），HTTP {code}。",
    )
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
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


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="AgentNote 发送端")
    commands = parser.add_subparsers(dest="command", required=True)
    for cmd in ("configure", "register", "status"):
        commands.add_parser(cmd)
    commands.add_parser("hooks").add_argument("action", choices=["install", "rollback"])
    commands.add_parser("test").add_argument("kind", choices=list(EVENTS))
    args = parser.parse_args()
    if args.command == "configure":
        configure()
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
    except AgentNoteError as exc:
        sys.exit(str(exc))
    except getpass.GetPassWarning:
        sys.exit("未获得隐藏输入终端，请在交互式终端运行。")
    except (
        ValueError,
        TypeError,
        KeyError,
        OSError,
        subprocess.SubprocessError,
        http.client.HTTPException,
        EOFError,
    ) as exc:
        sys.exit(f"操作失败（{type(exc).__name__}）。检查文件权限、Codex、网络及 TLS 证书。")

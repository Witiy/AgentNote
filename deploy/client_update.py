"""Update an existing per-user Codex client without changing its registration or secrets."""

import base64
import hashlib
import json
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

FILES = (
    "agentnote_common.py",
    "agentnote_hook.py",
    "agentnote_mcp.py",
    "manage.py",
    "requirements.txt",
)
MARK = ".agentnote/managed.json"
STATE = "client-files.json"
# Recognise unmodified, pre-manager installations. Never guess from a folder name alone.
SCHOOL = {
    "agentnote_hook.py": "67474d56f077f183f6db3d189d101f38f8d11d59c802620475598889337d00ec",
    "agentnote_mcp.py": "274c7eeaf07779b0abe08dab02d42c585aba859eb4f26e07e14d05d3018e8d00",
}
PUBLIC = {
    "agentnote_common.py": "e331ea1ba2c3e4cfd5ce218d3c4aea1fe849612556a6bad0096edc697a7c0944",
    "agentnote_hook.py": "5dd3abac4db146303391dc06be71a4b88cf507c273a6fdc536fca24243d29c39",
    "agentnote_mcp.py": "ada1d41133bee86203095a1f574b5ed8529da4938b11663dfc078d35b9691c11",
    "manage.py": "47343efa379519e109833571af98c13048f8cb2a274133d86f5de86df5f059a4",
    "requirements.txt": "47d33b50bb38601f200fab9c1b9c7213ad3f6e81db6412903cc37f5a4b094bfa",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def directory(path):
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022,
        f"请核对目录归属及权限 {path}",
    )


def read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None, 0o600
    with os.fdopen(fd, "rb") as fp:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        require(
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.getuid()
            and not mode & 0o7022
            and st.st_size <= 1024**2,
            f"请核对受管文件的归属、类型及权限 {path}",
        )
        return fp.read(), mode


def write(path, data, mode=0o600):
    if data is None:
        path.unlink(missing_ok=True)
        return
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


def digest(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def encode(obj):
    return (json.dumps(obj, sort_keys=True) + "\n").encode()


@dataclass(frozen=True)
class Installation:
    root: Path
    python: Path
    school: bool

    @property
    def config(self):
        name = "agentnote-school" if self.school else "agentnote"
        return Path.home() / ".config" / name / "client.json"

    def validate(self):
        directory(self.root)
        metadata = self.root / ".agentnote"
        if metadata.is_symlink() or metadata.exists():
            directory(metadata)
        require(os.access(self.python, os.X_OK), "找不到已注册的 Python 虚拟环境。")


def installation():
    require(os.getuid() != 0, "客户端更新请使用运行 Codex 的普通账号。")
    result = subprocess.run(
        ["codex", "mcp", "list", "--json"],
        capture_output=True,
        timeout=30,
        cwd=Path.home(),
        stdin=subprocess.DEVNULL,
    )
    require(result.returncode == 0, "无法检查 Codex MCP 注册。")
    items = [v for v in json.loads(result.stdout) if v.get("name") == "agentnote"]
    require(
        len(items) == 1 and items[0].get("enabled", True), "请核对当前账号及 agentnote MCP 注册。"
    )
    transport = items[0].get("transport") or {}
    args = transport.get("args") or []
    require(len(args) == 2 and args[0] == "-I", "不支持自定义 MCP 参数。")
    script = Path(args[1])
    python = Path(transport.get("command", ""))
    root = script.parent
    require(
        script.is_absolute() and script.name == "agentnote_mcp.py" and ".." not in script.parts,
        "MCP 路径异常。",
    )
    school = root == Path.home() / ".local/share/agentnote-school"
    if school:
        require(python == root / "venv/bin/python", "请核对旧客户端的虚拟环境。")
    else:
        require(
            root.name == "client"
            and python.name.startswith("python")
            and python.parent.resolve() == (root.parent / ".venv/bin").resolve()
            and python.is_absolute(),
            "只支持仓库 client 目录及其配套的 .venv。",
        )
    target = Installation(root, python, school)
    target.validate()
    return target


# Exercise the actual isolated MCP transport with no API calls or notifications.
PROBE = """
import asyncio, json, sys
from pathlib import Path
from importlib.metadata import version
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
folder, config = map(Path, sys.argv[1:3])
sys.path.insert(0, str(folder))
import agentnote_common as common
import agentnote_hook, manage
if sys.version_info < (3, 11):
    raise ValueError()
common.validate(json.loads(common.read_owned(config, private=True)))
if sys.argv[3] == 'installed' and common.config_file() != config:
    raise ValueError()
for pin in (folder / "requirements.txt").read_text().splitlines():
    name, expected = pin.split("==")
    actual = version(name)
    # Older per-user installs used the MCP dependency for pydantic 2.
    if sys.argv[4] == 'school' and name == 'pydantic' and expected == '2.13.4' and actual.startswith('2.'):
        continue
    if actual != expected:
        raise ValueError()
async def test():
    opts = StdioServerParameters(command=sys.executable, args=["-IB", str(folder / 'agentnote_mcp.py')])
    async with stdio_client(opts) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            tools = {t.name for t in (await session.list_tools()).tools}
            if not {'ask', 'notify', 'wait_for_reply'} <= tools:
                raise ValueError()
asyncio.run(asyncio.wait_for(test(), 25))
"""


def probe(target, folder):
    result = subprocess.run(
        [
            target.python,
            "-IB",
            "-c",
            PROBE,
            folder,
            target.config,
            "installed" if folder == target.root else "staged",
            "school" if target.school else "public",
        ],
        cwd=folder,
        capture_output=True,
        timeout=40,
        stdin=subprocess.DEVNULL,
    )
    require(
        result.returncode == 0, "客户端预检失败。请核对 Python 3.11+、依赖、600 配置及 MCP 握手。"
    )


def status():
    target = installation()
    label = "agentnote-school" if target.school else "client"
    return f"已启用 MCP（{label}） · {target.root} · Hook 信任状态请在 Codex /hooks 查看。"


def prepare(source):
    target = installation()
    desired = {}
    for name in FILES:
        path = source / "client" / name
        require(path.is_file() and not path.is_symlink(), f"缺少可信文件 {name}")
        desired[name] = path.read_bytes()
    hashes = {key: digest(data) for key, data in desired.items()}
    current = {name: read(target.root / name) for name in (*FILES, MARK)}
    old = {name: digest(current[name][0]) for name in FILES if current[name][0] is not None}
    marker = current[MARK][0]
    known = json.loads(marker) if marker is not None else SCHOOL if target.school else PUBLIC
    require(
        old == known or (marker is None and old == hashes),
        "客户端文件与已知版本不符，已停止。请保存本地修改并核对安装路径。",
    )
    desired[MARK] = encode(hashes)
    probe(target, (source / "client").resolve())
    return target, current, desired


def check(source):
    target, _, _ = prepare(source)
    return f"MCP 握手通过 · 将保留 {target.root}、原虚拟环境、配置和 Codex 注册。"


def adopt(source):
    target, current, desired = prepare(source)
    require(all(current[name][0] == desired[name] for name in FILES), "版本不同，请先执行更新。")
    (target.root / ".agentnote").mkdir(mode=0o700, exist_ok=True)
    write(target.root / MARK, desired[MARK])


def restore(target, snapshot):
    target.validate()
    files = snapshot["files"]
    require(
        snapshot["root"] == str(target.root) and set(files) == {*FILES, MARK},
        "备份与注册路径不符。",
    )
    previous = {}
    for name, (value, mode, before, after) in files.items():
        raw = None if value is None else base64.b64decode(value, validate=True)
        require(
            digest(raw) == before and 0 <= mode <= 0o777 and not mode & 0o022, "客户端备份损坏。"
        )
        previous[name] = raw, mode
    for name, (_, _, before, after) in files.items():
        require(
            digest(read(target.root / name)[0]) in (before, after),
            "客户端已有其他改动，停止自动回退。",
        )
    for name in reversed((*FILES, MARK)):
        path = target.root / name
        if read(path) != previous[name]:
            write(path, *previous[name])


def apply(source, backup):
    target, current, desired = prepare(source)
    snapshot = {"root": str(target.root), "files": {}}
    for name, (raw, mode) in current.items():
        original = None if raw is None else base64.b64encode(raw).decode()
        snapshot["files"][name] = [original, mode, digest(raw), digest(desired[name])]
    write(backup / STATE, encode(snapshot))
    (target.root / ".agentnote").mkdir(mode=0o700, exist_ok=True)
    (backup / "ready").touch(mode=0o600)
    try:
        for name, data in desired.items():
            path = target.root / name
            require(read(path) == current[name], "更新期间文件有其他改动。")
            if data != current[name][0]:
                write(path, data, current[name][1])
        probe(target, target.root)
    except BaseException:
        try:
            restore(target, snapshot)
        except BaseException:
            (backup / "failed-restore").touch(mode=0o600)
            raise
        raise


def rollback(backup):
    restore(installation(), json.loads(read(backup / STATE)[0]))

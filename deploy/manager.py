"""In-place AgentNote maintenance. The active application and private state live outside this tool."""

import argparse
import contextlib
import fcntl
import importlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def atomic(path, data, mode=0o600):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        os.replace(tmp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(tmp).unlink(missing_ok=True)


def store(path, data):
    atomic(path, (json.dumps(data, sort_keys=True) + "\n").encode())


def directory(path, private=True, create=True):
    if create:
        path.mkdir(mode=0o700 if private else 0o755, parents=True, exist_ok=True)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & (0o077 if private else 0o022),
        f"请核对目录的属主和权限 {path}",
    )


@contextlib.contextmanager
def lock(root):
    directory(root)
    with os.fdopen(
        os.open(root / "lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb"
    ) as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("已有维护任务在运行。") from None
        yield


def confirm(word, yes):
    if yes:
        return
    require(sys.stdin.isatty(), "请在交互终端核对目标并确认。")
    require(input(f"输入 {word} 继续 > ") == word, "已取消。")


class Manager:
    def __init__(self, role):
        self.role = role
        self.module = importlib.import_module(role + "_update")
        if role == "server":
            self.root = Path("/var/lib/agentnote-manager")
            self.command = Path("/usr/local/bin/agentnote")
        else:
            self.root = Path.home() / ".local/share/agentnote-manager"
            self.command = Path.home() / ".local/bin/agentnote-client"

    @property
    def pending(self):
        return self.root / "pending.json"

    @property
    def state(self):
        return self.root / "state.json"

    def current(self):
        if not self.state.exists():
            return {}
        state = json.loads(self.state.read_bytes())
        if state:
            require(state["role"] == self.role, "维护记录与本机角色不匹配。")
            release.version(state["version"])
        return state

    def status(self, offline):
        if self.pending.exists():
            print("检测到中断的操作，请先核对并执行 rollback。")
        state = self.current()
        print("本机版本", state.get("version", "尚未纳入管理或已回退到旧安装"))
        if state.get("backup"):
            print("可回退备份", self.root / "backups" / state["backup"])
        if state and not self.pending.exists():
            self.installed_files(state["files"])
        print(self.module.status())
        if not offline:
            try:
                sha, meta = release.latest()
                print(f"稳定版 v{meta['version']} · {sha[:12]}")
                if state and release.version(state["version"]) < release.version(meta["version"]):
                    print("可运行 update 安装。")
            except Exception:
                print("无法确认 GitHub 稳定版本。本机状态检查已完成。")

    def command_check(self):
        # Do not replace an unrelated program or follow a dangling symlink.
        if os.path.lexists(self.command.parent):
            directory(self.command.parent, private=False, create=False)
        marker = b"#!/bin/sh\n# AgentNote manager v1\n"
        if os.path.lexists(self.command):
            st = self.command.lstat()
            require(
                stat.S_ISREG(st.st_mode)
                and st.st_uid == os.getuid()
                and not st.st_mode & 0o022
                and self.command.read_bytes().startswith(marker),
                f"命令路径已被占用 {self.command}",
            )
        return marker

    def launcher(self, source, meta):
        directory(self.command.parent, private=False)
        marker = self.command_check()
        tools = self.root / (
            "tools-" + release.digest(json.dumps(meta, sort_keys=True).encode())[:16]
        )
        directory(tools)
        for name in ("manager.py", "release.py", self.role + "_update.py"):
            item = "deploy/" + name
            content = release.read(source, item)
            require(release.digest(content) == meta["files"][item], "维护工具内容发生变化。")
            atomic(tools / name, content)
        argv = [sys.executable, "-IB", str(tools / "manager.py"), self.role]
        atomic(self.command, marker + f'exec {shlex.join(argv)} "$@"\n'.encode(), 0o700)

    def installed_files(self, hashes):
        if self.role == "server":
            for key in release.SERVER:
                require(
                    release.digest(release.read(self.module.APP, key)) == hashes[key],
                    f"本机文件与受管版本不一致 {key}，请先核对修改。",
                )

        else:
            target = self.module.installation()
            for key in release.CLIENT:
                data, _ = self.module.read(target.root / Path(key).name)
                require(
                    data is not None and release.digest(data) == hashes[key],
                    f"客户端文件与受管版本不一致 {key}，请先核对修改。",
                )
            return target

    def shortcut(self):
        """The 0.7.1 updater installs these tools but runs its own (old) launcher()."""
        shortcut = self.command.with_name("anc")
        script = (
            f'#!/bin/sh\n# AgentNote client v1\nexec {shlex.quote(str(self.command))} start "$@"\n'
        )
        try:
            self.command_check()
            found = shutil.which("anc")
            if found and Path(found).absolute() != shortcut:
                raise FileExistsError
            if os.path.lexists(shortcut):
                data, mode = self.module.read(shortcut)
                if data == script.encode() and mode == 0o700:
                    return
                raise FileExistsError
            # Publish an already complete executable without ever replacing another command.
            with tempfile.NamedTemporaryFile(dir=shortcut.parent) as tmp:
                tmp.write(script.encode())
                tmp.flush()
                os.fchmod(tmp.fileno(), 0o700)
                os.link(tmp.name, shortcut)
            print(f"已创建 {shortcut}，以后可在项目目录运行。", flush=True)
        except (OSError, RuntimeError):
            print(f"未安装 anc，命令冲突或目录不可写。请用 {self.command} start。", flush=True)

    def client_entry(self, action, *, stop=False, mobile=(), bridge=None, hook=None):
        require(self.role == "client", "此命令仅用于客户端。")
        with lock(self.root):
            require(not self.pending.exists(), "上次操作中断，请先核对并执行 rollback。")
            current = self.current()
            require(
                current and release.version(current["version"]) >= (0, 7, 2),
                "请先将客户端升级至 v0.7.2 或更高版本。",
            )
            target = self.installed_files(current["files"])
            args = [target.python, "-IB", target.root / "manage.py", action]
            if action == "start":
                self.shortcut()
            elif action == "hooks":
                require(release.version(current["version"]) >= (0, 9, 4), "请升级至 v0.9.4。")
                args.append(hook)
            elif action == "mobile":
                require(release.version(current["version"]) >= (0, 8, 0), "请升级至 v0.8。")
                if mobile and mobile[0] in ("manage", "create"):
                    require(release.version(current["version"]) >= (0, 9, 0), "请升级至 v0.9。")
                args.extend(mobile)
            elif bridge:
                require(release.version(current["version"]) >= (0, 9, 1), "请升级至 v0.9.1。")
                args.append(bridge)
            else:
                args.append("--stop" if stop else "--status")
            # Preserve the calling terminal, working directory and environment. The
            # maintenance lock is close-on-exec, so it won't live as long as Codex.
            os.execv(target.python, args)

    def restore_bridge(self):
        if self.pending.exists():
            print("请先检查更新记录并完成回退，随后手动启动桥接。", file=sys.stderr)
            return
        target = self.installed_files(self.current()["files"])
        result = subprocess.run(
            [target.python, "-IB", target.root / "manage.py", "bridge", "--start"],
            stdin=subprocess.DEVNULL,
        )
        require(
            result.returncode == 0,
            "未能确认桥接恢复。请用 agentnote-client status --offline 核对版本，"
            "检查连接后执行 agentnote-client bridge --start。需要回退时用 agentnote-client rollback。",
        )

    def pause_bridge(self, before, cleanup):
        require(
            self.role == "client" and before and release.version(before["version"]) >= (0, 9, 9),
            "请先按升级指南用 agentnote-client update 升级到 v0.9.9 或更高版本。",
        )
        target = self.installed_files(before["files"])
        result = subprocess.run(
            [target.python, "-IB", target.root / "manage.py", "bridge", "--maintenance-stop"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
        )
        marker = result.stdout.strip()
        require(
            result.returncode == 0
            and marker in ("AGENTNOTE_BRIDGE=restart", "AGENTNOTE_BRIDGE=idle"),
            "无法确认桥接状态，未更新。请检查 agentnote-client bridge --status。",
        )
        if marker == "AGENTNOTE_BRIDGE=restart":
            cleanup.callback(self.restore_bridge)
            print("已暂停后台桥接，将在安装后检查服务连接并恢复。")

    def change(self, source, action, yes=False, dry_run=False, sha=None, *, quick=False):
        # Use exactly the bytes we validated, even if the local checkout changes mid-flight.
        source = source.resolve()
        with tempfile.TemporaryDirectory(prefix="agentnote-stage-") as temp:
            staged = Path(temp)
            for name in (release.MANIFEST, *release.PAYLOAD):
                dest = staged / name
                dest.parent.mkdir(mode=0o700, exist_ok=True)
                dest.write_bytes(release.read(source, name))
            meta = release.verify(staged)
            self._change(staged, meta, action, yes, dry_run, sha, quick)

    def _change(self, source, meta, action, yes, dry_run, sha, quick=False):
        self.command_check()
        before = self.current()
        number = meta["version"]
        print(f"{self.role} · {before.get('version', '原安装')} → {number}")
        require(not self.pending.exists(), "上次操作中断，请先核对并执行 rollback。")
        if before:
            self.installed_files(before["files"])
            if before["version"] == number:
                require(
                    before["files"] == meta["files"], "相同版本号对应不同内容，请先核对发布记录。"
                )
                print(self.module.status())
                print("已经是这个版本，未改写。")
                return
            require(
                release.version(number) > release.version(before["version"]),
                "降级请使用 rollback。",
            )
        if action == "init":
            require(not before, "已纳入管理，请使用 update。")
            self.installed_files(meta["files"])
        else:
            print(self.module.check(source))
            if dry_run:
                print("预检完成。未安装、未重启。")
                return
            print(
                "将创建私有备份。"
                + (
                    "两项 AgentNote 服务将短暂停机。"
                    if self.role == "server"
                    else "请先退出运行中的 Codex。"
                )
            )
            confirm("UPDATE", yes)
        with lock(self.root), contextlib.ExitStack() as cleanup:
            require(
                self.current() == before and not self.pending.exists(), "状态已变化，请重新检查。"
            )
            require(release.verify(source) == meta, "源码在检查期间发生变化。")
            if before:
                self.installed_files(before["files"])
            if quick:
                self.pause_bridge(before, cleanup)
            self.launcher(source, meta)
            state = {"role": self.role, "version": number, "files": meta["files"], "commit": sha}
            if action == "init":
                if self.role == "client":
                    self.module.adopt(source)
            else:
                directory(self.root / "backups")
                backup = Path(
                    tempfile.mkdtemp(prefix="before-" + number + "-", dir=self.root / "backups")
                )
                store(backup / "previous.json", before)
                state["backup"] = backup.name
                store(self.pending, {"backup": backup.name})
                print("备份目录", backup, flush=True)
                try:
                    self.module.apply(source, backup)
                except BaseException:
                    if not (backup / "failed-restore").exists():
                        self.pending.unlink()
                    raise
            store(self.state, state)
            self.pending.unlink(missing_ok=True)
        print(f"已安装 v{number} · {self.command} status")
        if self.role == "client":
            if release.version(number) >= (0, 7, 2):
                self.shortcut()
            print("请重新打开 Codex，在 /hooks 核对原来的通知规则。")

    def rollback(self, yes=False):
        with lock(self.root):
            state = (
                json.loads(self.pending.read_bytes()) if self.pending.exists() else self.current()
            )
            name = state.get("backup", "")
            require(re.fullmatch(r"before-[0-9.]+-[a-z0-9_]+", name), "当前没有可用的回退记录。")
            backup = self.root / "backups" / name
            require(
                not backup.is_symlink() and (backup / "previous.json").is_file(), "找不到回退记录。"
            )
            before = json.loads((backup / "previous.json").read_bytes())
            print("回退目标", before.get("version", "接管前的安装"), "·", backup)
            confirm("ROLLBACK", yes)
            if (backup / "ready").exists():
                store(self.pending, {"backup": name})
                self.module.rollback(backup)
            else:
                require(self.pending.exists() and self.current() == before, "缺少有效的回退快照。")
                print("操作在备份阶段中断，未切换应用。")
            store(self.state, before)
            self.pending.unlink(missing_ok=True)
            print("回退完成。保留当前数据和维护命令。")
            if self.role == "client":
                print("请重启 Codex。")

    def online(self, yes, dry_run, *, quick=False):
        sha, meta = release.latest()
        print(f"稳定版 v{meta['version']} · https://github.com/{release.REPO}/commit/{sha}")
        before = self.current()
        require(not self.pending.exists(), "上次操作中断，请先核对并执行 rollback。")
        if before and release.version(meta["version"]) <= release.version(before["version"]):
            self.installed_files(before["files"])
            require(
                meta["version"] != before["version"] or meta["files"] == before["files"],
                "同一版本的发布内容已变化，拒绝更新。",
            )
            print("没有更新的稳定版本。")
            return
        with tempfile.TemporaryDirectory(prefix="agentnote-release-") as td:
            source = Path(td)
            release.download(source, sha, meta)
            if dry_run:
                print("已核验远程包，未执行其中的代码。完整本机预检请使用受信任的 --source 目录。")
                return
            # The client probe imports the staged client. Require consent before that import.
            print("请审查上述提交。确认后将执行本机预检、备份和更新。")
            if quick:
                print("请先退出 Codex。将暂停并恢复本机原本运行的后台桥接，不会启动已关闭的桥接。")
            confirm("UPDATE", yes)
            self.change(source, "update", yes=True, sha=sha, quick=quick)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["server", "client"])
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("status").add_argument("--offline", action="store_true")
    start = commands.add_parser("start", help="在当前项目启动手机桥接和 Codex（仅客户端）")
    # Installed anc shortcuts forward all arguments to start. Preserve their bytes.
    start.add_argument(
        "option", nargs="?", choices=["manage", "update"], help="管理手机授权或检查稳定版更新"
    )
    start.add_argument("--dry-run", action="store_true", help="仅适用于 anc update，核验后退出")
    commands.add_parser("hooks", help="管理当前 Codex 账号的 Hook（仅客户端）").add_argument(
        "hook", choices=["approvals", "approvals-rollback"]
    )
    mobile = commands.add_parser("mobile", help="查看项目或管理手机授权（仅客户端）")
    feature = mobile.add_subparsers(dest="feature", required=True)
    feature.add_parser("list")
    feature.add_parser("manage", help="交互管理各项目的手机授权")
    feature.add_parser("create", help="允许手机新建对话").add_argument(
        "state", choices=["off", "readonly", "workspace"]
    )
    for name in ("media", "progress"):
        feature.add_parser(name).add_argument("state", choices=["on", "off"])
    bridge = commands.add_parser("bridge", help="管理后台桥接（仅客户端）")
    control = bridge.add_mutually_exclusive_group(required=True)
    control.add_argument("--status", action="store_true")
    control.add_argument("--stop", action="store_true")
    for option in ("--start", "--check", "--install-service", "--remove-service"):
        control.add_argument(option, dest="bridge", action="store_const", const=option)
    commands.add_parser("init", help="登记已安装的同版程序")
    for name in ("migrate", "update", "rollback"):
        command = commands.add_parser(name)
        command.add_argument("--yes", action="store_true", help="已审核并确认操作")
        if name != "rollback":
            command.add_argument("--dry-run", action="store_true")
            command.add_argument("--source", type=Path, help="可信的本地发布目录")
    args = parser.parse_args()
    require(sys.version_info >= (3, 11), "请使用 Python 3.11 或更高版本。")
    if args.action not in ("start", "bridge", "mobile", "hooks"):
        os.umask(0o077)
    require(
        (args.role == "server") == (os.getuid() == 0),
        "服务端请使用 root，客户端请使用 Codex 账号。",
    )
    if args.role == "server":
        os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
    mgr = Manager(args.role)
    if args.action == "start" and args.dry_run and args.option != "update":
        parser.error("--dry-run 仅适用于 anc update")
    if args.action == "start" and args.option == "update":
        require(args.role == "client", "anc update 仅适用于电脑端。")
        os.umask(0o077)
        mgr.online(False, args.dry_run, quick=True)
    elif args.action == "start" and args.option == "manage":
        mgr.client_entry("mobile", mobile=["manage"])
    elif args.action == "hooks":
        mgr.client_entry("hooks", hook=args.hook)
    elif args.action == "bridge" and args.bridge:
        mgr.client_entry("bridge", bridge=args.bridge)
    elif args.action in ("start", "bridge"):
        mgr.client_entry(args.action, stop=getattr(args, "stop", False))
    elif args.action == "mobile":
        options = [args.feature]
        if hasattr(args, "state"):
            options.append(args.state)
        mgr.client_entry("mobile", mobile=options)
    elif args.action == "status":
        mgr.status(args.offline)
    elif args.action == "init":
        mgr.change(release.ROOT, "init")
    elif args.action == "rollback":
        mgr.rollback(args.yes)
    elif args.action == "update" and args.source is None:
        mgr.online(args.yes, args.dry_run)
    else:
        mgr.change(args.source or release.ROOT, args.action, args.yes, args.dry_run)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, EOFError) as exc:
        sys.exit(f"停止。{exc}")
    except KeyboardInterrupt:
        sys.exit("操作被中断，请核对 status。")
    except Exception as exc:
        sys.exit(f"操作失败（{type(exc).__name__}），请检查本机环境、备份及 status。")

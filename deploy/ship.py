"""Transport a verified release from a Mac over SSH. No credentials or state files in the payload."""

import argparse
import io
import re
import shlex
import subprocess
import sys
import tarfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release


def package(source):
    meta = release.verify(source)
    output = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=output) as tar:
        for name in (release.MANIFEST, *release.PAYLOAD):
            data = release.read(source, name)
            if name != release.MANIFEST and release.digest(data) != meta["files"][name]:
                raise ValueError("打包时文件发生变化。")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = int(time.time())
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(data))
    return meta["version"], output.getvalue()


def remote(role, apply):
    # Feed only the fixed, local whitelist through SSH. No shell interpolation of user input.
    python = {
        "server": """py=/opt/agentnote/python/bin/python3
[ -x "$py" ] || py=/opt/agentnote/.venv/bin/python""",
        "client": """py="$HOME/.local/share/agentnote-school/venv/bin/python"
[ -x "$py" ] || py=python3""",
    }[role]
    mode = "--yes" if apply else "--dry-run"
    script = f"""set -eu
umask 077
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
tar -xzf - -C "$d"
{python}
"$py" -IB "$d/deploy/manager.py" {role} migrate {mode}
"""
    return "sh -c " + shlex.quote(script)


def main():
    parser = argparse.ArgumentParser(
        description="SSH 迁移。默认仅检查，使用 --apply 才会执行更新。"
    )
    parser.add_argument("role", choices=["server", "client"])
    parser.add_argument("host", help="SSH 别名或 user@host")
    parser.add_argument("-p", "--port", type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9.@_-]*", args.host) or (
        args.port is not None and not 1 <= args.port <= 65535
    ):
        parser.error("SSH 地址或端口无效。")
    number, data = package(release.ROOT)
    print(f"{args.host} · {args.role} · v{number} · {len(data) / 1024:.1f} KiB")
    if args.apply:
        print("将备份并更新程序。服务端会短暂停机，客户端请先退出 Codex。")
        if not sys.stdin.isatty() or input("输入 UPDATE 继续 > ") != "UPDATE":
            raise SystemExit("已取消。")
    else:
        print("仅检查，不安装、不重启。", flush=True)
    cmd = ["ssh", "-T", "-o", "ServerAliveInterval=15"]
    if args.port:
        cmd.extend(["-p", str(args.port)])
    result = subprocess.run([*cmd, args.host, remote(args.role, args.apply)], input=data)
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()

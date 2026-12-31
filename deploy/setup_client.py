"""首次接入 Codex CLI，复用现有的配对、注册和更新管理命令。"""

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import manager
import release
from manager import require

MARKER = ".agentnote-setup"
STAMP = b"AgentNote client setup v1\n"


def check(root):
    require(sys.version_info >= (3, 11), "需要 Python 3.11 或更高版本。")
    require(os.getuid() != 0, "请使用运行 Codex 的普通账号，勿使用 sudo。")
    require(shutil.which("codex"), "未找到 codex，请先安装 Codex CLI 并检查 PATH。")
    require(
        all(importlib.util.find_spec(name) for name in ("venv", "ensurepip")),
        "请先安装与当前 Python 匹配的 venv 和 ensurepip 组件。",
    )
    client = root / "client"
    env = root / ".venv"
    mgr = manager.Manager("client")
    config = mgr.module.Installation(client, env / "bin/python", False).config
    for folder in (root, client, root / "deploy"):
        manager.directory(folder, private=False, create=False)
    require(os.access(root, os.W_OK) and os.access(client, os.W_OK), "请使用自己可写的安装副本。")
    meta = release.verify(root)
    mgr.command_check()
    if os.path.lexists(mgr.root):
        manager.directory(mgr.root, create=False)
    require(not os.path.lexists(mgr.pending), "上次更新中断，请先核对更新管理状态。")
    require(
        not os.path.lexists(mgr.state) and not os.path.lexists(client / mgr.module.MARK),
        "已有安装记录，请用 ~/.local/bin/agentnote-client status --offline 核对后更新。",
    )
    if os.path.lexists(env):
        manager.directory(env, create=False)
        require(
            mgr.module.read(env / MARKER)[0] == STAMP,
            "已有其他 .venv，未作更改。请按 docs/codex.md 手动安装或改用另一份副本。",
        )
    if os.path.lexists(config.parent):
        manager.directory(config.parent, create=False)
    if os.path.lexists(config):
        raw, mode = mgr.module.read(config)
        require(raw and mode == 0o600, "请核对已有 client.json 的内容和 600 权限。")
        # Use the verified client's validator without importing MCP dependencies.
        sys.path.insert(0, str(client))
        try:
            from agentnote_common import validate

            validate(json.loads(raw))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise RuntimeError("已有 client.json 无法读取，请先核对原配置。") from None
        finally:
            sys.path.pop(0)
    else:
        require(
            not os.path.lexists(config.with_name("mobile.sqlite3")),
            "存在旧的手机授权数据，请先按 docs/upgrade.md 检查原安装。",
        )
    result = subprocess.run(
        ["codex", "mcp", "list", "--json"],
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
        cwd=Path.home(),
    )
    require(result.returncode == 0, "请先检查 codex mcp list 能否正常运行。")
    entries = json.loads(result.stdout)
    require(isinstance(entries, list), "无法识别 Codex MCP 注册列表。")
    if any(entry.get("name") == "agentnote" for entry in entries):
        require(
            config.exists() and mgr.module.installation().root == client,
            "已有其他 agentnote 注册，请核对 codex mcp list 和原安装路径。",
        )
    print(f"本机检查通过 · v{meta['version']} · {root}")
    if config.exists():
        print("已有发送端配置，仅复用，不会替换。")
    return config


def install(root, config):
    require(sys.stdin.isatty(), "请在交互终端运行，发送端令牌或配对码只能隐藏输入。")
    print("将在 .venv 中安装客户端依赖，注册 MCP 并启用更新管理。不会启用 Hook 或授权项目。")
    if config.exists():
        manager.confirm("INSTALL", False)
        method = None
    else:
        choice = input("选择接入方式  1 手机配对码  2 发送端令牌  其他键取消 > ").strip()
        require(choice in ("1", "2"), "已取消。")
        method = "pair" if choice == "1" else "configure"
    env = root / ".venv"
    if not os.path.lexists(env):
        env.mkdir(mode=0o700)
        (env / MARKER).write_bytes(STAMP)
    with manager.lock(env):
        require((env / MARKER).read_bytes() == STAMP, "安装目录已变化，请重新检查。")
        python = env / "bin/python"
        print("1/4 准备 Python 环境…", flush=True)
        subprocess.run([sys.executable, "-IB", "-m", "venv", env], check=True)
        subprocess.run(
            [
                python,
                "-IB",
                "-m",
                "pip",
                "install",
                "--quiet",
                "-r",
                root / "client/requirements.txt",
                "websockets==16.0",
                "cryptography==51.0.1",
                "Pillow==13.0.0",
            ],
            check=True,
        )
        command = [python, "-IB", root / "client/manage.py"]
        print("2/4 连接发送端…", flush=True)
        if method:
            require(not os.path.lexists(config), "出现新的配置，已停止。请重新核对。")
            subprocess.run([*command, method], check=True)
        print("3/4 注册 Codex MCP…", flush=True)
        subprocess.run([*command, "register"], check=True)
        print("4/4 检查 MCP 握手并登记安装版本…", flush=True)
        subprocess.run([python, "-IB", root / "deploy/manager.py", "client", "init"], check=True)
        (env / MARKER).unlink()
    print("安装完成。请重启 Codex，按 docs/codex.md 第 3 节按需启用自动提醒。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="仅做本机检查，不安装或注册")
    args = parser.parse_args()
    os.umask(0o077)
    config = check(release.ROOT)
    if not args.check:
        install(release.ROOT, config)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("安装已停止。已完成的步骤会保留，可再次运行向导。")
    except RuntimeError as exc:
        sys.exit(str(exc))
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
        subprocess.SubprocessError,
    ) as exc:
        sys.exit(f"安装未完成（{type(exc).__name__}）。请核对发布副本、依赖和 Codex 配置后重试。")

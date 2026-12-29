"""Small, explicit release format. Run from trusted source, never from a downloaded ZIP."""

import argparse
import hashlib
import http.client
import io
import json
import re
import ssl
import stat
import sys
import zipfile
from pathlib import Path

REPO = "Witiy/AgentNote"
MANIFEST = "RELEASE.json"
ROOT = Path(__file__).resolve().parents[1]
# Format 1 changes application files only. New dependencies/layouts require migration logic.
SERVER = (
    ("VERSION",)
    + tuple(
        "server/" + name
        for name in "access.py admin.py app.py database.py models.py prefs.py push.py requirements.txt".split()
    )
    + tuple(
        "web/" + name
        for name in "index.html app.js style.css sw.js manifest.webmanifest icon.svg icon-192.png icon-512.png".split()
    )
)
CLIENT = tuple(
    "client/" + name
    for name in "agentnote_common.py agentnote_hook.py agentnote_mcp.py manage.py requirements.txt".split()
)
TOOLS = tuple(
    "deploy/" + name
    for name in "manager.py release.py server_update.py client_update.py ship.py".split()
)
PAYLOAD = SERVER + CLIENT + TOOLS
LIMIT = 1024 * 1024


def version(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value
    ):
        raise ValueError("版本号必须为 X.Y.Z。")
    return tuple(map(int, value.split(".")))


def read(root, name):
    file = root / name
    info = file.lstat()
    if file.parent.is_symlink() or not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
        raise ValueError(f"文件类型或大小异常 {name}")
    return file.read_bytes()


def digest(body):
    return hashlib.sha256(body).hexdigest()


def describe(root):
    number = read(root, "VERSION").decode("ascii").strip()
    version(number)
    files = {}
    for item in PAYLOAD:
        body = read(root, item)
        if sys.version_info >= (3, 11) and item.endswith(".py"):
            compile(body, item, "exec")
        files[item] = digest(body)
    return {"format": 1, "version": number, "files": files}


def validate(raw):
    data = json.loads(raw)
    version(data["version"])
    if (
        data.get("format") != 1
        or set(data["files"]) != set(PAYLOAD)
        or not all(re.fullmatch("[0-9a-f]{64}", item) for item in data["files"].values())
    ):
        raise ValueError("发布格式不兼容，请查看版本迁移说明。")
    return data


def verify(root):
    expected = validate(read(root, MANIFEST))
    if describe(root) != expected:
        raise ValueError("程序文件与发布清单不一致，已停止。请使用完整可信的源码。")
    return expected


def request(host, path, limit=65536):
    # Fixed HTTPS hosts. No redirect, authentication, user-controlled mirror or TLS override.
    try:
        import certifi
    except ImportError:
        cafile = None
    else:
        cafile = certifi.where()
    conn = http.client.HTTPSConnection(
        host, timeout=18, context=ssl.create_default_context(cafile=cafile)
    )
    try:
        conn.request("GET", path, headers={"User-Agent": "AgentNote-Manager/1"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"获取稳定版本失败，GitHub HTTP {response.status}。")
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("发布文件过大。")
        return body
    finally:
        conn.close()


def latest():
    ref = json.loads(request("api.github.com", f"/repos/{REPO}/git/ref/heads/stable"))
    sha = ref["object"]["sha"]
    if ref["object"]["type"] != "commit" or not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("无法解析稳定分支。")
    raw = request("raw.githubusercontent.com", f"/{REPO}/{sha}/{MANIFEST}")
    return sha, validate(raw)


def download(target, sha, expected):
    # Pin requests to the same immutable commit. Never extract arbitrary archive paths.
    if not re.fullmatch("[0-9a-f]{40}", sha):
        raise ValueError("提交编号异常。")
    body = request("codeload.github.com", f"/{REPO}/zip/{sha}", 8 * LIMIT)
    with zipfile.ZipFile(io.BytesIO(body)) as package:
        root = f"AgentNote-{sha}/"
        names = package.namelist()
        for name in (MANIFEST, *PAYLOAD):
            if names.count(root + name) != 1:
                raise ValueError(f"文件缺失或重复 {name}")
            info = package.getinfo(root + name)
            if info.file_size > LIMIT or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"异常压缩包成员 {name}")
            dest = target / name
            dest.parent.mkdir(exist_ok=True)
            with dest.open("xb") as fp:
                fp.write(package.read(info))
    if verify(target) != expected:
        raise ValueError("源码与指定提交的发布清单不符。")


if __name__ == "__main__":
    options = argparse.ArgumentParser(description="生成或验证程序文件清单")
    options.add_argument("action", choices=["build", "check"])
    if options.parse_args().action == "build":
        content = json.dumps(describe(ROOT), sort_keys=True, indent=2) + "\n"
        (ROOT / MANIFEST).write_text(content, encoding="ascii")
    print("OK", verify(ROOT)["version"])

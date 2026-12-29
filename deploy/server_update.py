"""In-place updates for stock systemd and the earlier offline IPv4 installation.

Only application code and, on the first offline migration, a systemd environment
drop-in change. A rollback deliberately preserves the live database and keys.
"""

import ast
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import stat
import subprocess
import tempfile
import time
from pathlib import Path

APP = Path("/opt/agentnote")
DATA = Path("/var/lib/agentnote")
ETC = Path("/etc")
HISTORY = Path("/var/lib/agentnote-cloud-v02/restore.json")
OWNER = 0
# Non-personalized stock v0.2 from 35a6f64, before version manifests existed.
STOCK_V02 = "fa41e4cc863678ab81c8fd2c0ca7ca4db575e45a544ee18fa18bf4741716c1dc"
UNITS = ("agentnote.service", "agentnote-https.service")
DROP = "50-agentnote-senders.conf"
FILES = (
    "VERSION",
    "server/requirements.txt",
    *(
        f"server/{name}.py"
        for name in ("access", "admin", "app", "database", "models", "prefs", "push")
    ),
    *(
        f"web/{name}"
        for name in (
            "app.js",
            "style.css",
            "sw.js",
            "manifest.webmanifest",
            "index.html",
            "icon.svg",
            "icon-192.png",
            "icon-512.png",
        )
    ),
)
VERSION = re.compile(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?")


def _require(condition, why):
    if not condition:
        raise RuntimeError(why)


def _safe(path, directory=False):
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    _require(
        kind(info.st_mode) and info.st_uid == OWNER and not info.st_mode & 0o022,
        f"文件类型、属主或权限异常 {path}",
    )


def _read(path):
    _safe(path)
    return path.read_bytes()


def _write(path, content, mode=0o600):
    if content is None:
        path.unlink(missing_ok=True)
        return
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".agentnote-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _offline():
    return (APP / "python/bin/python3").is_file()


def _python():
    return APP / ("python/bin/python3" if _offline() else ".venv/bin/python")


def _unit_dir():
    return ETC / "systemd/system"


def _drop():
    return _unit_dir() / "agentnote.service.d" / DROP


def _config():
    files = [_unit_dir() / unit for unit in UNITS]
    if _offline():
        return [*files, APP / "Caddyfile.ip", ETC / "agentnote-https.env"]
    return [*files, ETC / "agentnote/Caddyfile", ETC / "agentnote/server.env"]


def _paths():
    paths = {key: APP / key for key in FILES}
    if _offline():
        paths[DROP] = _drop()
    return paths


def _current():
    result = {}
    for directory in (APP, APP / "server", APP / "web", _unit_dir()):
        _safe(directory, directory=True)
    if _offline() and os.path.lexists(_drop().parent):
        _safe(_drop().parent, directory=True)
    for key, path in _paths().items():
        result[key] = _read(path) if os.path.lexists(path) else None
    return result


def _hashes(files):
    return {k: hashlib.sha256(v).hexdigest() if v is not None else None for k, v in files.items()}


def _stock_digest(files):
    hashes = _hashes({k: files[k] for k in FILES if k != "VERSION"})
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def installed_version():
    path = APP / "VERSION"
    version = _read(path).decode().strip() if os.path.lexists(path) else "0.2"
    _require(VERSION.fullmatch(version), "无法识别已安装版本。")
    return version


def _offline_policy(current, caddy):
    # The previous updater recorded every deployed application file. Refuse to
    # infer an allowlist from edited source or a partial/interrupted migration.
    rules = re.findall(r"(?m)^\s*remote_ip[ \t]+([^\n]+)$", caddy)
    _require(len(rules) == 2 and rules[0].split() == rules[1].split(), "发送和轮询白名单不一致。")
    addresses = [ipaddress.IPv4Network(item) for item in rules[0].split()]
    _require(
        addresses and all(net.prefixlen == 32 for net in addresses), "旧版需要明确的 IPv4 白名单。"
    )
    senders = ",".join(map(str, addresses))
    config = f"[Service]\nEnvironment=AGENTNOTE_PROXY=1\nEnvironment=AGENTNOTE_SENDERS={senders}\n".encode()
    if current["VERSION"] is not None:
        _require(current[DROP] == config, "代理配置与现有白名单不一致。")
        return config
    history = json.loads(_read(HISTORY))
    deployed = {
        k: v for k, v in current.items() if v is not None and k != "server/requirements.txt"
    }
    deployed["Caddyfile.ip"] = caddy.encode()
    _require(
        history["phase"] == "ready"
        and history["after"] == _hashes(deployed)
        and current[DROP] is None,
        "旧安装记录与当前程序不一致，未覆盖。",
    )
    match = re.search(rb"(?m)^_an_senders = frozenset\(([^\n]+)\)$", current["server/app.py"])
    _require(
        match
        and set(ast.literal_eval(match[1].decode()))
        == {str(net.network_address) for net in addresses},
        "原服务端与代理白名单不匹配。",
    )
    return config


def _site():
    service, proxy, caddy, env = (_read(file).decode() for file in _config())
    _require(
        "--no-proxy-headers" in service
        and "--host 127.0.0.1" in service
        and "header_up X-AgentNote-Peer {http.request.remote.host}" in caddy,
        "无法确认回环代理设置。",
    )
    if _offline():
        _require(
            "Caddyfile.ip" in proxy
            and "https://{$AGENTNOTE_IP}:8443 {" in caddy
            and "/opt/agentnote/python/bin/python3" in service,
            "无法识别离线部署。",
        )
        address = ipaddress.IPv4Address(env.strip().removeprefix("AGENTNOTE_IP="))
        return str(address), 8443, 403
    match = re.search(r"(?m)^https://([a-zA-Z0-9.-]+):(8443|443) \{$", caddy)
    _require(
        match
        and "AGENTNOTE_PROXY=1" in service
        and "/etc/agentnote/server.env" in service
        and env.strip().startswith("AGENTNOTE_SENDERS=")
        and len(env.strip().splitlines()) == 1,
        "无法识别标准代理或发送端配置。",
    )
    value = env.strip().removeprefix("AGENTNOTE_SENDERS=")
    allowed = value == "*" or any(
        ipaddress.ip_address("127.0.0.1") in ipaddress.ip_network(s.strip())
        for s in value.split(",")
    )
    return match[1], int(match[2]), 401 if allowed else 403


def _get(host, port, path):
    # The public IP may be NATed. Connect over loopback but verify the public
    # name/IP and chain exactly as an external client would.
    try:
        import certifi
    except ImportError:
        cafile = None
    else:
        cafile = certifi.where()
    ctx = ssl.create_default_context(cafile=cafile)
    conn = http.client.HTTPSConnection(host, port, timeout=4, context=ctx)
    with socket.create_connection(("127.0.0.1", port), timeout=4) as raw:
        try:
            conn.sock = ctx.wrap_socket(raw, server_hostname=host)
            conn.request("GET", path)
            reply = conn.getresponse()
            return reply.status, reply.read(2**20)
        finally:
            conn.close()


def _unauthorized(host, port, path):
    code = _get(host, port, path)[0]
    # Repeated local diagnostics also consume the anonymous request quota.
    if code == 429:
        time.sleep(10)
        code = _get(host, port, path)[0]
    return code


def _verify(version, attempts=1):
    host, port, expected = _site()
    for attempt in range(attempts):
        try:
            code, body = _get(host, port, "/healthz")
            if code == 200 and json.loads(body) == {"ok": True}:
                break
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if attempt + 1 < attempts:
            time.sleep(1)
    else:
        raise RuntimeError("本机 HTTPS、证书或健康检查失败。")
    code, body = _get(host, port, "/api/version")
    _require(code == 200 and json.loads(body).get("version") == version, "线上程序与版本号不一致。")
    for path in ("/api/inbox", "/api/preferences"):
        _require(_unauthorized(host, port, path) == 401, f"{path} 匿名访问应返回 401。")
    question = "/api/questions/00000000-0000-4000-8000-000000000001"
    _require(_unauthorized(host, port, question) == expected, "未通过发送端白名单检查。")
    for asset in ("index.html", "app.js", "sw.js", "style.css"):
        path = "/" if asset == "index.html" else "/" + asset
        _require(
            _get(host, port, path) == (200, _read(APP / "web" / asset)), f"网页校验失败 {path}"
        )


def status():
    version = installed_version()
    _verify(version)
    mode = "离线安装" if _offline() else "标准安装"
    return f"{mode} v{version} · HTTPS、收件箱、偏好设置、发送端权限和网页检查通过"


def _run(command, output=subprocess.DEVNULL):
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.DEVNULL,
        cwd="/",
        timeout=120,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
    )
    _require(result.returncode == 0, f"{command[0]} {command[1]} 执行失败。")


def _service_python(script, *args, output=subprocess.DEVNULL):
    _run(["runuser", "-u", "agentnote", "--", _python(), "-IB", "-c", script, *args], output)


DEPENDENCIES = """
from importlib.metadata import version
import sys
for spec in sys.argv[1:]:
    name, expected = spec.split('==')
    if version(name) != expected:
        sys.exit(1)
"""


def _plan(source):
    before = _current()
    after = {}
    for name in FILES:
        file = source / name
        _require(file.is_file() and not file.is_symlink(), f"缺少发布文件 {name}")
        content = file.read_bytes()
        _require(content, f"空发布文件 {name}")
        if name.endswith(".py"):
            compile(content, name, "exec")
        after[name] = content
    version = after["VERSION"].decode().strip()
    _require(VERSION.fullmatch(version), "发布版本号不合法。")
    if _offline():
        after[DROP] = _offline_policy(before, _read(APP / "Caddyfile.ip").decode())
    else:
        _require(all(before[k] for k in FILES if k != "VERSION"), "标准安装文件不完整。")
        if before["VERSION"] is None:
            _require(_stock_digest(before) == STOCK_V02, "原版 v0.2 程序含额外修改，未覆盖。")
    specs = after["server/requirements.txt"].decode().splitlines()
    _require(
        specs and all(re.fullmatch(r"[a-zA-Z0-9_.-]+==[a-zA-Z0-9_.+-]+", s) for s in specs),
        "仅支持已固定版本的依赖。",
    )
    try:
        _service_python(DEPENDENCIES, *specs)
    except RuntimeError:
        raise RuntimeError("现有 Python 运行时或依赖不匹配，需要先按版本说明迁移依赖。") from None
    _verify(installed_version())
    return before, after


def check(source):
    before, after = _plan(source)
    count = sum(before[k] != after[k] for k in after)
    return f"检查通过，{count} 个文件待更新。保留现有运行时、代理、证书、数据库和推送密钥。"


# Never open a service-owned database with SQLite as root. Stream a consistent
# snapshot (including any WAL pages) into a root-only destination.
SNAPSHOT = """
import contextlib, pathlib, shutil, sqlite3, sys, tempfile
home = pathlib.Path(sys.argv[1])
with tempfile.TemporaryDirectory() as td:
    dest = pathlib.Path(td) / 'copy.db'
    uri = (home / 'messages.sqlite3').as_uri() + '?mode=ro'
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as src, contextlib.closing(sqlite3.connect(dest)) as dst:
        src.backup(dst)
        if dst.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError()
        for table in ('messages', 'subs', 'an_delivery', 'an_preferences'):
            dst.execute('SELECT 1 FROM ' + table + ' LIMIT 1')
    with dest.open('rb') as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
"""
COPY_KEY = """
import os, stat, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
info = os.fstat(fd)
if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or not 0 < info.st_size <= 65536:
    raise ValueError()
sys.stdout.buffer.write(os.read(fd, 65536))
"""


def _snapshot(backup):
    for name in ("settings.json", "vapid.pem", "messages.sqlite3"):
        path = backup / name
        with path.open("xb") as file:
            os.fchmod(file.fileno(), 0o600)
            if name == "messages.sqlite3":
                _service_python(SNAPSHOT, DATA, output=file)
            else:
                _service_python(COPY_KEY, DATA / name, output=file)
            _require(file.tell() > 0, "备份文件为空。")
            os.fsync(file.fileno())


def _system(action):
    _run(["systemctl", action, *(() if action == "daemon-reload" else UNITS)])


def _replace(target):
    current = _current()
    for name, path in _paths().items():
        if current[name] == target[name]:
            continue
        if name == DROP and not path.parent.exists():
            path.parent.mkdir(mode=0o755)
            path.parent.chmod(0o755)
        _write(path, target[name], 0o600 if name == DROP else 0o644)
    _require(_current() == target, "写入后文件校验失败。")
    if DROP in target:
        _system("daemon-reload")


def _start(target):
    _system("start")
    _verify((target["VERSION"] or b"0.2").decode().strip(), attempts=20)


def _switch(backup, current, target, save):
    if save:
        _snapshot(backup)
    _require(current == _current(), "备份期间文件发生变化，未停止服务。")
    if save:
        (backup / "ready").touch(mode=0o600)
    replacing = False
    try:
        _system("stop")
        _require(current == _current(), "正在运行的文件有额外修改，未覆盖。")
        replacing = True
        _replace(target)
        _start(target)
    except BaseException as error:
        try:
            if replacing:
                _system("stop")
                found = _current()
                _require(
                    all(found[k] in (current[k], target[k]) for k in current), "存在额外修改。"
                )
                _replace(current)
            _start(current)
        except BaseException as recovery:
            (backup / "failed-restore").touch(mode=0o600)
            raise RuntimeError("自动恢复未通过验证，请检查服务并使用备份回退。") from recovery
        raise RuntimeError(f"更新或回退失败，已恢复操作前的程序并验证。{error}") from error


def apply(source, backup):
    _safe(backup, directory=True)
    _require(not backup.stat().st_mode & 0o077, "备份目录应仅管理员可访问。")
    current, target = _plan(source)
    configs = {file.name: _read(file) for file in _config()}
    for name, content in {**current, **configs}.items():
        if content is not None:
            path = backup / "files" / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write(path, content)
    record = {"before": _hashes(current), "after": _hashes(target), "config": _hashes(configs)}
    _write(backup / "server.json", json.dumps(record).encode())
    _switch(backup, current, target, save=True)


def rollback(backup):
    _safe(backup, directory=True)
    record = json.loads(_read(backup / "server.json"))
    paths = _paths()
    _require(set(record["before"]) == set(record["after"]) == set(paths), "备份布局不匹配。")
    _require(
        record["config"] == _hashes({p.name: _read(p) for p in _config()}),
        "代理配置或服务文件已变化，请核对后手动恢复。",
    )
    current = _current()
    hashes = _hashes(current)
    _require(
        all(hashes[k] in (record["before"][k], record["after"][k]) for k in paths),
        "应用文件有额外修改，暂停回退。",
    )
    target = {
        key: _read(backup / "files" / key) if record["before"][key] else None for key in paths
    }
    _require(_hashes(target) == record["before"], "备份文件校验失败。")
    _switch(backup, current, target, save=False)

"""Configuration and authenticated HTTP helpers shared by the local clients."""

import http.client
import ipaddress
import json
import os
import re
import ssl
import stat
from pathlib import Path
from urllib.parse import urlsplit


class AgentNoteError(RuntimeError):
    """Displayable failure. Never include tokens, response bodies or user content."""


def config_file():
    # The original per-user installer registered this exact runtime directory.
    # Keep its credential isolated even when another client is installed.
    legacy = Path.home() / ".local" / "share" / "agentnote-school"
    name = (
        "agentnote-school" if Path(__file__).resolve().parent == legacy.resolve() else "agentnote"
    )
    return Path.home() / ".config" / name / "client.json"


def origin(value):
    """Accept only canonical HTTPS origins or local development over HTTP."""
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isprintable()
        or any(c in value for c in " \\?#%@")
    ):
        raise ValueError
    parts = urlsplit(value)
    host = parts.hostname
    if (
        not host
        or len(host) > 253
        or parts.path not in ("", "/")
        or parts.netloc.endswith(":")
        or parts.port == 0
    ):
        raise ValueError
    if ":" in host:
        formatted = "[" + str(ipaddress.IPv6Address(host)) + "]"
    elif re.fullmatch(r"[0-9.]+", host):
        formatted = str(ipaddress.IPv4Address(host))
    else:
        if not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError
        formatted = host
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")
    ):
        raise ValueError
    port = f":{parts.port}" if parts.port is not None else ""
    if parts.netloc.lower() != formatted + port:
        raise ValueError
    return f"{parts.scheme}://{formatted}{port}"


def validate(cfg):
    url = origin(cfg["url"])
    token, source = cfg["token"], cfg["source"].strip()
    if not re.fullmatch(r"an_agent_[A-Za-z0-9_-]{43}", token):
        raise ValueError
    if not 1 <= len(source) <= 40 or not source.isprintable():
        raise ValueError
    return url, token, source


def read_owned(path, *, private=False):
    """Refuse links and special files. Preserve FileNotFoundError for the installer."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fp:
        info = os.fstat(fp.fileno())
        permissions = stat.S_IMODE(info.st_mode)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or permissions & 0o022
            or (private and permissions != 0o600)
            or info.st_size > (8192 if private else 8 * 1024**2)
        ):
            raise AgentNoteError(f"请检查文件类型、大小、归属及权限（建议 600） {path}")
        return fp.read()


def configuration():
    try:
        return validate(json.loads(read_owned(config_file(), private=True)))
    except (AttributeError, KeyError, ValueError, OSError, TypeError):
        raise AgentNoteError("请先运行 client/manage.py configure 配置发送端。") from None


def api(url, path, token=None, payload=None):
    # HTTP(S)Connection ignores proxy environment variables and does not redirect.
    parts = urlsplit(origin(url))
    if parts.scheme == "https":
        conn = http.client.HTTPSConnection(
            parts.hostname, parts.port, timeout=4, context=ssl.create_default_context()
        )
    else:
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=4)
    try:
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        conn.request("POST" if body else "GET", path, body, headers)
        res = conn.getresponse()
        data = res.read(16385)
        if len(data) > 16384 or not 200 <= res.status < 300:
            return res.status, {}
        parsed = json.loads(data)
        if not isinstance(parsed, dict):
            raise AgentNoteError("服务返回格式错误。")
        return res.status, parsed
    finally:
        conn.close()

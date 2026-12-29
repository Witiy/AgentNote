"""Application access control. Deploy behind the loopback reverse proxy with one worker."""

import hmac
import os
import time
from collections import OrderedDict
from ipaddress import ip_address, ip_network

from admin import digest
from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
        "form-action 'self'; img-src 'self' data:; worker-src 'self'"
    ),
}
MAX_BODY = 32768


def sender_networks(value):
    """An empty/malformed network list must not disable the filter."""
    if value.strip() == "*":
        return None
    networks = tuple(ip_network(entry.strip()) for entry in value.split(","))
    if any(net.prefixlen == 0 for net in networks):
        raise ValueError("Use * explicitly to accept all sender IPs.")
    return networks


class Access:
    def __init__(self, config):
        self.config = config
        self.networks = sender_networks(os.getenv("AGENTNOTE_SENDERS", "127.0.0.1,::1"))
        proxy = os.getenv("AGENTNOTE_PROXY", "0")
        if proxy not in ("0", "1"):
            raise ValueError("AGENTNOTE_PROXY must be 0 or 1")
        self.proxy = proxy == "1"
        self.buckets = OrderedDict()

    def peer(self, request):
        try:
            peer = ip_address(request.client.host if request.client else "")
            if self.proxy:
                # Caddy overwrites this field. Uvicorn must use --no-proxy-headers.
                headers = request.headers.getlist("x-agentnote-peer")
                if not peer.is_loopback or len(headers) != 1:
                    raise ValueError
                peer = ip_address(headers[0])
            return peer
        except ValueError:
            raise HTTPException(403, "无法确认请求来源。") from None

    def limit(self, kind, host, burst, per_minute):
        # Called only on the event loop. Bound memory even if mobile IPs change frequently.
        key = (kind, host)
        tick = time.monotonic()
        left, when = self.buckets.pop(key, (float(burst), tick))
        left = min(burst, left + max(0, tick - when) * (per_minute / 60))
        self.buckets[key] = (left - int(left >= 1), tick)
        if len(self.buckets) > 4096:
            self.buckets.popitem(last=False)
        if left < 1:
            raise HTTPException(429, "请求频繁，请稍后重试。", headers={"Retry-After": "10"})

    def require(self, role):
        async def authorize(request: Request):
            peer = self.peer(request)
            if role == "agent" and self.networks is not None:
                if not any(peer in net for net in self.networks):
                    raise HTTPException(403, "当前网络未获发送端权限。")
            self.limit("api", peer, 90, 180)
            auth = request.headers.getlist("authorization")
            if (
                len(auth) != 1
                or not auth[0].startswith("Bearer ")
                or not hmac.compare_digest(digest(auth[0][7:]), self.config[role])
            ):
                self.limit("invalid", peer, 15, 15)
                raise HTTPException(401, "请核对设备令牌。")
            if request.scope["path"] == "/api/test-push":
                self.limit("tests", "phone", 4, 6)

        return [Depends(authorize)]


async def guard(request: Request, call_next):
    if request.method == "POST":
        size = request.headers.get("content-length", "")
        if not size.isascii() or not size.isdigit() or len(size) > 6 or int(size) > MAX_BODY:
            return JSONResponse({"detail": "请求过大或缺少长度。"}, 413, headers=SECURITY_HEADERS)
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind != "application/json":
            return JSONResponse({"detail": "请使用 JSON。"}, 415, headers=SECURITY_HEADERS)
    response = await call_next(request)
    response.headers.update(SECURITY_HEADERS)
    return response

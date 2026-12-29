"""Validate deployment inputs and produce a Caddyfile or systemd EnvironmentFile."""

import argparse
import ipaddress
import re
from pathlib import Path


def caddyfile(host: str, port: int = 8443) -> str:
    if port not in (443, 8443):
        raise ValueError("仅支持 8443 或 443。")
    host = host.lower()
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        labels = host.split(".")
        if (
            len(host) > 253
            or len(labels) < 2
            or labels[-1].isdigit()
            or not all(
                re.fullmatch("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels
            )
        ):
            raise ValueError("请输入公网 IPv4 或纯域名，不含协议、路径或端口。") from None
        sni = profile = ""
    else:
        sni, profile = "default_sni " + host, "profile shortlived"
    template = Path(__file__).with_name("Caddyfile.in").read_text(encoding="utf-8")
    return (
        template.replace("__HOST__", host)
        .replace("__PORT__", str(port))
        .replace("__SNI__", sni)
        .replace("__PROFILE__", profile)
    )


def environment(senders: str) -> str:
    if senders == "*":
        return "AGENTNOTE_SENDERS=*\n"
    # Exclude IPv6 scope IDs, control characters and service-file syntax.
    if not re.fullmatch(r"[A-Fa-f0-9:.,/ ]+", senders):
        raise ValueError("请填写 IP 或 CIDR，不能包含区域标识符或换行。")
    try:
        networks = [ipaddress.ip_network(item.strip()) for item in senders.split(",")]
    except ValueError:
        raise ValueError("发送端地址应为 IP 或 CIDR，用英文逗号分隔。") from None
    if any(not net.prefixlen for net in networks):
        raise ValueError("不接受默认路由。确实要允许任意来源时请单独指定 *。")
    return "AGENTNOTE_SENDERS=" + ",".join(str(net) for net in networks) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)
    site = sub.add_parser("caddy")
    site.add_argument("host")
    site.add_argument("port", nargs="?", type=int, default=8443)
    sub.add_parser("env").add_argument("senders")
    args = parser.parse_args()
    try:
        text = (
            caddyfile(args.host, args.port) if args.kind == "caddy" else environment(args.senders)
        )
    except ValueError as error:
        parser.error(str(error))
    print(text, end="")


if __name__ == "__main__":
    main()

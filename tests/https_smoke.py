"""Optional local HTTPS check on Linux. Requires Caddy 2.11+ on PATH.
Uses a private temporary CA and loopback ports 18765-18767. No public certificate request.
"""

import http.client
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from pathlib import Path

base = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(base / "deploy"))
import render  # noqa: E402


def main():
    caddy = shutil.which("caddy")
    if not caddy:
        raise SystemExit("Please put caddy on PATH.")
    py = sys.executable
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        home = root / "app"
        site = base
        env = dict(
            os.environ,
            HOME=d,
            XDG_DATA_HOME=str(root / "data"),
            XDG_CONFIG_HOME=str(root / "config"),
            AGENTNOTE_HOME=str(home),
            AGENTNOTE_PROXY="1",
            AGENTNOTE_SENDERS="127.0.0.2/32",
        )
        data = subprocess.check_output(
            [py, "-IB", site / "server/admin.py", "init", "--email", "test@example.org"],
            env=env,
            text=True,
        )
        tokens = dict(re.findall(r"(agent|phone) = (\S+)", data))
        web = subprocess.Popen(
            [
                py,
                "-IB",
                "-m",
                "uvicorn",
                "app:app",
                "--app-dir",
                site / "server",
                "--host",
                "127.0.0.1",
                "--port",
                "18765",
                "--workers",
                "1",
                "--no-access-log",
                "--no-proxy-headers",
                "--no-server-header",
            ],
            cwd=site,
            env=env,
        )
        cf = render.caddyfile("127.0.0.1")
        cf = cf[: cf.index("tls {")] + "tls internal\n\t" + cf[cf.index("@assets {") :]
        cf = (
            cf.replace("admin off", "admin off\n\tskip_install_trust\n\thttp_port 18767")
            .replace("/opt/agentnote/web", '"' + str(site / "web") + '"')
            .replace("127.0.0.1:8765", "127.0.0.1:18765")
            .replace("127.0.0.1:8443 {", "127.0.0.1:18766 {\n\tbind tcp4/127.0.0.1")
        )
        (root / "Caddyfile").write_text(cf)
        proxy = subprocess.Popen(
            [caddy, "run", "--config", root / "Caddyfile"],
            env=env,
            cwd=root,
            stderr=subprocess.PIPE,
        )
        try:
            ca = root / "data/caddy/pki/authorities/local/root.crt"
            for _ in range(100):
                if ca.is_file():
                    try:
                        with socket.create_connection(("127.0.0.1", 18765), timeout=0.1):
                            break
                    except OSError:
                        pass
                time.sleep(0.1)
            ctx = ssl.create_default_context(cafile=str(ca))

            def request(path, code, who="", ip=1):
                c = http.client.HTTPSConnection(
                    "127.0.0.1",
                    18766,
                    context=ctx,
                    timeout=3,
                    source_address=("127.0.0." + str(ip), 0),
                )
                h = {"X-AgentNote-Peer": "127.0.0.2", "X-Forwarded-For": "127.0.0.2"}
                if who:
                    h["Authorization"] = "Bearer " + tokens[who]
                c.request("GET", path, headers=h)
                r = c.getresponse()
                body = r.read()
                assert r.status == code, (r.status, code, path, body[:80])
                c.close()

            for f in (site / "web").iterdir():
                if f.is_file() and not f.name.startswith("."):
                    request("/" + f.name, 200)
            request("/", 200)
            request("/server/app.py", 403)
            request("/healthz", 200)
            request("/api/version", 200)
            request("/api/inbox", 401)
            request("/api/preferences", 401)
            request("/api/preferences", 200, "phone")
            request("/api/inbox", 200, "phone")
            q = "/api/questions/00000000-0000-4000-8000-000000000001"
            request(q, 403, "agent")
            request(q, 404, "agent", 2)
            print("PASSED actual Caddy TLS + backend guard + role checks")
        finally:
            web.terminate()
            proxy.terminate()
            logs = proxy.communicate(timeout=20)[1]
            web.wait(timeout=15)
            if proxy.returncode:
                print(logs.decode()[-500:])


if __name__ == "__main__":
    main()

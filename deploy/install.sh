#!/usr/bin/env bash
# Interactive first install on a new Debian/Ubuntu systemd host.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

fail() { printf '停止安装。%s\n' "$*" >&2; exit 1; }
[[ $EUID == 0 && -t 0 && -t 1 ]] || fail '请从私人交互终端使用 sudo 运行。'
[[ -d /run/systemd/system ]] || fail '需要正在运行的 systemd。'
for tool in runuser useradd getent ss python3 systemctl curl install; do
    command -v "$tool" >/dev/null || fail "缺少 $tool，参阅 docs/deploy.md。"
done
python3 -I -c 'import ensurepip, venv, sys; sys.exit(sys.version_info < (3, 11))' \
    || fail '请安装 Python 3.11+ 和对应的 python3-venv。'
APP=/opt/agentnote
DATA=/var/lib/agentnote
TLS=/var/lib/agentnote-https
ETC=/etc/agentnote
UNITS=/etc/systemd/system
BIN=${1:-/usr/local/bin/caddy}
[[ $BIN == /* && -f $BIN && -x $BIN ]] || fail '请提供 Caddy 可执行文件的绝对路径。'
cd -- "$(dirname -- "$0")/.."
SOURCE=$PWD
python3 -IB deploy/release.py check
[[ ! -e /usr/local/bin/agentnote && ! -L /usr/local/bin/agentnote && ! -e /var/lib/agentnote-manager ]] \
    || fail '已有维护命令或版本记录，请核对安装环境。'
server_files=(server/{access,admin,app,database,models,prefs,push}.py server/requirements.txt)
web_files=(web/{index.html,app.js,style.css,sw.js,manifest.webmanifest,icon.svg,icon-192.png,icon-512.png})
for item in "${server_files[@]}" "${web_files[@]}" deploy/{render.py,Caddyfile.in,agentnote.service,agentnote-https.service}; do
    [[ -f $item && ! -L $item ]] || fail "缺少可信的源文件 $item。"
done

# Never claim a pre-existing installation, service user, or data directory.
for path in "$APP" "$DATA" "$TLS" "$ETC" /etc/agentnote-https.env; do
    [[ ! -e $path && ! -L $path ]] || fail "已有 $path，不覆盖。升级请查阅 docs/deploy.md。"
done
for user in agentnote agentnote-https; do
    if getent passwd "$user" >/dev/null || getent group "$user" >/dev/null; then
        fail "已有用户或组 $user，不覆盖。"
    fi
    if [[ $(systemctl show --property=LoadState --value "$user.service") != not-found ]]; then
        fail "已有 $user.service，不覆盖。"
    fi
done
read -rp '公网 IPv4 或域名（不含协议、路径或端口）> ' host
read -rp 'HTTPS 端口，8443 或 443 [8443] > ' port
port=${port:-8443}
read -rp '运行 Agent 的公网出口 IP 或 CIDR（英文逗号分隔）> ' senders
if [[ $senders == '*' ]]; then
    read -rp '任意来源都将能连接到发送接口，仍需令牌。输入 ANY 确认 > ' choice
    [[ $choice == ANY ]] || fail '已取消。'
fi
read -rp 'Web Push 联系邮箱 > ' email
[[ $email =~ ^[^@[:space:]:]+@[^@[:space:]:]+\.[^@[:space:]:]+$ ]] || fail '请核对邮箱。'

tmp=$(mktemp -d)
trap 'rm -f -- "$tmp/Caddyfile" "$tmp/server.env"; rmdir -- "$tmp"' EXIT
python3 -IB deploy/render.py caddy "$host" "$port" >"$tmp/Caddyfile"
python3 -IB deploy/render.py env "$senders" >"$tmp/server.env"
for number in 80 "$port" 8765; do
    listeners=$(ss -H -ltn "sport = :$number")
    [[ -z $listeners ]] || fail "TCP $number 已被占用。请先核实已有服务。"
done
origin="https://$host"
[[ $port == 443 ]] || origin="$origin:$port"
printf '将部署到 %s，使用 TCP 80 验证和续签证书，后端仅监听回环地址。\n' "$origin"
printf '将创建 agentnote 和 agentnote-https 用户及服务，不改防火墙。\n'
read -rp '确认已核对地址和源代码。输入 INSTALL 继续 > ' confirmation
[[ $confirmation == INSTALL ]] || fail '已取消。'

# Installation is deliberately split into public files and private state.
install -d -m 0755 "$APP" "$APP/server" "$APP/web" "$ETC"
install -m 0644 VERSION "$APP/VERSION"
install -m 0644 "${server_files[@]}" "$APP/server/"
install -m 0644 "${web_files[@]}" "$APP/web/"
install -m 0755 "$BIN" "$APP/caddy"
install -m 0600 "$tmp/server.env" "$ETC/server.env"
install -m 0644 "$tmp/Caddyfile" "$ETC/Caddyfile"
for user in agentnote agentnote-https; do
    useradd --system --user-group --home-dir "/var/lib/$user" --no-create-home --shell /usr/sbin/nologin "$user"
    install -d -m 0700 -o "$user" -g "$user" "/var/lib/$user"
    install -m 0644 "deploy/$user.service" "$UNITS/$user.service"
done
cd "$APP"
systemctl daemon-reload
runuser -u agentnote-https -- env HOME="$TLS" "$APP/caddy" validate --config "$ETC/Caddyfile" --adapter caddyfile

# Only the application user installs packages, and only into the new venv.
install -d -m 0755 -o agentnote -g agentnote "$APP/.venv"
runuser -u agentnote -- python3 -I -m venv "$APP/.venv"
runuser -u agentnote -- "$APP/.venv/bin/python" -I -m pip install \
    --only-binary=:all: --no-cache-dir --disable-pip-version-check -r "$APP/server/requirements.txt"
chown -R root:root "$APP/.venv"
chmod -R u=rwX,go=rX "$APP/.venv"
runuser -u agentnote -- env AGENTNOTE_HOME="$DATA" "$APP/.venv/bin/python" -IB \
    "$APP/server/admin.py" init --email="$email"
read -rp '请保存上方两把令牌，按回车启动服务。' _
"$APP/.venv/bin/python" -IB "$SOURCE/deploy/manager.py" server init
systemctl enable --now agentnote.service
curl --noproxy '*' --retry 12 --retry-delay 1 --retry-connrefused --max-time 4 \
    --silent --show-error --fail http://127.0.0.1:8765/healthz
printf '\n'
systemctl enable --now agentnote-https.service
printf '后端已就绪。证书签发需要时间，请在外部网络验证 %s/healthz\n' "$origin"

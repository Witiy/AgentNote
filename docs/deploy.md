# 在自己的 Linux 服务器上部署 AgentNote

这份指南适合首次在 Debian 12 或 Ubuntu 24.04 等使用 systemd 的主机上部署带独立用户收件箱的 AgentNote 服务。可以只用公网 IPv4，也可以用域名。服务器负责保存消息和向推送服务发送提醒。Codex 可以在另一台只允许出站连接的电脑上运行。

## 1. 确认网络条件

确定一个长期稳定的访问地址。下表中的 IP 和域名仅用于演示，请换成自己的值。

| 手里的资源 | 安装时输入的主机 | HTTPS 端口 | 手机与 Codex 使用的根地址 |
| --- | --- | --- | --- |
| 固定公网 IPv4，443 已经占用 | `203.0.113.40` | `8443` | `https://203.0.113.40:8443` |
| 域名，443 已经占用 | `notes.example.com` | `8443` | `https://notes.example.com:8443` |
| 域名，443 空闲 | `notes.example.com` | `443` | `https://notes.example.com` |

- **公网 IP** 应能从互联网直接访问，或有端口一一对应的公网映射。仅有内网地址或处于无法配置入站映射的运营商 NAT 后面，不能直接采用此方案。
- **域名** 的 A 记录应指向服务器公网 IPv4。仅在该服务器确实可经 IPv6 访问时设置 AAAA 记录。此配置要求客户端直连 Caddy。请关闭 CDN 代理，否则后台看到的是代理的地址。
- **发送端地址** 指运行 Codex 的机器连接此服务时使用的公网出口 IP。可向网络管理员确认。使用 IPv4 和 IPv6 双栈时，登记实际可能使用的两种出口。与手机的移动 IP 无关。
- **邮箱** 用于 Web Push 的 VAPID 联系信息，会提供给推送服务。它无需密码，也不用于接收通知。

在主机防火墙、云安全组及路由器上按需配置下表。安装程序不会修改这些规则，也不会停止其他 Web 服务。

| 方向 | TCP 端口 | 作用 |
| --- | --- | --- |
| 公网入站 | 80 | HTTP-01 申请与续签。须持续可达 |
| 手机与发送端入站 | 8443 或 443 | 只放行自己选的一个 HTTPS 端口。若希望手机在移动网络随时访问，入口要允许相应的移动网络来源 |
| 仅回环 | 8765 | 后端固定监听 `127.0.0.1`。不要对外开放 |
| 主机出站 | 443 | 获取依赖、联系证书机构和 Web Push 服务。另需可用的 DNS 与准确的系统时间 |

如果选择 8443，安装程序不会监听 443。本方案禁用 TLS-ALPN 验证，改用 [HTTP-01](https://caddyserver.com/docs/automatic-https#http-challenge)。公网 IP 证书使用 Let's Encrypt 的 [shortlived 配置](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability/)，有效期约 160 小时，由 Caddy 自动续签。请保留证书目录并保持 80 可达。公开证书可能将域名或 IP 记录在证书透明度日志里。

## 2. 准备服务器

SSH 登录服务器，安装基础工具并查看端口。以下命令使用有 sudo 权限的普通账号。

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv curl ca-certificates iproute2 unzip
python3 --version
uname -m
sudo ss -ltnp | grep -E ':(80|443|8443|8765)\b' || true
```

需要 Python 3.11 或更高版本。若 80、8765 或准备使用的 HTTPS 端口已有服务，请先解决端口冲突，不要直接停止已有业务。前面已有反向代理的部署需要自行整合入口和来源地址验证。

从 [Caddy 官方下载页](https://caddyserver.com/download) 获取 Linux 标准版可执行文件，建议使用 2.11 或更新的稳定版。x86_64 选 amd64，aarch64 选 arm64。也可以从 [Caddy Releases](https://github.com/caddyserver/caddy/releases) 下载压缩包、核对官方校验和并解压。将确认过的二进制文件上传为服务器上的 `~/caddy`。保持现有系统 Caddy 安装不变。

```bash
sudo install -m 0755 "$HOME/caddy" /usr/local/bin/agentnote-caddy
/usr/local/bin/agentnote-caddy version
```

在 GitHub 项目主页切换到 **stable**，选择 **Code → Download ZIP**，上传到服务器后解压，进入包含 `server/`、`web/` 和 `deploy/` 的项目根目录。也可以运行以下命令获取源码。

```bash
git clone --branch stable https://github.com/Witiy/AgentNote.git
cd AgentNote
```

请使用自己检查过的版本，避免在其他人可改写的目录中执行安装。

## 3. 首次安装

```bash
sudo bash deploy/install.sh /usr/local/bin/agentnote-caddy
```

已有独立可执行文件 `/usr/local/bin/caddy` 时，可以省略最后一个参数。安装程序将其复制到 `/opt/agentnote/caddy`，以后更新系统 Caddy 不会自动更新这份副本。

1. 输入公网 IPv4 或域名，省略协议、路径和端口。
2. 输入 `8443` 或 `443`。直接回车采用 8443。
3. 输入运行 Codex 的机器的公网出口，例如 `198.51.100.21`。多个地址或网段用英文逗号分隔，例如 `198.51.100.21,192.0.2.64/28`。若出口经常变化，可单独输入 `*` 并再次确认。这会允许任意 IP 尝试连接发送接口，仍然需要有效令牌。优先使用范围尽量小的白名单。
4. 输入联系邮箱，复核根地址后输入 `INSTALL`。程序安装依赖并生成密钥。
5. 在私人终端把两把令牌分别保存到密码管理器，然后按回车启动服务。**令牌只显示一次**。不要发到聊天、仓库、公开日志或截图中。

| 令牌 | 交给谁 | 能力 |
| --- | --- | --- |
| `an_phone_…` | 自己的 iPhone | 读收件箱、回复、管理偏好和订阅。原令牌还可邀请用户、停用账户及管理本人的设备 |
| `an_agent_…` | 运行 Codex 的账号 | 发送消息、查询自己的问题回复、领取本机已绑定会话的手机追问 |

安装创建独立的 `agentnote` 和 `agentnote-https` 服务账号。默认只有前者能读取应用数据，后者只管理 HTTPS。检测到相同目录、账号或服务时，首次安装脚本会停止。已有旧版或定制部署的用户请保留原环境，不要强行重装。

## 4. 验证后再登录

在服务器查看进程和首次签发日志。

```bash
sudo systemctl is-active agentnote agentnote-https
sudo journalctl -u agentnote-https -n 30 --no-pager
curl --noproxy '*' -fsS http://127.0.0.1:8765/healthz
```

两项服务应显示 `active`，本地接口返回 `{"ok":true}`。服务启动时证书可能还未签发。等日志显示签发成功后，在**服务器以外的电脑**上验证，替换第一行的地址。

```bash
SITE='https://notes.example.com:8443'
curl --noproxy '*' -fsS --max-time 15 "$SITE/healthz"
curl --noproxy '*' -fsS --max-time 15 "$SITE/api/version"
curl --noproxy '*' -sS --max-time 15 -o /dev/null -w '%{http_code}\n' "$SITE/api/inbox"
```

应依次看到健康状态、版本号和 `401`。最后的 401 表示匿名请求被拒绝。请勿加 `-k`，也不要在证书警告下输入令牌。手机从移动网络访问同一地址后，继续[设置 iPhone](iphone.md)和[配置 Codex](codex.md)。

## 5. 排查问题

| 表现 | 优先检查 |
| --- | --- |
| 安装前停止 | 端口占用、已有目录或同名用户。检查 `systemctl status agentnote agentnote-https`，不要删除已有数据 |
| 依赖安装中断 | 检查 Python 版本、PyPI 连通性和平台是否有二进制包。已创建目录时按下面的恢复步骤继续 |
| 本地健康检查正常，外网超时 | 握手端口、云安全组、主机防火墙和 NAT 端口映射。8443 入口要在地址中显式写出 |
| 发布或更新证书失败 | 检查公网 80、DNS 的 A 与 AAAA 记录、时间和 Caddy 日志。确认没有其他程序截获验证请求 |
| 手机成功，Codex 收到 403 | 可能是发送端出口变化。检查 `/etc/agentnote/server.env` 和代理模式。生产模式直接访问 8765 的受保护接口也会收到 403 |
| 401 或 429 | 401 检查令牌角色和是否已轮换。429 表示请求过于频繁，请稍后再试 |
| 可收件但无锁屏提醒 | 排查[本机订阅、免打扰和推送权限](iphone.md)，检查 `sudo journalctl -u agentnote -n 40 --no-pager` 和推送服务出站连接 |

**恢复中断的首次安装。** 如果安装已成功创建两项服务及账号，并且仅在首次创建虚拟环境或下载依赖时失败，先修复根因。确认 `/var/lib/agentnote` 尚无配置或证书材料，且没有在运行的旧实例，再按以下步骤继续。已生成过密钥时不要重新执行 `init`。

```bash
sudo -u agentnote python3 -I -m venv /opt/agentnote/.venv
sudo -u agentnote /opt/agentnote/.venv/bin/python -I -m pip install \
  --only-binary=:all: --no-cache-dir -r /opt/agentnote/server/requirements.txt
sudo chown -R root:root /opt/agentnote/.venv
sudo chmod -R u=rwX,go=rX /opt/agentnote/.venv
sudo -u agentnote env AGENTNOTE_HOME=/var/lib/agentnote \
  /opt/agentnote/.venv/bin/python -IB /opt/agentnote/server/admin.py init --email '替换为自己的邮箱'
```

保存令牌后，回到本次安装使用的源码根目录，执行 `sudo /opt/agentnote/.venv/bin/python -IB deploy/manager.py server init`，然后执行 `sudo systemctl enable --now agentnote agentnote-https` 并从第 4 步继续。

## 6. 运维和升级

以下路径适用于公开版安装。原离线包使用另一套解释器和代理配置，请按[旧版迁移与维护](upgrade.md)操作。不要在运行目录执行 Git 拉取或再次初始化。

### 更改允许的发送端

用 `sudoedit /etc/agentnote/server.env` 更新唯一一行，例如 `AGENTNOTE_SENDERS=198.51.100.21/32,192.0.2.64/28`。然后执行 `sudo systemctl restart agentnote`。更改只影响发送端。生产服务通过 `AGENTNOTE_PROXY=1` 和 Uvicorn 的 `--no-proxy-headers` 要求可信回环代理提供用户地址。若自行替换 Caddy，代理必须始终用实际连接地址覆写 `X-AgentNote-Peer`，不能直接转发来客设置的值。

### 轮换遗失或泄露的令牌

在私人终端操作。以下命令轮换发送端令牌。只执行需要的角色，保存新值后在相应设备重新配置。

```bash
sudo systemctl stop agentnote
sudo -u agentnote env AGENTNOTE_HOME=/var/lib/agentnote \
  /opt/agentnote/.venv/bin/python -IB /opt/agentnote/server/admin.py rotate-agent
sudo systemctl start agentnote
```

上述命令只轮换原发送令牌。换成 `rotate-phone` 将轮换管理员原手机令牌，清除该令牌的订阅和该账户未兑换的配对码、邀请码。使用此令牌的手机需重新登录并订阅。其他独立设备和用户的令牌不变。设备撤销和访客主手机恢复详见[共享指南](sharing.md)。若根地址变更，还要在新地址重新添加主屏幕图标。

### 备份、升级和回退

应用数据和私钥都在服务器上。以下备份会短暂中断服务，包含历史消息、订阅和密钥，**不要上传到仓库**。在没有正在等待回复的问题时执行，并将备份加密保存到安全位置。数据库过期清理不影响历史备份。

```bash
sudo bash -eu <<'BACKUP'
umask 077
out="/root/agentnote-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
trap 'systemctl start agentnote agentnote-https' EXIT
systemctl stop agentnote-https agentnote
tar -C / -czf "$out" opt/agentnote etc/agentnote var/lib/agentnote var/lib/agentnote-https var/lib/agentnote-manager usr/local/bin/agentnote \
    etc/systemd/system/agentnote.service etc/systemd/system/agentnote-https.service
tar -tzf "$out" >/dev/null
printf '%s\n' "$out"
BACKUP
```

### 日常更新

首次安装会登记本机版本。先执行 `sudo /usr/local/bin/agentnote status`，查看目标版本和发布记录。执行 `sudo /usr/local/bin/agentnote update` 后按提示确认。更新通过后请按第 4 步从外部网络复测。撤销时执行 `sudo /usr/local/bin/agentnote rollback`。详细说明见[迁移与回退](upgrade.md)。

恢复整机备份之前，请另存当前数据，避免丢失备份后收到的消息。更换主机时只在可信环境恢复应用数据和密钥，按新系统重新创建虚拟环境，不要跨系统直接复用 Python 虚拟环境。

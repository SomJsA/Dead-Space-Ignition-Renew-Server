# HLEIG 排行榜和联机服务器部署

部署包包含 Python 榜单与联机房间 API、SQLite 存储和 Caddy HTTPS 入口。推荐环境为安装了 Docker Engine 和 Docker Compose 插件的 Linux 服务器。 [API 说明](../README.md) · [双人房间协议](../ROOM_API.md)

## 升级已运行的公网服

部署包可以解压到新目录，再切换现有服务。沿用现有公网地址、部署配置、访问密钥及数据卷。若原部署指定了 Compose 项目名，以下命令在旧目录和新目录均使用原来的项目名，例如在 docker compose 后追加 -p 原项目名。默认项目名为 hleig-private-server。

1. 通知玩家结束对局。房间在内存中，重启后双方需重新建房。榜单、识别码和设备绑定使用同一组持久化数据库。
2. 在旧 deploy/ 目录先记录当前镜像 ID。停止 stats 后备份整个 /var/lib/hleig/ 目录，备份目录放在部署目录之外。保留旧部署目录和其中的 .env、secrets/api-token。

~~~sh
backup_dir="$(mktemp -d)"
docker inspect --format '{{.Image}}' "$(docker compose ps -q stats)" > "$backup_dir/stats-image-id"
docker compose stop stats
docker compose cp stats:/var/lib/hleig/. "$backup_dir/"
printf 'Backup location %s\n' "$backup_dir"
~~~

3. 将旧的 .env 和 secrets/api-token 复制到新包的 deploy/ 目录，保留已有密钥权限。已定制端口或反代的部署也沿用对应配置。进入新 deploy/ 目录验证并升级 API。原有 HTTPS 网关继续提供同一入口。全新安装按下文启动。

~~~sh
docker compose config --quiet
docker compose up -d --build --no-deps stats
docker compose ps
~~~

4. 使用原公网地址检查 /healthz 和带令牌的 /v1/info。确认 rooms.enabled 为 true，并用两个已接入联机的客户端测试建房、加入与开局。用原有绑定核对排行榜。
5. 如需回退，回到旧 deploy/ 目录执行 docker compose up -d --build --no-deps stats，沿用同一数据卷。若要恢复备份，先停止 API，再用备份的整组数据库文件恢复数据目录。恢复会撤回备份之后的写入。

直接运行 Python 的部署沿用原有启动方式。在旧进程停止后备份原数据库目录，用新解压目录下的 run.py 重新启动，传入原先的数据库绝对路径和密钥文件。保持原来的 HTTPS 网关及客户端所填的服务器地址。

## 配置公网入口

在解压后的 `deploy/` 目录执行 `cp .env.example .env`，然后设置 `HLEIG_PUBLIC_HOST`。

| 入口 | 配置 | 公网条件 |
| --- | --- | --- |
| 固定公网 IPv4 | `HLEIG_PUBLIC_HOST=203.0.113.20`，替换为实际地址 | TCP 80 和 443 可到达 Caddy。 |
| 固定公网 IPv6 | `HLEIG_PUBLIC_HOST=[2001:db8::20]`，另设 `HLEIG_TLS_NAME=2001:db8::20` | 两项使用同一个实际地址。TCP 80 和 443 可从 IPv6 公网到达 Caddy。 |
| 域名或动态域名 | `HLEIG_PUBLIC_HOST=leaderboard.example.com`，替换为实际域名 | A 或 AAAA 记录随公网地址更新。入站 TCP 80 和 443 可到达 Caddy。 |

`HLEIG_PUBLIC_HOST` 填主机名或 IP。Caddy 使用 Let's Encrypt 的 `shortlived` 证书配置，为域名或 IP 自动签发并续签证书。防火墙、NAT 或云安全组需要把公网端口转到 Caddy。域名同时发布 A 和 AAAA 时，两条记录都应指向实际可达的入口。 [Let's Encrypt IP 证书](https://letsencrypt.org/2026/01/15/6day-and-ip-general-availability) · [Caddy HTTPS 验证](https://caddyserver.com/docs/automatic-https#acme-challenges)

## 启动

每套部署生成一份独立的 Bearer 密钥。在 `deploy/` 目录执行以下命令。

```sh
install -d -m 700 secrets
if [ ! -e secrets/api-token ]; then
    (umask 077; openssl rand -hex -out secrets/api-token 32)
fi
chmod 0444 secrets/api-token
docker compose up -d --build
docker compose ps
```

宿主上的 `secrets/` 目录仅供部署账号访问。Compose 将密钥文件挂载给非 root 的 Python 容器。Caddy 发布 HTTPS，所有 `/v1/` 数据接口使用 Bearer 认证。`/healthz` 提供公开健康检查。Python 的 8787 端口只在 Compose 内部网络可用。 [Compose 密钥挂载](https://docs.docker.com/compose/how-tos/use-secrets/)

```sh
base_url=https://leaderboard.example.com
curl --fail --silent --show-error "$base_url/healthz"
printf 'header = "Authorization: Bearer %s"\n' "$(cat secrets/api-token)" |
    curl --config - --fail --silent --show-error "$base_url/v1/info"
```

将 `base_url` 改成实际 HTTPS 地址。IPv6 地址在 URL 中保留方括号。`/v1/info` 返回 API 的能力状态。直接请求该路由且省略密钥时应收到 HTTP 401。

## 仅使用 HTTP 的内测部署

固定公网 IPv4 或动态域名均可使用 TCP 8787 直连。以下命令在解压根目录执行。已有密钥文件可以直接通过 `--token-file` 指定。

```sh
install -d -m 700 data deploy/secrets
if [ ! -e deploy/secrets/api-token ]; then
    (umask 077; openssl rand -hex -out deploy/secrets/api-token 32)
fi
python3 run.py --host 0.0.0.0 --port 8787 --allow-non-loopback \
    --db ./data/leaderboard.sqlite3 --token-file ./deploy/secrets/api-token
```

Windows 和 Android 启动器中的自定义服务器地址填写 `http://203.0.113.20:8787` 或 `http://leaderboard.example.com:8787`，替换为实际地址，两端填写服务端密钥。域名的 A 记录应跟随公网 IPv4 更新。跨网直连时，云安全组、防火墙和 NAT 需允许 TCP 8787 到达该主机。HTTP 不需要证书，密钥与对局数据以明文传输，此部署供受控内测使用。

```sh
base_url=http://leaderboard.example.com:8787
curl --fail --silent --show-error "$base_url/healthz"
printf 'header = "Authorization: Bearer %s"\n' "$(cat deploy/secrets/api-token)" |
    curl --config - --fail --silent --show-error "$base_url/v1/info"
```

有密钥时 `/v1/info` 应返回 HTTP 200，省略密钥应返回 401。HTTP 直连版的 SQLite 文件保存在 `data/`，停机备份时保留整个目录，包括设备、识别码与分榜数据。

## 数据与备份

`stats-data` 保存 SQLite，`caddy-data` 保存证书与 ACME 账户。重建容器会继续使用这两个卷。需要做停机备份时，停止 API 容器后复制数据库目录，再启动服务。

```sh
mkdir -p backup
docker compose stop stats
docker compose cp stats:/var/lib/hleig/. ./backup/
docker compose up -d
```

## 使用已有 HTTPS 网关

如果域名由托管平台的 HTTPS 网关提供，或服务器只能出站连接，使用平台入口转发到本机 `127.0.0.1:8787`。在解压目录下启动 Python 服务，沿用平台的证书和公网地址。网关需要转发 `Authorization` 请求头。

```sh
python3 run.py --host 127.0.0.1 --port 8787 \
    --db ./data/leaderboard.sqlite3 --token-file ./deploy/secrets/api-token
```

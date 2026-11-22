# HLEIG 榜单服务部署

部署包包含 Python 榜单 API、SQLite 存储和 Caddy HTTPS 入口。推荐运行环境为安装了 Docker Engine 和 Docker Compose 插件的 Linux 服务器。游戏当前的 Android 验收使用 ReXGlue 进程内 provider。APK 对远程 HTTP 服务的联通、真实成绩上传及冷启动双路径读回仍需单独验收。 [API 说明](../README.zh-CN.md)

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

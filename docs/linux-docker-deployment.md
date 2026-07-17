# Linux Docker 部署

本文适用于把 onlineMINI 部署到已有 Linux 云服务器。参考部署包的安全同步、迁移前备份、持久卷保留和健康验收方式已按本项目架构改写。

## 前提与网络

- Linux x86_64/arm64（所选基础镜像须支持对应架构），Docker Engine 与 Compose v2。
- 云安全组只开放反向代理的 80/443；`public-api` 和 `ops-api` 默认建议绑定宿主机回环地址。
- TLS 由宿主机 Nginx、云负载均衡或网关终止。`ops-api` 只能通过受保护的管理网络访问。
- PostgreSQL 与 Redis 不映射宿主机端口，数据分别保存在 Compose volumes `postgres-data`、`redis-data`。

## 首次部署

```bash
sudo mkdir -p /srv/onlinemini
sudo chown "$USER":"$USER" /srv/onlinemini
cd /srv/onlinemini
# 将部署包上传并解压到这里
cp .env.production.example .env
chmod 600 .env
vi .env
chmod +x scripts/*.sh
bash scripts/docker-deploy-linux.sh
```

`.env` 中必须替换数据库密码和正式 HTTPS 地址。若启用合作接口，还必须设置至少 32 字符的 HMAC secret 和回调域名白名单。生产环境必须保持 `EXTERNAL_CALLBACK_ALLOW_HTTP=false`；程序也会拒绝以开启状态启动生产配置。不要提交或打包真实 `.env`。

首次启动后创建运维凭据，输出的 Token 只显示一次：

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  exec ops-api python -m app.management.bootstrap_ops_credential
```

## 更新已有环境

将新包解压到临时目录，然后同步到长期部署目录。同步会删除已经从新版源码移除的旧文件，但保留服务器上的 `.env` 和 `backups/`：

```bash
cd /tmp/onlinemini-release
bash scripts/sync-to-existing-linux.sh /srv/onlinemini
cd /srv/onlinemini
bash scripts/docker-deploy-linux.sh
```

部署脚本依次校验生产配置、启动依赖、备份 PostgreSQL、构建镜像、执行 Alembic、重建运行服务并等待两个 API healthy。任一步失败都会停止，不会继续发布后续服务。

## 验收与维护

```bash
COMPOSE='docker compose -f docker-compose.yml -f docker-compose.prod.yml'
$COMPOSE ps
curl -fsS http://127.0.0.1:${PUBLIC_API_PORT:-8000}/health/live
curl -fsS http://127.0.0.1:${OPS_API_PORT:-8001}/health/ready
$COMPOSE logs --tail=100 public-api ops-api worker scheduler
```

更新和日常停止都不要执行 `docker compose down -v`，否则会删除数据库与 Redis volumes。数据库备份位于 `backups/deploy-*/postgres-before-deploy.sql.gz`；还原前应先停止 API、worker 和 scheduler，并在独立环境验证备份。

若使用 Nginx，public upstream 指向 `127.0.0.1:8000`，ops upstream 指向 `127.0.0.1:8001`。代理需传递 `Host`、`X-Forwarded-For`、`X-Forwarded-Proto`，并为合作方回调与 HMAC 校验保持服务器 NTP 时间同步。

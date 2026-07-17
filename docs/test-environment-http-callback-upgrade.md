# 测试环境 HTTP 回调兼容升级说明

适用版本：`2026.07.16-http-test.1`

本次升级仅为受控开发/测试环境增加 HTTP 回调兼容能力。HTTPS 仍是默认值，生产环境开启 HTTP 开关时会拒绝启动。

## 1. 本次变更

- `callbackUrl` 的结构校验接受 `http://` 和 `https://`。
- 业务层默认仍只接受 HTTPS；非生产环境显式设置 `EXTERNAL_CALLBACK_ALLOW_HTTP=true` 后才允许 HTTP。
- HTTP 非默认端口必须按 `host:port` 精确加入 `EXTERNAL_CALLBACK_ALLOWED_HOSTS`。
- 回调仍禁止 URL 用户名/密码、fragment、重定向和非公网 DNS/IP，并保留 HMAC-SHA256 签名。
- 数据库迁移版本升级为 `20260716_0002`，只将回调 URL 检查约束从 HTTPS 放宽为 HTTP(S)。

当前联调回调地址：

```text
http://testjzsy.jinxs168.cn:7070/jzsy-uc/external/live/cooperation/result
```

## 2. 升级前备份

进入测试服务器现有 onlineMINI 部署目录，先备份 `.env` 和 PostgreSQL：

```bash
set -euo pipefail
stamp="$(date +%Y%m%d-%H%M%S)"
mkdir -p "backups/$stamp"
cp -a .env "backups/$stamp/.env"
docker compose exec -T postgres sh -c \
  'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "backups/$stamp/onlinemini.dump"
docker compose exec -T postgres sh -c 'pg_restore -l >/dev/null' \
  < "backups/$stamp/onlinemini.dump"
```

不得把现有 `.env` 替换为包内的 `.env.example`。升级包本身不包含真实密钥、蝙妈妈账号或 Token。

## 3. 测试环境配置

在现有 `.env` 中合并以下配置。保留原有白名单项，不要为了添加新地址而删除已有回调主机：

```dotenv
EXTERNAL_CALLBACK_ALLOWED_HOSTS=<现有白名单>,testjzsy.jinxs168.cn:7070
EXTERNAL_CALLBACK_ALLOW_HTTP=true
```

`APP_ENV=production` 或 `APP_ENV=prod` 时不允许上述开关为 `true`。正式上线前必须将回调改为 HTTPS，并恢复 `EXTERNAL_CALLBACK_ALLOW_HTTP=false`。

## 4. 使用 Docker 镜像包升级（推荐）

上传并解压源码包，但保留服务器现有 `.env`。再在新版目录加载镜像包：

```bash
docker load -i onlineMINI-2026.07.16-http-test.1-images-linux-amd64.tar.gz
docker compose stop public-api ops-api worker scheduler
docker compose run --rm migrate
docker compose up -d --no-build --force-recreate public-api ops-api worker scheduler
```

若只上传源码包，则把最后一步换为：

```bash
docker compose build migrate public-api ops-api worker scheduler
docker compose run --rm migrate
docker compose up -d --no-build --force-recreate public-api ops-api worker scheduler
```

## 5. 升级后验证

```bash
docker compose ps
curl -fsS http://127.0.0.1:8000/health/live
docker compose exec -T public-api python -c \
  "from app.config import get_settings; s=get_settings(); print({'enabled': s.external_cooperation_enabled, 'allow_http': s.external_callback_allow_http, 'allowlisted': 'testjzsy.jinxs168.cn:7070' in s.external_callback_host_allowlist})"
docker compose exec -T public-api alembic current
```

期望结果：

- `public-api` 和 `ops-api` 为 `healthy`，worker/scheduler 为运行状态。
- `/health/live` 返回 `{"status":"ok"}`。
- 安全配置输出为 `enabled=true`、`allow_http=true`、`allowlisted=true`。
- Alembic 版本为 `20260716_0002`。
- 重发之前因 HTTP URL 被拒绝的 `CLAIMED` 事件时，必须使用新的 HMAC 时间戳和 nonce；原 `eventId` 因 `422` 未落库，可保持不变。

## 6. 回滚

应用回滚前先停止新的 HTTP 任务提交。旧应用镜像可在保留 `20260716_0002` 数据库迁移的情况下运行，但不会处理已存入的 HTTP 回调。如必须数据库降级，须先确认数据库中不存在 `http://` 回调记录，再执行：

```bash
docker compose run --rm migrate alembic downgrade 20260714_0001
```

数据库降级对存在 HTTP 记录的环境会安全失败，不会静默删除数据。

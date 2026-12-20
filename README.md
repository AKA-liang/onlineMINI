# onlineMINI

onlineMINI 是一个独立的 API-only 日级履约验证组件。合作方按达人推送活动任务，组件从领取起按北京时间自然日滚动拉取蝉妈妈全部商品分页，只用抖音原始 `product_id` 字符串精确匹配，并将全部终态可靠回调给合作方。

项目不依赖其他业务项目或终端采集链路。PostgreSQL 是业务事实源；Redis 仅用于 Celery、限流、Token 与短期状态。

## 运行逻辑

1. 公网 API 接收并可靠落库 `CLAIMED`、`CANCELLED`、`WINDOW_EXTENDED` 事件。
2. 同一 `externalActivityId` 的达人归入同一活动；商品、日期和时区必须一致。
3. 领取时若已有历史完整自然日可查则立即首扫；否则等待次日，北京时间每天 `09:00` 查询活动范围与前 7 个完整自然日的交集。
4. 每次完整扫描和证据持续保留，长活动通过每日窗口并集累计覆盖；任一完整或部分扫描精确命中目标 `product_id` 即结算 `COMPLETED` 并退出轮询池。
5. 结束日次日执行最后一轮；只有累计完整扫描连续覆盖整个验证窗口且始终未命中，才结算 `NOT_COMPLETED`。
6. 活动结束后 48 小时仍无法获得完整覆盖时结算 `UNRESOLVED`，绝不把接口异常、达人未覆盖或分页不完整误判为未完成。
7. `COMPLETED`、`NOT_COMPLETED`、`UNRESOLVED`、`CANCELLED` 均生成版本化结果并异步回调。

## Docker 服务

| 服务 | 用途 | 默认暴露 |
|---|---|---|
| `postgres` | PostgreSQL 16 业务事实源 | 仅 Compose 内网 |
| `redis` | Celery、限流、Token 和短期状态 | 仅 Compose 内网 |
| `migrate` | 启动前执行 Alembic 迁移 | 一次性任务 |
| `public-api` | 合作方事件接收与状态查询 | `0.0.0.0:8000` |
| `ops-api` | 私网运维、证据、重试和指标 | `127.0.0.1:8001` |
| `worker` | 扫描、结算与回调异步任务 | 仅 Compose 内网 |
| `scheduler` | 状态推进、扫描、租约恢复和保留策略 | 仅 Compose 内网 |

## 启动

要求 Docker Compose；本地开发后端要求 Python 3.12。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
# 在 .env 或秘密管理系统中配置蝉妈妈账号、合作方 HMAC 和回调白名单。
docker compose config --quiet
docker compose up --build -d
docker compose ps
docker compose logs -f public-api ops-api worker scheduler
```

开发环境可访问：

- 公网 OpenAPI：`http://localhost:8000/docs`
- 私网运维 OpenAPI：`http://localhost:8001/docs`
- 存活探针：`GET /health/live`
- 私网就绪探针：`GET http://localhost:8001/health/ready`
- 局域网调用使用部署机实际地址，例如 `http://192.0.2.10:8000`。示例地址需替换，运维端口仅供本机访问。
- 完整调用、HMAC 示例和防火墙检查见 [Base URL 与局域网调用](docs/base-url-and-lan-access.md)

生产环境不会暴露动态 OpenAPI。静态版本化规范位于 `docs/`。

首次部署后显式创建运维凭据，明文 Token 只显示一次：

```powershell
docker compose exec ops-api python -m app.management.bootstrap_ops_credential
```

妥善保存输出，随后从部署环境移除任何人工指定的 `BOOTSTRAP_OPS_CREDENTIAL_SECRET`。组件不会自动创建交互式用户，运维调用只使用可撤销 API Key。

## API

公网合作接口使用原始请求字节 HMAC-SHA256 鉴权：

- `POST /api/v1/external/live-cooperations/events`
- `GET /api/v1/external/live-cooperations/{cooperationId}/kols/{kolId}`
- 请求头：`X-JZSY-App-Id`、`X-JZSY-Timestamp`、`X-JZSY-Nonce`、`X-JZSY-Sign`

私网运维接口使用可撤销 Bearer API Key，提供任务、扫描证据、扫描重试、回调死信重放、蝉妈妈账号健康、人工裁决、凭据管理与 `/metrics`。写操作要求 `Idempotency-Key` 和操作原因，并写入不可删除的审计记录。

所有商品、合作单和达人 ID 必须作为 JSON 字符串传输；禁止把 19 位商品 ID 转换为 JSON Number、浮点数或科学计数法。

## 蝉妈妈账号池

启用历史商品查询并通过秘密管理系统注入账号池：

```dotenv
CHANMAMA_HISTORY_CALLS_ENABLED=true
CHANMAMA_ACCOUNTS_JSON=[{"accountId":"cm-01","username":"<username>","password":"<password>","enabled":true,"credentialVersion":1,"maxQps":2.0,"maxConcurrency":2}]
```

- `accountId` 必须稳定且唯一；生产建议至少两个启用账号。
- 修改密码时递增 `credentialVersion`，然后滚动重启后端服务，避免复用旧 Token。
- 每个账号拥有独立 Token、刷新锁、QPS/并发限制、冷却和健康状态。
- 分页中途发生认证、限流或网络故障时，当前账号进入冷却，备用账号从第一页重新扫描。
- 零账号或全部账号不可用不会让 API 就绪探针失败，但任务最终只能产生 `UNRESOLVED`。

## 外部合作配置

外部集成默认关闭。联调前至少配置：

```dotenv
EXTERNAL_COOPERATION_ENABLED=true
EXTERNAL_COOPERATION_APP_ID=<partner-app-id>
EXTERNAL_COOPERATION_APP_SECRET=<at-least-32-random-characters>
EXTERNAL_CALLBACK_ALLOWED_HOSTS=callback.example.com
# 仅测试/开发可开启；生产环境必须保持 false。
EXTERNAL_CALLBACK_ALLOW_HTTP=false
```

回调默认仅允许白名单中的 HTTPS 主机。受控测试环境确需 HTTP 时，必须同时设置 `EXTERNAL_CALLBACK_ALLOW_HTTP=true`，并在 `EXTERNAL_CALLBACK_ALLOWED_HOSTS` 中精确写入 `host:port`；生产环境禁止开启。所有回调均不跟随重定向，并执行 DNS/IP 安全校验。密钥轮换时可短期配置 `EXTERNAL_COOPERATION_PREVIOUS_APP_SECRET`；入站同时接受新旧密钥，出站只使用当前密钥。

不要把真实账号、密码、Token、HMAC secret 或运维 API Key 提交到仓库。生产必须使用 TLS、强数据库凭据和秘密管理系统，并保持 `ops-api` 仅私网可达。

## 文档

- [Base URL 与局域网调用](docs/base-url-and-lan-access.md)
- [测试环境 HTTP 回调兼容升级](docs/test-environment-http-callback-upgrade.md)
- [合作方接口说明](docs/external-cooperation-api.md)
- [合作方交付版接口文档](docs/shijie-live-cooperation-api-v1.0.0.md)
- [公网 OpenAPI 1.0.0](docs/external-cooperation-v1.0.0.json)
- [私网运维接口](docs/operations-api.md)
- [私网 OpenAPI 1.0.0](docs/operations-v1.0.0.json)
- [系统架构](docs/architecture.md)
- [蝉妈妈账号池](docs/chanmama-account-pool.md)
- [生产准入](docs/production-readiness.md)
- [项目完整说明](docs/project-overview.md)

## 质量检查

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
ruff check .
mypy app
python -m pytest -q -rs
```

上述命令在仓库根目录的 PowerShell 中开始执行。未设置 `TEST_DATABASE_URL` 时，独立 PostgreSQL 用例会显示为跳过。要运行这些测试，请按[集成测试说明](backend/tests/README.md)准备使用 `postgresql+asyncpg` 驱动、库名以 `onlinemini_test_` 开头的测试库。常规 `DATABASE_URL` 不会自动启用这些用例。

### 提交检查和 PostgreSQL 验收

[提交检查](.github/workflows/ci.yml) 在 push 和拉取请求时运行。工作目录是 `backend/`，使用 Python 3.12、PostgreSQL 16 和 Redis 7.4。安装开发依赖后先用 `alembic upgrade head` 验证空库迁移，再依次执行 Ruff、mypy 和 pytest。只在独立的空库上复现迁移，避免改动业务表。

| 现象 | 优先核对 |
| --- | --- |
| 迁移无法连接 | `DATABASE_URL_SYNC` 使用 psycopg，`DATABASE_URL` 使用 asyncpg，核对两者的主机、端口和数据库 |
| 队列或缓存连接失败 | Redis 服务是否就绪，`REDIS_URL`、`CELERY_BROKER_URL`、`CELERY_RESULT_BACKEND` 是否指向各自的测试库编号 |
| 测试提示需要独立 PostgreSQL | 查看 `pytest -rs` 的跳过原因。普通迁移配置与 `TEST_DATABASE_URL` 分开管理 |
| 只有容量用例跳过 | 确认本次是否计划跑 2,000 条任务，只有明确打开 `RUN_LOAD_TEST=1` 才会运行 |

要验证完整合作流程，在另一个终端按[数据库测试说明](backend/tests/README.md)启动临时容器，等待数据库就绪，在测试终端的 `backend/` 目录设置专用连接，先执行 `python -m pytest -m integration -rs`。如需连同容量场景复测，执行以下命令。

```powershell
$env:RUN_LOAD_TEST = '1'
try {
    python -m pytest -rs
} finally {
    Remove-Item Env:RUN_LOAD_TEST
}
```

容量用例核对 20 场活动、100 名达人形成的 2,000 条任务是否合并为 100 次扫描，结果与待回调数量是否一致。测试用事务回滚。确认没有意外跳过后，关闭一次性数据库。此处只验证本地任务和回调领取，不向真实合作方发送回调。

当前数据库基线只包含活动、达人、日级扫描证据、外部合作、运维凭据和审计相关的 19 张表。

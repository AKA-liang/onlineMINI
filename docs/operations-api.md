# onlineMINI 私网运维接口 v1.0.0

运维接口由独立 `ops-api` 服务提供，只允许从管理网络访问，不得通过公网网关暴露。Base URL 由各环境 `OPS_API_BASE_URL` 配置。

## 鉴权与通用规则

请求使用 `Authorization: Bearer om_<prefix>.<secret>`。密钥仅在首次签发时返回，数据库只保存 scrypt 摘要，可随时撤销。

权限：

| Scope | 能力 |
|---|---|
| `ops:read` | 总览、任务、扫描、回调、账号健康及 `/metrics` |
| `ops:history:retry` | 手工重试不完整扫描 |
| `ops:callbacks:replay` | 重放最新版本的死信回调 |
| `ops:adjudicate` | 人工裁决并产生版本化更正 |
| `ops:credentials:manage` | 签发、查看和撤销运维密钥 |

所有写请求必须包含 `Idempotency-Key`，正文必须包含非空 `reason`。幂等键在“调用凭据 + 操作 + key”范围内唯一；相同请求返回原结果，不同请求内容冲突。每次写操作记录不可删除审计。

## 接口清单

| 方法与路径 | Scope | 说明 |
|---|---|---|
| `GET /api/v1/ops/overview` | `ops:read` | 任务、扫描和回调计数 |
| `GET /api/v1/ops/tasks` | `ops:read` | 按状态、外部活动分页查询任务 |
| `GET /api/v1/ops/tasks/{taskId}` | `ops:read` | 单任务当前结论和数据质量 |
| `GET /api/v1/ops/scans` | `ops:read` | 按状态、达人分页查询扫描 |
| `GET /api/v1/ops/scans/{scanId}` | `ops:read` | 分页记录、商品证据和消费者 |
| `POST /api/v1/ops/scans/{scanId}/retry` | `ops:history:retry` | 重试失败/部分/过期租约扫描 |
| `GET /api/v1/ops/callbacks` | `ops:read` | 回调投递列表 |
| `GET /api/v1/ops/callbacks/{deliveryId}` | `ops:read` | 载荷及每次尝试详情 |
| `POST /api/v1/ops/callbacks/{deliveryId}/replay` | `ops:callbacks:replay` | 重放死信；禁止重放已被高版本替代的结论 |
| `GET /api/v1/ops/providers/chanmama/accounts` | `ops:read` | 启用、冷却、认证阻断状态 |
| `POST /api/v1/ops/members/{memberId}/adjudications` | `ops:adjudicate` | `COMPLETED/NOT_COMPLETED/EXEMPT` 裁决 |
| `POST /api/v1/ops/credentials` | `ops:credentials:manage` | 签发密钥 |
| `GET /api/v1/ops/credentials` | `ops:credentials:manage` | 查询密钥元数据，不返回 secret |
| `POST /api/v1/ops/credentials/{id}/revoke` | `ops:credentials:manage` | 撤销密钥，禁止当前密钥自撤销 |
| `GET /health/live` | 无 | 进程存活 |
| `GET /health/ready` | 无 | PostgreSQL 和 Redis 就绪；蝉妈妈可用性不是重启门槛 |
| `GET /metrics` | `ops:read` | Prometheus 文本指标 |

所有列表默认每页 100 条、最大 500 条，使用 `limit/offset`。响应和错误结构以 `operations-v1.0.0.json` 为准。

## 初始密钥

迁移完成后显式执行一次，服务启动不会自动生成密钥：

```powershell
$env:BOOTSTRAP_OPS_CREDENTIAL_NAME='liangtao-ops'
$env:BOOTSTRAP_OPS_CREDENTIAL_SCOPES='ops:read,ops:history:retry,ops:callbacks:replay,ops:adjudicate,ops:credentials:manage'
python -m app.management.bootstrap_ops_credential
```

如未提供 `BOOTSTRAP_OPS_CREDENTIAL_SECRET`，命令生成随机 secret 并只在标准输出显示一次。保存到秘密管理系统后立即清除 bootstrap 环境变量。不得使用原浏览器账号密码作为 API secret。

## 蝉妈妈账号维护

账号由部署秘密 `CHANMAMA_ACCOUNTS_JSON` 提供，修改后滚动重启 `ops-api`、`worker` 和 `scheduler`，无需数据库迁移。每项包括稳定 `accountId`、`username`、`password`、`enabled`、`credentialVersion`、`maxQps` 和 `maxConcurrency`。密码变化时递增 `credentialVersion`，使旧 Token 命名空间失效。

`AUTH_BLOCKED`（验证码、冻结、密码失效）需要人工处理；认证错误、429 和网络异常会自动冷却、切换账号并从第一页重新扫描。

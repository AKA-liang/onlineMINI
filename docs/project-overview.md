# onlineMINI 项目介绍

> 版本：1.0.0  
> 运行模式：API-only 蝉妈妈自然日商品履约验证  
> 时间口径：Asia/Shanghai

## 项目定位

onlineMINI 是一个独立部署的履约验证组件。合作方按达人推送活动任务，组件从领取起按北京时间自然日滚动获取蝉妈妈全部商品分页，用抖音原始 `product_id` 字符串精确匹配，并通过版本化回调返回最终结论。

项目不提供运营网页，不依赖原 `online` 或 `shuju2` 项目，不连接手机、安卓、Frida、抖音网页或直播间，也不判断真实开播时间。`shuju2` 只作为早期蝉妈妈接口研究参考。

## 运行流程

1. 合作方通过 HMAC 接口逐达人发送 `CLAIMED`，用 `externalActivityId` 将达人归入同一活动。
2. public-api 校验签名、时间戳、nonce、字段和业务冲突，将事件、活动、成员及合作任务原子落库，返回 `202`。
3. 领取时已有历史完整自然日可查则立即建立首个共享扫描；开始日期为今天时等待次日。scheduler 在北京时间每天 `09:00` 后补偿调度尚未完成的任务。
4. 每轮查询活动日期与前 7 个完整自然日的交集；worker 严格搜索抖音号，并抓取商品分析接口声明的全部页。
5. 任意合法页精确命中目标 `product_id` 时立即完成并退出轮询池；部分分页只能支持正向证据，不能支持否定结论。
6. 完整扫描区间和证据持续保留。长活动依靠每日滚动窗口的并集累计覆盖，不会只依赖最后 7 天。
7. 结束日次日执行最后一轮；只有累计完整区间连续覆盖整个验证窗口且始终未命中，才判定 `NOT_COMPLETED`。
8. 结束后 48 小时仍未完整覆盖、达人未收录或接口持续异常，判定 `UNRESOLVED`，不得自动视为未完成。
9. 终态和回调投递在同一数据库事务中创建。合作方按 `eventId + resultVersion` 幂等处理；人工更正发送更高版本的 `RESULT_CORRECTED`。

## 状态与证据

活动状态：

```text
SCHEDULED → ACTIVE → SETTLING → FINISHED
                         └────→ CANCELLED
```

成员状态：`PENDING、VERIFYING、COMPLETED、NOT_COMPLETED、UNRESOLVED、CANCELLED、EXEMPT`。

数据质量：

- `GOOD`：结论来自完整、契约有效的数据。
- `DEGRADED`：正向命中来自部分分页，或最终因覆盖不足无法确认。

商品 ID 始终作为十进制字符串保存。禁止科学计数法、浮点转换、`promotion_id` 和名称模糊匹配。窗口级数据无法证明商品出现在哪一天时，回调 `evidenceDate` 保持 `null`。

## 系统组成

| 服务 | 职责 |
|---|---|
| `public-api` | 合作事件接收和签名状态查询 |
| `ops-api` | 私网任务、扫描、证据、回调、账号、裁决和凭据运维 |
| `worker` | 蝉妈妈全分页扫描、匹配和回调发送 |
| `scheduler` | 状态推进、扫描调度、租约恢复、结算和保留策略 |
| PostgreSQL | 唯一业务事实源 |
| Redis | Celery、Token、刷新锁、账号冷却、并发/QPS 限制 |

部署不包含前端、Nginx、MinIO、手机网关或浏览器自动化。

## 蝉妈妈自维护

- 多账号使用稳定 `accountId` 路由，Token 和 client-id 按 `credentialVersion` 隔离。
- Token 提前刷新，401/403 强制重登，Redis 锁阻止多 worker 同时刷新。
- 分页中途认证、429 或网络失败时冷却当前账号，换账号并从第一页重扫。
- 每账号执行分布式并发、QPS、`Retry-After` 和随机抖动退避。
- 每页续租；scheduler 回收过期扫描，generation/token 阻止旧 worker 迟到回写。
- 验证码、冻结和密码过期进入 `AUTH_BLOCKED`，需要人工处理。

## 接口与安全

公网只提供外部事件和状态查询，使用原始请求字节 HMAC-SHA256、五分钟时间窗和持久 nonce 防重放。密钥轮换期入站接受当前/上一版密钥，回调只用当前密钥。

私网 ops-api 使用可撤销、按 scope 限权的 Bearer API Key。没有用户、密码、TOTP、Cookie Session 或 CSRF。所有运维写操作要求 `Idempotency-Key` 和原因，并写入不可删除审计。

文档入口：

- [合作接口说明](external-cooperation-api.md)
- [公网 OpenAPI](external-cooperation-v1.0.0.json)
- [私网运维接口](operations-api.md)
- [私网 OpenAPI](operations-v1.0.0.json)
- [合作方交付摘要](shijie-live-cooperation-api-v1.0.0.md)
- [架构说明](architecture.md)
- [生产准入](production-readiness.md)

## 已知边界

- 自然日数据无法证明真实开播、上架或小时级时间。
- 开始日领取前的商品也可能计入，合作方必须接受该业务口径。
- `UNRESOLVED` 代表证据不足，不代表达人未履约。
- `AUTH_BLOCKED` 无法通过软件自动绕过，需要人工恢复账号。
- 当前外部集成默认关闭；新密钥、回调白名单和环境 Base URL 配置完成后才能启用。

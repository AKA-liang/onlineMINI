# API-only 日级履约架构

onlineMINI 运行时完全独立，不依赖 `online`、`shuju2`、手机、安卓、Frida 或抖音网页。`shuju2` 只曾作为蝉妈妈接口行为的研究参考，不是运行依赖。

```mermaid
flowchart LR
    P[合作方] -->|HMAC 事件/查询| A[public-api]
    A --> DB[(PostgreSQL)]
    S[scheduler] --> DB
    W[worker] --> DB
    W --> C[蝉妈妈 API]
    W --> R[(Redis 队列/锁/限流/Token)]
    W -->|版本化终态回调| P
    O[管理网络] -->|Bearer 运维 API| OA[ops-api]
    OA --> DB
    OA --> R
```

PostgreSQL 是唯一业务事实源；Redis 只承载 Celery、分布式锁、短期 Token、账号冷却和限流。回调投递表本身是可靠任务事实，不依赖通用 outbox。

合作事件按 `externalActivityId` 建立活动，通过 `(appId, cooperationId, kolId)` 建立达人任务。相同达人和日期窗口共享一次蝉妈妈全分页扫描，各活动商品由扫描消费者分别精确匹配。

领取时若已有历史完整自然日可查就立即首扫；之后北京时间每天 `09:00` 查询活动范围与前 7 个完整自然日的交集。完整扫描区间作为累计覆盖账本长期保留，因而任意长度活动都由每日窗口并集覆盖。正向命中立即完成；部分分页只能提供正向降级证据，不能产生否定结论。结束日次日最后一轮后，只有累计完整区间连续覆盖整个验证窗口才可 `NOT_COMPLETED`；结束后 48 小时仍无法完整覆盖则 `UNRESOLVED`。

部署只包含 PostgreSQL、Redis、migrate、public-api、ops-api、worker 和 scheduler。公网 API 与私网运维 API 使用不同 ASGI 入口和 OpenAPI，不共享路由。

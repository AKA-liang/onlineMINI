# 生产准入清单

- 轮换旧文档中出现过的共享密钥；秘密文件和 OpenAPI 不得包含真实密码、Token 或 secret。
- 核对容器秘密最小暴露范围：蝉妈妈凭据仅进入 `worker/ops-api`，合作方 HMAC 仅进入 `public-api/worker`，一次性 bootstrap secret 仅进入 `ops-api`。
- 配置公网/私网 Base URL、当前 HMAC 密钥、可选上一版密钥和回调 HTTPS 域名白名单，并确认 `EXTERNAL_CALLBACK_ALLOW_HTTP=false`。
- 至少配置一个蝉妈妈账号；建议两个以上。零账号或全部阻断不影响 API readiness，但任务最终只能 `UNRESOLVED`。
- 从空库执行基线迁移，完成 `pg_dump -Fc` 备份恢复演练。
- 显式创建并安全保存首个运维 API Key；确认浏览器用户、TOTP、Cookie、CSRF 均不存在。
- 通过固定 HMAC 向量、19 位字符串 ID、事件幂等/冲突、四种终态、结果更正和回调 ACK 测试。
- 通过动态分页、分页中途 401/429/超时切号、租约回收及旧 fencing token 拒写测试。
- 使用真实 PostgreSQL、Redis、Celery 和模拟回调方完成端到端测试。
- 对 2,000 个任务、共享扫描、死信积压执行负载和长稳测试。
- 告警至少覆盖认证阻断、429、分页不完整率、扫描积压、过期租约、回调死信和结算超时。

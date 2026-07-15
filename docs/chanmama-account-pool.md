# 蝉妈妈账号池与自维护

组件为每个稳定 `accountId + credentialVersion` 维护隔离的 Token、client-id、刷新锁、限流和健康状态。Token 提前刷新；401/403 触发强制重登；同一账号仅允许一个 worker 刷新。

分页任意位置出现认证、429 或网络故障时，当前账号进入对应冷却，任务换下一个账号并从第一页重新扫描，避免跨账号拼接出虚假的“完整分页”。合法的部分商品行可用于精确正向匹配，但整个扫描保持 `PARTIAL/DEGRADED`，不得形成未完成结论。

每账号执行 Redis 并发信号量、QPS 间隔、`Retry-After` 和带随机抖动的退避。worker 每页续租；scheduler 回收过期 `RUNNING` 扫描，generation/token 阻止崩溃 worker 的迟到回写。

验证码、冻结和密码过期归为 `AUTH_BLOCKED`，需要人工处理。账号健康可从私网接口和 Prometheus 指标查看，绝不输出用户名、密码或 Token。

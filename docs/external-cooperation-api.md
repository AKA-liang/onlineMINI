# onlineMINI 外部合作接口 v1.0.0

onlineMINI 是独立的蝉妈妈日级商品履约验证组件。合作方提供活动、合作单、达人抖音号、原始 `product_id` 和北京时间自然日窗口；组件可靠接收后异步扫描并回传全部终态。

## 1. 地址与传输

| 环境 | Base URL |
|---|---|
| 本机开发 | `http://127.0.0.1:8000` |
| 当前局域网验证 | `http://192.168.168.157:8000`（2026-07-15 实测，IP 可能变化） |
| 测试 | 由测试环境 `PUBLIC_API_BASE_URL` 配置并在联调时提供 |
| 预发 | 由预发环境 `PUBLIC_API_BASE_URL` 配置并在联调时提供 |
| 生产 | 由生产环境 `PUBLIC_API_BASE_URL` 配置并在上线前提供 |

完整 URL 拼接、局域网连通检查和可复制的 PowerShell HMAC 示例见 [Base URL 与局域网调用](base-url-and-lan-access.md)。受控本机和局域网开发验证可临时使用 HTTP；测试、预发和生产合作接入只允许 HTTPS。

所有业务 ID 都是 JSON 字符串，尤其是 19 位商品 ID，禁止作为 JSON Number、Excel 数值或科学计数法传输。

公网仅提供：

- `POST /api/v1/external/live-cooperations/events`
- `GET /api/v1/external/live-cooperations/{cooperationId}/kols/{kolId}`
- `GET /health/live`（不含业务信息）

## 2. HMAC-SHA256 鉴权

每个请求必须带：

- `X-JZSY-App-Id`
- `X-JZSY-Timestamp`：Unix 秒，允许服务器时间前后 300 秒
- `X-JZSY-Nonce`：8–128 个可打印 ASCII 字符，同一 App ID 下不可复用
- `X-JZSY-Sign`：64 位小写十六进制 HMAC

签名原文严格为：

```text
appId + "\n" + timestamp + "\n" + nonce + "\n" + rawRequestBody
```

必须对实际发送的原始请求字节签名，不得对重新序列化后的 JSON 签名。GET 请求的 `rawRequestBody` 为空字节。

固定测试向量（仅用于验签测试，不是环境密钥）：

```text
secret    = test-secret-0123456789abcdef-0123456789
appId     = partner-test
timestamp = 1784023200
nonce     = fixed-nonce-20260714
body      = {"eventId":"evt-001","eventType":"CLAIMED"}
signature = 31fdc5c22559f01478ba15bc291b7f8b857348a22418ddce5a18f5e25a030d49
```

密钥轮换期间，入站请求同时接受当前密钥和上一版密钥；组件回调只使用当前密钥。上一版密钥完成切换后必须移除。

## 3. 领取、取消与延期

### 3.1 领取达人任务

```http
POST /api/v1/external/live-cooperations/events
Content-Type: application/json
```

```json
{
  "eventId": "evt-20260714-0001",
  "eventType": "CLAIMED",
  "externalActivityId": "ACT20260714001",
  "cooperationId": "10001",
  "kolId": "20001",
  "douyinAccount": "dyxxxxxxxx",
  "goodsId": "3827976174177484956",
  "verificationStartDate": "2026-07-14",
  "verificationEndDate": "2026-07-16",
  "timezone": "Asia/Shanghai",
  "claimedAt": "2026-07-14T10:00:00+08:00",
  "callbackUrl": "https://callback.example.com/jzsy-uc/external/live/cooperation/result"
}
```

规则：

- 唯一业务键为 `(appId, cooperationId, kolId)`。
- 同一个 `externalActivityId` 的 `goodsId`、日期窗口和时区必须相同。
- `douyinAccount` 是查询身份，`kolId` 仅是合作方内部标识。
- `goodsId` 必须等于抖音原始 `product_id`，只做规范化后的精确相等匹配。
- `claimedAt` 仅用于审计；自然日窗口是结算依据，因此开始日 `claimedAt` 前的数据也可能被计入。
- 可选 `listenDurationDays` 只为旧协议兼容，不参与结算，也不参与不可变业务哈希。
- 活动结束后 48 小时内仍可领取并立即扫描；超过 48 小时仍可靠接收，但结论为 `UNRESOLVED`。
- `callbackUrl` 必须是已配置白名单内的 HTTPS 主机，不接受重定向。

可靠持久化后返回 `202 Accepted`；相同 `eventId` 和相同内容重放返回 `200` 及 `Idempotent-Replay: true`。两者都不代表验证已完成。

```json
{
  "receiptId": "0df32990-f4a1-4fa6-a8ca-2bdace4bb0e0",
  "eventId": "evt-20260714-0001",
  "eventType": "CLAIMED",
  "status": "APPLIED",
  "cooperationTaskId": "58205b45-3889-4f12-977a-35f90b89daee",
  "acceptedAt": "2026-07-14T02:00:01Z"
}
```

### 3.2 取消

```json
{
  "eventId": "evt-20260714-0002",
  "eventType": "CANCELLED",
  "externalActivityId": "ACT20260714001",
  "cooperationId": "10001",
  "kolId": "20001",
  "cancelledAt": "2026-07-14T15:00:00+08:00",
  "reason": "合作取消"
}
```

取消应用后产生 `CANCELLED` 终态回调。已经终态的合作任务不能取消。

### 3.3 延长窗口

```json
{
  "eventId": "evt-20260714-0003",
  "eventType": "WINDOW_EXTENDED",
  "externalActivityId": "ACT20260714001",
  "verificationEndDate": "2026-07-18",
  "extendedAt": "2026-07-16T12:00:00+08:00",
  "reason": "活动延期"
}
```

只允许延长结束日期；产生任何终态后不能再延期。商品、达人或开始日期错误必须取消旧任务并创建新任务。

## 4. 状态查询

```http
GET /api/v1/external/live-cooperations/10001/kols/20001
```

响应包括任务当前状态、最新结果及其回调投递状态。该接口同样需要对空请求体进行 HMAC 签名，用于双方对账和回调丢失恢复。

## 5. 终态回调

组件向领取事件中的白名单 `callbackUrl` 发送：

```json
{
  "eventId": "result-4ec85eb2-1d6b-4bf5-98db-84a978af13ea",
  "eventType": "RESULT_FINALIZED",
  "resultVersion": 1,
  "externalActivityId": "ACT20260714001",
  "cooperationId": "10001",
  "kolId": "20001",
  "goodsId": "3827976174177484956",
  "result": "COMPLETED",
  "verificationStartDate": "2026-07-14",
  "verificationEndDate": "2026-07-16",
  "evidenceDate": null,
  "verifiedAt": "2026-07-17T01:30:00Z",
  "evidenceSource": "CHANMAMA_DAILY_PRODUCTS",
  "dataQuality": "GOOD",
  "reasonCode": "PRODUCT_ID_MATCHED"
}
```

`evidenceDate` 只有数据源能精确定位到单日时才有值；窗口级证据不得伪造日期。当前数据源不提供真实开播时间，因此协议不包含 `liveStartTime`。

终态语义：

| 组件结果 | 语义 | 合作方建议映射 |
|---|---|---|
| `COMPLETED` | 完整或降级正向证据精确命中 `product_id` | `WAIT_SETTLE` |
| `NOT_COMPLETED` | 至少两次完整全分页未命中，且最后一次不早于结束后 24 小时 | `NOT_DELIVERED` |
| `UNRESOLVED` | 截止结束后 48 小时仍未获得完整覆盖 | `REVIEW_REQUIRED` |
| `CANCELLED` | 合作任务已取消 | `CANCELLED` |

`UNRESOLVED` 不得自动作为未完成。人工裁决改变结论时发送 `RESULT_CORRECTED`，同一任务的 `resultVersion` 严格递增；合作方必须按 `(eventId, resultVersion)` 幂等接收，并只应用最高版本。

回调使用与入站相同的四个 HMAC 请求头。成功标准为 HTTP `2xx` 且 JSON 正文 `code=0`。失败后按 30 秒、2 分钟、10 分钟、30 分钟、2 小时、6 小时、24 小时重试，随后进入死信等待运维重放。

## 6. HTTP 错误

| 状态 | 含义 |
|---|---|
| `400` | URL、业务字段或业务操作非法 |
| `401` | App ID、时间戳、nonce 格式或签名无效 |
| `404` | 活动或合作任务不存在 |
| `409` | nonce 重放、eventId 冲突或不可变数据冲突 |
| `422` | JSON 类型或请求结构不符合协议；该阶段不会消耗 nonce |
| `503` | 外部合作集成尚未启用 |

通过模型校验后，即使后续业务校验返回错误，nonce 也已被消费；修正请求必须使用新 nonce。

## 7. 与旧协议的差异

- 新增 `eventId`、`eventType`、`externalActivityId`、`douyinAccount`、明确的开始/结束日期和时区。
- 所有 ID 从 Long/Number 改为字符串。
- `listenDurationDays` 不再决定窗口。
- 从只回调成功改为回调四种终态。
- 删除无法由日级数据证明的 `liveStartTime`。
- 新增状态查询、结果版本、更正、HMAC nonce 防重和 callback 域名白名单。

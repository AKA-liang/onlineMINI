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

完整 URL 拼接、局域网连通检查和可复制的 PowerShell HMAC 示例见 [Base URL 与局域网调用](base-url-and-lan-access.md)。受控开发/测试环境的入站 Base URL 和出站回调可按部署约定临时使用 HTTP；生产环境必须使用 HTTPS。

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
- `callbackUrl` 默认必须是已配置白名单内的 HTTPS 地址，不接受重定向。受控测试环境只有在服务端显式开启 `EXTERNAL_CALLBACK_ALLOW_HTTP=true` 时才接受 HTTP；若使用非默认端口，白名单必须精确包含 `host:port`。生产环境始终禁止 HTTP。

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

领取响应字段：

| 字段 | 类型 | 含义 |
|---|---|---|
| `receiptId` | string (UUID) | onlineMINI 生成的入站事件回执 ID，用于双方定位本次接收记录。 |
| `eventId` | string | 原样返回请求中的事件唯一编号。 |
| `eventType` | string | 本次接收的事件类型。 |
| `status` | string | 入站事件应用状态；`APPLIED` 只表示事件已可靠落库并应用，不表示履约完成。 |
| `cooperationTaskId` | string / null | onlineMINI 内部任务 UUID；不直接对应合作方业务 ID。活动级延期等未绑定单任务的事件可为 `null`。 |
| `acceptedAt` | string (date-time) | onlineMINI 接收并持久化事件的 UTC 时间。 |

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

验证中的响应示例：

```json
{
  "task": {
    "id": "58205b45-3889-4f12-977a-35f90b89daee",
    "appId": "partner-app",
    "externalActivityId": "ACT20260714001",
    "cooperationId": "10001",
    "kolId": "20001",
    "douyinAccount": "dyxxxxxxxx",
    "goodsId": "3827976174177484956",
    "verificationStartDate": "2026-07-14",
    "verificationEndDate": "2026-07-16",
    "timezone": "Asia/Shanghai",
    "claimedAt": "2026-07-14T02:00:00Z",
    "status": "VERIFYING",
    "currentResultVersion": 0,
    "activityId": "6b2907d7-8151-4860-aa84-4c816f5e77aa",
    "activityMemberId": "ff92fa94-5abf-40f0-a81e-5647d291516f",
    "cancelledAt": null,
    "cancellationReason": null,
    "lastResultAt": null,
    "createdAt": "2026-07-14T02:00:01Z",
    "updatedAt": "2026-07-14T02:00:01Z"
  },
  "progress": {
    "phase": "WAITING_NEXT_POLL",
    "beijingToday": "2026-07-15",
    "queryableThroughDate": "2026-07-14",
    "nextPollAt": "2026-07-16T01:00:00Z",
    "finalPollAt": "2026-07-17T01:00:00Z",
    "scanCount": 1,
    "completeScanCount": 1,
    "lastScanStatus": "SUCCEEDED",
    "lastScanQueryStartDate": "2026-07-14",
    "lastScanQueryEndDate": "2026-07-14",
    "lastScanStartedAt": "2026-07-15T02:00:02Z",
    "lastScanFinishedAt": "2026-07-15T02:00:08Z",
    "coveredStartDate": "2026-07-14",
    "coveredEndDate": "2026-07-14",
    "coverageComplete": false
  },
  "result": null,
  "delivery": null
}
```

`task` 字段：

| 字段 | 类型 | 含义 |
|---|---|---|
| `id` | string (UUID) | onlineMINI 内部合作任务 ID。 |
| `appId` | string | HMAC 鉴权识别出的合作方应用 ID。 |
| `externalActivityId` | string | 合作方提供的活动 ID，用于归组；不是组件生成的 ID。 |
| `cooperationId` | string | 合作方合作单 ID。 |
| `kolId` | string | 合作方内部达人 ID。 |
| `douyinAccount` | string | 组件实际用于蝉妈妈检索的达人抖音号。 |
| `goodsId` | string | 目标抖音原始 `product_id`；全链路保持字符串。 |
| `verificationStartDate` | string (date) | 验证开始自然日，包含当日，按 `Asia/Shanghai` 解释。 |
| `verificationEndDate` | string (date) | 验证结束自然日，包含当日，按 `Asia/Shanghai` 解释。 |
| `timezone` | string | 当前固定为 `Asia/Shanghai`。 |
| `claimedAt` | string (date-time) | 合作方提交的领取时刻；查询响应统一显示为 UTC。 |
| `status` | string | `RECEIVED/VERIFYING/COMPLETED/NOT_COMPLETED/UNRESOLVED/CANCELLED`。`VERIFYING` 表示仍在日轮询池中或等待可查询数据。 |
| `currentResultVersion` | integer | `0` 表示尚无终态；大于 0 表示当前最新结果版本。 |
| `activityId` | string (UUID) | onlineMINI 内部活动 ID，仅用于技术排查。 |
| `activityMemberId` | string (UUID) / null | onlineMINI 内部活动成员 ID；尚未建立成员关系时为 `null`。 |
| `cancelledAt` | string (date-time) / null | 取消时间（UTC）；未取消时为 `null`。 |
| `cancellationReason` | string / null | 取消原因；未取消时为 `null`。 |
| `lastResultAt` | string (date-time) / null | 最近终态或更正结果生成时间；尚无结果时为 `null`。 |
| `createdAt` | string (date-time) | 任务创建时间（UTC）。 |
| `updatedAt` | string (date-time) | 任务最近更新时间（UTC）。 |

`progress` 是查询时生成的验证进度快照，只解释“现在轮询到哪里”，不代表业务终态；终态必须以 `result` 为准：

| 字段 | 类型 | 含义 |
|---|---|---|
| `phase` | string | `WAITING_FOR_COMPLETE_DAY/READY_TO_SCAN/QUEUED/SCANNING/WAITING_NEXT_POLL/TERMINAL`。 |
| `beijingToday` | string (date) | 生成响应时的北京时间自然日。 |
| `queryableThroughDate` | string (date) / null | 当前可查询到的最近完整自然日；尚无完整自然日可查时为 `null`。 |
| `nextPollAt` | string (date-time) / null | 下一次计划轮询时间（UTC）；已终态或扫描正在执行时可为 `null`。 |
| `finalPollAt` | string (date-time) | 结束日次日北京时间 `09:00` 对应的最终计划轮询时间（UTC）。 |
| `scanCount` | integer | 累计关联扫描数，包含排队、执行、失败和成功扫描。 |
| `completeScanCount` | integer | 累计完整成功扫描数。 |
| `lastScanStatus` | string / null | 最近扫描状态；尚无扫描时为 `null`。 |
| `lastScanQueryStartDate` / `lastScanQueryEndDate` | string (date) / null | 最近扫描查询窗口；尚无扫描时为 `null`。 |
| `lastScanStartedAt` / `lastScanFinishedAt` | string (date-time) / null | 最近扫描起止时间（UTC）；未开始或未完成时相应为 `null`。 |
| `coveredStartDate` / `coveredEndDate` | string (date) / null | 累计连续完整覆盖区间；尚无完整覆盖时为 `null`。 |
| `coverageComplete` | boolean | 累计完整扫描是否已经连续覆盖整个验证日期范围。 |

`result` 为最新终态结果，任务尚未产生终态时整体为 `null`。非空时字段如下：

| 字段 | 类型 | 含义 |
|---|---|---|
| `id` | string (UUID) | onlineMINI 内部结果记录 ID。 |
| `cooperationTaskId` | string (UUID) | 结果所属的内部合作任务 ID。 |
| `eventId` | string | 结果事件唯一编号，供回调幂等。 |
| `eventType` | string | 首次终态为 `RESULT_FINALIZED`；人工更正为 `RESULT_CORRECTED`。 |
| `resultVersion` | integer | 同一任务严格递增的结果版本；合作方只应用最高版本。 |
| `externalActivityId` | string | 合作方活动 ID。 |
| `cooperationId` | string | 合作方合作单 ID。 |
| `kolId` | string | 合作方达人 ID。 |
| `goodsId` | string | 本次结论对应的目标 `product_id`。 |
| `result` | string | `COMPLETED/NOT_COMPLETED/UNRESOLVED/CANCELLED`。 |
| `verificationStartDate` | string (date) | 本次结算窗口开始自然日（含）。 |
| `verificationEndDate` | string (date) | 本次结算窗口结束自然日（含）。 |
| `evidenceDate` | string (date) / null | 能精确定位到单日时填写；只能定位到查询窗口时必须为 `null`。 |
| `verifiedAt` | string (date-time) | 组件生成该版本结论的 UTC 时间。 |
| `evidenceSource` | string | 自动验证当前为 `CHANMAMA_DAILY_PRODUCTS`。 |
| `dataQuality` | string | `GOOD` 或 `DEGRADED`。 |
| `reasonCode` | string | 机器可读原因码，例如 `PRODUCT_ID_MATCHED`。 |
| `createdAt` | string (date-time) | 结果记录创建时间（UTC）。 |

`delivery` 为上述最新结果的回调投递状态；`result=null` 时 `delivery` 也为 `null`。非空时字段如下：

| 字段 | 类型 | 含义 |
|---|---|---|
| `id` | string (UUID) | 内部回调投递记录 ID。 |
| `resultId` | string (UUID) | 对应的内部结果记录 ID。 |
| `cooperationTaskId` | string (UUID) | 对应的内部任务 ID。 |
| `eventId` | string | 回调负载中的结果事件 ID。 |
| `status` | string | `PENDING/IN_FLIGHT/RETRY/DELIVERED/DEAD`。 |
| `attemptCount` | integer | 该投递生命周期内的累计尝试次数。 |
| `cycleAttemptCount` | integer | 当前自动重试周期内的尝试次数。 |
| `maxAttempts` | integer | 当前周期允许的最大尝试次数。 |
| `nextAttemptAt` | string (date-time) | 下一次计划投递时间（UTC）。 |
| `lastAttemptAt` | string (date-time) / null | 最近实际投递时间；尚未尝试时为 `null`。 |
| `lastHttpStatus` | integer / null | 最近 HTTP 状态码；网络失败未收到响应时为 `null`。 |
| `lastErrorType` | string / null | 最近错误类型；无失败记录时为 `null`。 |
| `lastError` | string / null | 最近错误摘要；无失败记录时为 `null`。 |
| `deliveredAt` | string (date-time) / null | 合作方成功 ACK 的时间；尚未成功时为 `null`。 |
| `deadAt` | string (date-time) / null | 进入死信的时间；未进入死信时为 `null`。 |
| `manualReplayCount` | integer | 运维人工重放次数。 |
| `createdAt` | string (date-time) | 投递记录创建时间（UTC）。 |
| `updatedAt` | string (date-time) | 投递记录最近更新时间（UTC）。 |

### 4.1 时间与轮询语义

- `verificationStartDate` 和 `verificationEndDate` 是权威范围，均包含当日；活动长短不限。
- 蝉妈妈只提供今天之前的完整自然日数据。领取时若开始日期早于北京时间今天，组件立即查询当前可用历史窗口；若开始日期就是今天，则等待次日首次有效查询。
- 未命中任务保留在轮询池中，北京时间每天 `09:00` 执行一次。每次查询活动范围与“前 7 个完整自然日”的交集，历史完整扫描和证据会持续保留，因此长于 7 天的活动不会只依赖最后一次扫描。
- 任意一轮精确命中目标 `product_id` 即立即生成 `COMPLETED`，提交后回调并退出轮询池。
- 验证结束日的次日仍执行最后一轮。只有累计完整扫描已覆盖整个验证日期范围且始终未命中，才生成 `NOT_COMPLETED`；分页不完整、达人未覆盖或数据源持续异常不能产生否定结论，只能继续重试并最终进入 `UNRESOLVED`。
- `claimedAt/acceptedAt/createdAt/updatedAt/verifiedAt` 等 date-time 响应统一使用 UTC；自然日字段始终按北京时间解释。`acceptedAt` 是接收时间，不是扫描或完成时间。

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
| `NOT_COMPLETED` | 结束日次日最后一轮后，累计完整扫描覆盖整个验证窗口且始终未命中 | `NOT_DELIVERED` |
| `UNRESOLVED` | 结算截止仍未获得完整覆盖、达人未覆盖或数据源持续异常 | `REVIEW_REQUIRED` |
| `CANCELLED` | 合作任务已取消 | `CANCELLED` |

`UNRESOLVED` 不得自动作为未完成。人工裁决改变结论时发送 `RESULT_CORRECTED`，同一任务的 `resultVersion` 严格递增；合作方必须按 `(eventId, resultVersion)` 幂等接收，并只应用最高版本。

回调使用与入站相同的四个 HMAC 请求头。成功标准为 HTTP `2xx` 且 JSON 正文 `code=0`。失败后按 30 秒、2 分钟、10 分钟、30 分钟、2 小时、6 小时、24 小时重试，随后进入死信等待运维重放。

## 6. HTTP 错误

| 状态 | 含义 |
|---|---|
| `400` | URL 不符合当前环境的 HTTPS/HTTP 开关或精确白名单策略，或业务字段/操作非法 |
| `401` | App ID、时间戳、nonce 格式或签名无效 |
| `404` | 活动或合作任务不存在 |
| `409` | nonce 重放、eventId 冲突或不可变数据冲突 |
| `422` | JSON 类型、请求结构或 `callbackUrl` 的 HTTP(S) 基本格式不符合协议；该阶段不会消耗 nonce |
| `503` | 外部合作集成尚未启用 |

通过模型校验后，即使后续业务校验返回错误，nonce 也已被消费；修正请求必须使用新 nonce。

## 7. 与旧协议的差异

- 新增 `eventId`、`eventType`、`externalActivityId`、`douyinAccount`、明确的开始/结束日期和时区。
- 所有 ID 从 Long/Number 改为字符串。
- `listenDurationDays` 不再决定窗口。
- 从只回调成功改为回调四种终态。
- 删除无法由日级数据证明的 `liveStartTime`。
- 新增状态查询、结果版本、更正、HMAC nonce 防重和 callback 域名白名单。

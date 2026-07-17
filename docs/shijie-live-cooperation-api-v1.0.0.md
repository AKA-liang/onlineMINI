# 直播合作日级商品履约接口（交付版 v1.0.0）

onlineMINI 是独立的蝉妈妈日级商品履约组件。合作方提供活动事实与达人任务；组件按北京时间自然日完整分页查询商品，以抖音原始 `product_id` 精确匹配并回传全部终态。本文件可独立用于双方联调；机器可读契约见同版本 `external-cooperation-v1.0.0.json`。

## 1. 双方职责与地址

- 合作方逐达人发送 `CLAIMED/CANCELLED/WINDOW_EXTENDED`，并通过 `externalActivityId` 归组同一活动。
- onlineMINI 可靠持久化后返回 `202`；这只表示已接收，不表示已完成验证。
- 合作方按 `eventId + resultVersion` 幂等接收回调，只应用最高版本。
- `UNRESOLVED` 必须进入人工复核，不能自动当作未履约。

测试、预发和生产地址均由部署项 `PUBLIC_API_BASE_URL` 配置，联调和上线前分别提供；受控开发/测试环境可临时使用 HTTP，生产仅允许 HTTPS。公网只提供：

- `POST /api/v1/external/live-cooperations/events`
- `GET /api/v1/external/live-cooperations/{cooperationId}/kols/{kolId}`

## 2. HMAC 鉴权

每个请求必须携带 `X-JZSY-App-Id`、`X-JZSY-Timestamp`、`X-JZSY-Nonce`、`X-JZSY-Sign`。时间戳为 Unix 秒，允许偏差 300 秒；nonce 为 8～128 个可打印 ASCII 字符且同一 App ID 下不可复用。签名必须基于实际发送的原始请求字节：

```text
hex(HMAC-SHA256(secret, appId + "\n" + timestamp + "\n" + nonce + "\n" + rawBody))
```

GET 的 `rawBody` 为空字节。密钥轮换时入站可短期同时接受当前和上一版密钥，出站回调只使用当前密钥。

固定验签向量（仅用于测试，不是环境密钥）：

```text
secret    = test-secret-0123456789abcdef-0123456789
appId     = partner-test
timestamp = 1784023200
nonce     = fixed-nonce-20260714
body      = {"eventId":"evt-001","eventType":"CLAIMED"}
signature = 31fdc5c22559f01478ba15bc291b7f8b857348a22418ddce5a18f5e25a030d49
```

## 3. 领取、取消与延期

领取示例：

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
  "callbackUrl": "https://callback.example.com/result"
}
```

规则：

- 所有业务 ID 都必须是 JSON 字符串，禁止把 19 位商品 ID 转成 Number、浮点数或科学计数法。
- 唯一业务键为 `(appId, cooperationId, kolId)`；相同内容重放幂等成功，内容冲突返回 `409`。
- 同一 `externalActivityId` 的 `goodsId`、开始/结束日期和时区必须相同。
- `goodsId` 必须是抖音原始 `product_id`；`douyinAccount` 是查询身份，`kolId` 只是合作方内部标识。
- `listenDurationDays` 仅兼容接收，不参与结算或不可变业务哈希。
- 结束后 48 小时内领取会立即扫描；超过 48 小时仍可靠接收，但终态为 `UNRESOLVED`。
- `callbackUrl` 默认使用预先加入白名单的 HTTPS 地址。测试环境如需 HTTP，组件管理方必须显式开启兼容开关并将非默认端口按 `host:port` 精确加入白名单；生产环境不接受 HTTP。

可靠接收返回 `202 Accepted` 和内部 `receiptId`。相同 `eventId`、相同内容重放返回 `200`，并携带 `Idempotent-Replay: true`。

领取响应示例：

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

| 字段 | 类型 | 含义 |
|---|---|---|
| `receiptId` | string (UUID) | onlineMINI 入站事件回执 ID。 |
| `eventId` | string | 原样返回请求事件 ID。 |
| `eventType` | string | 本次已接收的事件类型。 |
| `status` | string | `APPLIED` 仅表示可靠落库并应用，不表示验证成功或完成。 |
| `cooperationTaskId` | string / null | 内部任务 UUID；活动级事件未绑定单任务时可为 `null`。 |
| `acceptedAt` | string (date-time) | 组件接收并持久化事件的 UTC 时间。 |

取消事件必须提供 `eventType=CANCELLED`、活动/合作单/达人标识、`cancelledAt` 和 `reason`。延期事件必须提供 `eventType=WINDOW_EXTENDED`、`externalActivityId`、更晚的 `verificationEndDate`、`extendedAt` 和 `reason`。延期只能延长结束日期；商品、达人或开始日期错误时必须取消原任务并新建。

## 4. 日级验证和状态

领取后若已有可查询的历史自然日，组件立即执行首次扫描；若开始日期是北京时间今天，则次日才有第一天可查询数据。未命中任务保留在轮询池中，北京时间每天 `09:00` 查询一次活动范围与“前 7 个完整自然日”的交集。每次完整扫描及证据都持久化保留，因此活动超过 7 天时会通过每天扫描的并集持续覆盖，活动长短不限。

任一轮精确命中目标商品立即完成、回调并退出轮询池。结束日次日执行最后一轮；只有累计完整扫描覆盖整个验证日期范围且始终未命中，才能判定未完成。不完整分页只能形成降级正向证据，不能形成否定结论。

| 组件结果 | 判定 | 合作方建议映射 |
|---|---|---|
| `COMPLETED` | 精确命中目标 `product_id` | `WAIT_SETTLE` |
| `NOT_COMPLETED` | 结束日次日最后一轮后，累计完整扫描覆盖整个验证窗口且始终未命中 | `NOT_DELIVERED` |
| `UNRESOLVED` | 结算截止仍未完整覆盖、达人未覆盖或数据源持续异常 | `REVIEW_REQUIRED` |
| `CANCELLED` | 取消事件已应用 | `CANCELLED` |

自然日是结算口径，因此开始日 `claimedAt` 之前的数据也可能计入。当前数据源不提供真实开播时间，协议不包含也不推测 `liveStartTime`。窗口级证据无法定位具体日期时，`evidenceDate=null`。

状态查询接口返回任务当前状态、最新结果版本和回调投递状态，同样需要对空请求体执行 HMAC 验签：

```http
GET /api/v1/external/live-cooperations/{cooperationId}/kols/{kolId}
```

验证中的 `result` 和 `delivery` 均为 `null`：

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

| 字段 | 含义 |
|---|---|
| `id` | onlineMINI 内部任务 UUID。 |
| `appId` | HMAC 鉴权识别的合作方应用 ID。 |
| `externalActivityId` | 合作方活动 ID，用于任务归组。 |
| `cooperationId` / `kolId` | 合作方合作单 ID / 内部达人 ID。 |
| `douyinAccount` | 实际用于蝉妈妈查询的抖音号。 |
| `goodsId` | 目标原始 `product_id` 字符串。 |
| `verificationStartDate` / `verificationEndDate` | 北京时间验证起止自然日，均包含当日。 |
| `timezone` | 当前固定为 `Asia/Shanghai`。 |
| `claimedAt` | 合作方领取时刻，响应统一为 UTC。 |
| `status` | `RECEIVED/VERIFYING/COMPLETED/NOT_COMPLETED/UNRESOLVED/CANCELLED`；`VERIFYING` 表示仍在轮询或等待可查询数据。 |
| `currentResultVersion` | `0` 表示尚无终态；正整数是最新结果版本。 |
| `activityId` / `activityMemberId` | 组件内部活动 / 活动成员 UUID，仅用于排查；成员尚未建立时后者为 `null`。 |
| `cancelledAt` / `cancellationReason` | 未取消时均为 `null`。 |
| `lastResultAt` | 尚无终态时为 `null`。 |
| `createdAt` / `updatedAt` | 组件任务创建 / 最近更新时间，UTC。 |

`progress` 只表示当前验证进度，不是终态；合作方必须以 `result` 判断业务结论：

| 字段 | 含义 |
|---|---|
| `phase` | `WAITING_FOR_COMPLETE_DAY/READY_TO_SCAN/QUEUED/SCANNING/WAITING_NEXT_POLL/TERMINAL`。 |
| `beijingToday` | 当前北京时间自然日。 |
| `queryableThroughDate` | 当前可查询的最近完整自然日；暂无数据可查时为 `null`。 |
| `nextPollAt` | 下一次计划轮询时间（UTC）；已终态或正在扫描时可为 `null`。 |
| `finalPollAt` | 结束日次日北京时间 `09:00` 对应的 UTC 时间。 |
| `scanCount` / `completeScanCount` | 累计关联扫描数 / 完整成功扫描数。 |
| `lastScanStatus` | 最近扫描状态；尚无扫描时为 `null`。 |
| `lastScanQueryStartDate` / `lastScanQueryEndDate` | 最近查询窗口；尚无扫描时为 `null`。 |
| `lastScanStartedAt` / `lastScanFinishedAt` | 最近扫描起止时间（UTC）；未开始或未完成时相应为 `null`。 |
| `coveredStartDate` / `coveredEndDate` | 累计连续完整覆盖区间；尚无完整覆盖时为 `null`。 |
| `coverageComplete` | 是否已由完整扫描连续覆盖整个验证窗口。 |

`result` 尚无终态时整体为 `null`；非空字段：

| 字段 | 含义 |
|---|---|
| `id` / `cooperationTaskId` | 内部结果 UUID / 内部任务 UUID。 |
| `eventId` | 结果事件唯一 ID，用于回调幂等。 |
| `eventType` | `RESULT_FINALIZED` 或 `RESULT_CORRECTED`。 |
| `resultVersion` | 同一任务严格递增的结果版本。 |
| `externalActivityId` / `cooperationId` / `kolId` | 合作方的活动、合作单、达人标识。 |
| `goodsId` | 本结论对应的目标 `product_id`。 |
| `result` | `COMPLETED/NOT_COMPLETED/UNRESOLVED/CANCELLED`。 |
| `verificationStartDate` / `verificationEndDate` | 本次结算日期范围，均含当日。 |
| `evidenceDate` | 能精确定位单日时填写；窗口级证据必须为 `null`。 |
| `verifiedAt` | 组件生成本版本结论的 UTC 时间。 |
| `evidenceSource` | 自动验证当前为 `CHANMAMA_DAILY_PRODUCTS`。 |
| `dataQuality` | `GOOD` 或 `DEGRADED`。 |
| `reasonCode` | 机器可读原因码，例如 `PRODUCT_ID_MATCHED`。 |
| `createdAt` | 内部结果记录创建时间（UTC）。 |

`delivery` 是最新结果的回调投递状态；`result=null` 时也为 `null`。非空字段：

| 字段 | 含义 |
|---|---|
| `id` / `resultId` / `cooperationTaskId` | 内部投递、结果、任务 UUID。 |
| `eventId` | 回调负载中的结果事件 ID。 |
| `status` | `PENDING/IN_FLIGHT/RETRY/DELIVERED/DEAD`。 |
| `attemptCount` | 全生命周期累计尝试次数。 |
| `cycleAttemptCount` / `maxAttempts` | 当前重试周期已尝试 / 最大尝试次数。 |
| `nextAttemptAt` | 下一次计划投递时间（UTC）。 |
| `lastAttemptAt` | 尚未尝试时为 `null`。 |
| `lastHttpStatus` | 网络失败未取得 HTTP 响应时为 `null`。 |
| `lastErrorType` / `lastError` | 无失败记录时为 `null`。 |
| `deliveredAt` | 尚未收到成功 ACK 时为 `null`。 |
| `deadAt` | 未进入死信时为 `null`。 |
| `manualReplayCount` | 运维人工重放次数。 |
| `createdAt` / `updatedAt` | 投递记录创建 / 最近更新时间（UTC）。 |

所有 date-time 响应统一为 UTC；所有 date 字段按北京时间自然日解释。`acceptedAt` 只是接收时间，不是开始扫描或验证完成时间。

## 5. 终态回调

```json
{
  "eventId": "result-唯一编号",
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

首次终态使用 `RESULT_FINALIZED`；人工裁决改变结论时使用 `RESULT_CORRECTED` 并严格递增 `resultVersion`。回调成功必须同时满足 HTTP `2xx` 和 JSON 正文 `{"code":0}`。失败后按 30 秒、2 分钟、10 分钟、30 分钟、2 小时、6 小时、24 小时重试，随后进入死信等待人工重放。重复回调必须幂等返回成功。

## 6. 错误码与联调确认

| HTTP | 含义 |
|---|---|
| `400` | URL 不符合当前环境的 HTTPS/HTTP 开关或精确白名单策略，或字段值/业务操作非法 |
| `401` | App ID、时间戳、nonce 格式或签名无效 |
| `404` | 活动或合作任务不存在 |
| `409` | nonce 重放、eventId 冲突或不可变数据冲突 |
| `422` | JSON 类型、请求结构或 `callbackUrl` 的 HTTP(S) 基本格式不符合协议；该阶段不消费 nonce |
| `503` | 外部合作集成尚未启用 |

双方上线前必须重新确认：接受北京时间自然日语义；所有 ID 使用字符串；`goodsId` 是原始 `product_id`；回调域名已加入白名单；回调按版本幂等；`UNRESOLVED` 不自动判失败；旧文档中曾出现的共享密钥已经轮换。

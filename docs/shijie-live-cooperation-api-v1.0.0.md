# 直播合作日级商品履约接口（交付版 v1.0.0）

onlineMINI 是独立的蝉妈妈日级商品履约组件。合作方提供活动事实与达人任务；组件按北京时间自然日完整分页查询商品，以抖音原始 `product_id` 精确匹配并回传全部终态。本文件可独立用于双方联调；机器可读契约见同版本 `external-cooperation-v1.0.0.json`。

## 1. 双方职责与地址

- 合作方逐达人发送 `CLAIMED/CANCELLED/WINDOW_EXTENDED`，并通过 `externalActivityId` 归组同一活动。
- onlineMINI 可靠持久化后返回 `202`；这只表示已接收，不表示已完成验证。
- 合作方按 `eventId + resultVersion` 幂等接收回调，只应用最高版本。
- `UNRESOLVED` 必须进入人工复核，不能自动当作未履约。

测试、预发和生产地址均由部署项 `PUBLIC_API_BASE_URL` 配置，联调和上线前分别提供；生产仅允许 HTTPS。公网只提供：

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
- `callbackUrl` 必须使用预先加入白名单的 HTTPS 主机。

可靠接收返回 `202 Accepted` 和内部 `receiptId`。相同 `eventId`、相同内容重放返回 `200`，并携带 `Idempotent-Replay: true`。

取消事件必须提供 `eventType=CANCELLED`、活动/合作单/达人标识、`cancelledAt` 和 `reason`。延期事件必须提供 `eventType=WINDOW_EXTENDED`、`externalActivityId`、更晚的 `verificationEndDate`、`extendedAt` 和 `reason`。延期只能延长结束日期；商品、达人或开始日期错误时必须取消原任务并新建。

## 4. 日级验证和状态

活动结束 60 分钟后开始扫描，未命中每小时重试。完整分页命中目标商品立即完成；不完整分页只能形成降级正向证据，不能形成否定结论。

| 组件结果 | 判定 | 合作方建议映射 |
|---|---|---|
| `COMPLETED` | 精确命中目标 `product_id` | `WAIT_SETTLE` |
| `NOT_COMPLETED` | 至少两次完整全分页未命中，且最后一次不早于结束后 24 小时 | `NOT_DELIVERED` |
| `UNRESOLVED` | 结束后 48 小时仍未完整覆盖、达人未覆盖或持续异常 | `REVIEW_REQUIRED` |
| `CANCELLED` | 取消事件已应用 | `CANCELLED` |

自然日是结算口径，因此开始日 `claimedAt` 之前的数据也可能计入。当前数据源不提供真实开播时间，协议不包含也不推测 `liveStartTime`。窗口级证据无法定位具体日期时，`evidenceDate=null`。

状态查询接口返回任务当前状态、最新结果版本和回调投递状态，同样需要对空请求体执行 HMAC 验签。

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
| `400` | URL、字段值或业务操作非法 |
| `401` | App ID、时间戳、nonce 格式或签名无效 |
| `404` | 活动或合作任务不存在 |
| `409` | nonce 重放、eventId 冲突或不可变数据冲突 |
| `422` | JSON 类型或请求结构不符合协议；该阶段不消费 nonce |
| `503` | 外部合作集成尚未启用 |

双方上线前必须重新确认：接受北京时间自然日语义；所有 ID 使用字符串；`goodsId` 是原始 `product_id`；回调域名已加入白名单；回调按版本幂等；`UNRESOLVED` 不自动判失败；旧文档中曾出现的共享密钥已经轮换。

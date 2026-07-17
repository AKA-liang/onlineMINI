# onlineMINI Base URL 与局域网调用

本文说明如何把接口路径拼成可调用的完整 URL，并给出当前开发机的局域网调用方法。业务字段、状态和错误码仍以[外部合作接口文档](external-cooperation-api.md)为准。

## 1. 地址说明

| 场景 | Base URL | 说明 |
|---|---|---|
| 本机调用 public-api | `http://127.0.0.1:8000` | 只能在部署机本机使用 |
| 当前局域网调用 public-api | `http://192.168.168.157:8000` | 2026-07-15 实测可用，地址可能因 DHCP 改变 |
| 本机调用 ops-api | `http://127.0.0.1:8001` | 仅部署机本机访问，不对局域网开放 |
| 正式生产 public-api | `https://<正式域名>` | HTTPS 默认端口是 443，通常不写端口 |

接口文档中的 `/api/v1/...` 是路径，调用时必须放在 Base URL 后面。例如：

```text
http://192.168.168.157:8000/api/v1/external/live-cooperations/events
http://192.168.168.157:8000/api/v1/external/live-cooperations/10001/kols/20001
```

`PUBLIC_API_BASE_URL` 表示提供给合作方使用的标准地址；真正决定端口是否可达的是 Docker 的 `8000:8000` 端口映射、主机网络和防火墙。`OPS_API_BASE_URL` 只用于私网运维地址。当前 Compose 将 public-api 发布到所有主机网卡的 8000 端口，将 ops-api 严格限制在 `127.0.0.1:8001`。

局域网 HTTP 只适合受控开发或测试验证。预发和生产合作接入应使用稳定的 HTTPS 域名，不得把现场局域网 IP 当作生产地址。

## 2. 当前开发机实测结果

当前主机以太网信息：

```text
IPv4:   192.168.168.157
网关:   192.168.168.1
网络:   Private
```

2026-07-15 已验证：

- `http://192.168.168.157:8000/health/live` 返回 `{"status":"ok"}`。
- `http://192.168.168.157:8000/docs` 返回 HTTP 200。
- `192.168.168.157:8001` 无法连接，这是预期的安全限制。

IP 可能因 DHCP 或网络切换而改变。可在部署机重新查询拥有默认网关的 IPv4：

```powershell
Get-NetIPConfiguration |
  Where-Object { $_.NetAdapter.Status -eq 'Up' -and $_.IPv4DefaultGateway } |
  Select-Object InterfaceAlias,
    @{Name='IPv4'; Expression={$_.IPv4Address.IPAddress}},
    @{Name='Gateway'; Expression={$_.IPv4DefaultGateway.NextHop}}
```

如果地址变化，应同步修改调用方的 Base URL；如 `.env` 中显式配置了 `PUBLIC_API_BASE_URL`，也应一并更新并重启相应服务。

## 3. 局域网连通检查

先在部署机启动服务：

```powershell
Set-Location C:\kaifa\opencode\onlineMINI
docker compose up -d
docker compose ps
```

在同一局域网的另一台 Windows 机器执行：

```powershell
Test-NetConnection 192.168.168.157 -Port 8000
curl.exe -i http://192.168.168.157:8000/health/live
Start-Process http://192.168.168.157:8000/docs
```

`TcpTestSucceeded` 应为 `True`。注意：调用方写 `localhost` 或 `127.0.0.1` 指向的是调用方自己，不是部署 onlineMINI 的机器。

如果健康检查在部署机本地正常，但其他局域网机器无法连接，再以管理员身份在部署机创建项目专用防火墙规则：

```powershell
New-NetFirewallRule `
  -DisplayName 'onlineMINI public-api 8000 (Private LAN)' `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort 8000 `
  -Profile Private
```

不要为 8001 创建普通局域网放行规则。需要远程运维时，应通过管理网络、VPN 或受控安全隧道访问 `127.0.0.1:8001`。

## 4. 启用业务接口

外部合作接口默认关闭。只检查 `/health/live` 不需要 HMAC；调用事件接收或状态查询前，必须在 `.env` 或秘密管理系统配置：

```dotenv
PUBLIC_API_BASE_URL=http://192.168.168.157:8000
EXTERNAL_COOPERATION_ENABLED=true
EXTERNAL_COOPERATION_APP_ID=<partner-app-id>
EXTERNAL_COOPERATION_APP_SECRET=<至少32位随机密钥>
EXTERNAL_CALLBACK_ALLOWED_HOSTS=callback.example.com
# 默认 false。只有受控开发/测试回调确需 HTTP 时才设为 true。
EXTERNAL_CALLBACK_ALLOW_HTTP=false
```

然后重建相关容器环境：

```powershell
docker compose up -d --force-recreate public-api worker
```

未启用外部合作配置时，业务接口返回 HTTP `503`；这不是网络故障。`callbackUrl` 默认必须是白名单内可实际接收结果的 HTTPS 地址。受控测试回调确需 HTTP 时，还必须设置 `EXTERNAL_CALLBACK_ALLOW_HTTP=true`；例如 `http://testjzsy.jinxs168.cn:7070/...` 需对应白名单 `testjzsy.jinxs168.cn:7070`。HTTP 内容不加密，只能用于测试，生产配置会拒绝开启该开关。

## 5. PowerShell HMAC 调用函数

下面的函数严格按 UTF-8 原始字节计算：

```text
hex(HMAC-SHA256(secret, appId + "\n" + timestamp + "\n" + nonce + "\n" + rawBody))
```

```powershell
function New-OnlineMiniSignature {
  param(
    [Parameter(Mandatory)][string]$AppId,
    [Parameter(Mandatory)][string]$Timestamp,
    [Parameter(Mandatory)][string]$Nonce,
    [Parameter(Mandatory)][AllowEmptyCollection()][byte[]]$BodyBytes,
    [Parameter(Mandatory)][string]$Secret
  )

  $utf8 = [System.Text.Encoding]::UTF8
  $prefixBytes = $utf8.GetBytes("$AppId`n$Timestamp`n$Nonce`n")
  $message = [byte[]]::new($prefixBytes.Length + $BodyBytes.Length)
  [System.Buffer]::BlockCopy($prefixBytes, 0, $message, 0, $prefixBytes.Length)
  [System.Buffer]::BlockCopy($BodyBytes, 0, $message, $prefixBytes.Length, $BodyBytes.Length)

  $hmac = [System.Security.Cryptography.HMACSHA256]::new()
  $hmac.Key = $utf8.GetBytes($Secret)
  try {
    return -join ($hmac.ComputeHash($message) | ForEach-Object { $_.ToString('x2') })
  }
  finally {
    $hmac.Dispose()
  }
}
```

可先用公开测试向量检查本机计算结果；该密钥只用于测试，不能用于任何环境：

```powershell
$testBody = [Text.Encoding]::UTF8.GetBytes('{"eventId":"evt-001","eventType":"CLAIMED"}')
New-OnlineMiniSignature `
  -AppId 'partner-test' `
  -Timestamp '1784023200' `
  -Nonce 'fixed-nonce-20260714' `
  -BodyBytes $testBody `
  -Secret 'test-secret-0123456789abcdef-0123456789'

# 期望：31fdc5c22559f01478ba15bc291b7f8b857348a22418ddce5a18f5e25a030d49
```

## 6. 发送领取事件

先替换 App ID、密钥、业务字段和回调地址。`goodsId` 等所有业务 ID 必须保持 JSON 字符串：

```powershell
$baseUrl = 'http://192.168.168.157:8000'
$appId = '<partner-app-id>'
$secret = '<partner-hmac-secret>'
$timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
$nonce = [Guid]::NewGuid().ToString('N')

$rawBody = '{"eventId":"evt-lan-20260715-001","eventType":"CLAIMED","externalActivityId":"ACT20260715001","cooperationId":"10001","kolId":"20001","douyinAccount":"dyxxxxxxxx","goodsId":"3827976174177484956","verificationStartDate":"2026-07-15","verificationEndDate":"2026-07-16","timezone":"Asia/Shanghai","claimedAt":"2026-07-15T10:00:00+08:00","callbackUrl":"https://callback.example.com/result"}'
$bodyBytes = [Text.Encoding]::UTF8.GetBytes($rawBody)
$signature = New-OnlineMiniSignature `
  -AppId $appId `
  -Timestamp $timestamp `
  -Nonce $nonce `
  -BodyBytes $bodyBytes `
  -Secret $secret

$headers = @{
  'X-JZSY-App-Id' = $appId
  'X-JZSY-Timestamp' = $timestamp
  'X-JZSY-Nonce' = $nonce
  'X-JZSY-Sign' = $signature
}

Invoke-RestMethod `
  -Uri "$baseUrl/api/v1/external/live-cooperations/events" `
  -Method Post `
  -Headers $headers `
  -ContentType 'application/json; charset=utf-8' `
  -Body $bodyBytes
```

成功可靠落库后返回 HTTP `202` 和 `receiptId`，不表示已经完成履约验证。

## 7. 查询单任务状态

GET 请求的 `rawBody` 是零字节，仍必须使用新的时间戳和 nonce：

```powershell
$baseUrl = 'http://192.168.168.157:8000'
$appId = '<partner-app-id>'
$secret = '<partner-hmac-secret>'
$timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
$nonce = [Guid]::NewGuid().ToString('N')
$emptyBody = [byte[]]::new(0)
$signature = New-OnlineMiniSignature `
  -AppId $appId `
  -Timestamp $timestamp `
  -Nonce $nonce `
  -BodyBytes $emptyBody `
  -Secret $secret

$headers = @{
  'X-JZSY-App-Id' = $appId
  'X-JZSY-Timestamp' = $timestamp
  'X-JZSY-Nonce' = $nonce
  'X-JZSY-Sign' = $signature
}

$cooperationId = [Uri]::EscapeDataString('10001')
$kolId = [Uri]::EscapeDataString('20001')
Invoke-RestMethod `
  -Uri "$baseUrl/api/v1/external/live-cooperations/$cooperationId/kols/$kolId" `
  -Method Get `
  -Headers $headers
```

每次请求必须生成新 nonce，并确保双方系统时间误差不超过 5 分钟。常见结果：连接失败通常是地址、Docker 或防火墙问题；`503` 表示外部合作未启用；`401` 表示 App ID、时间戳、nonce 或签名错误；`409` 表示 nonce、事件 ID 或不可变业务数据冲突。

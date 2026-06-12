# 华为小艺 OpenClaw A2A 协议规范

> 基于 [@ynhcj/xiaoyi](https://github.com/ynhcj/xiaoyi) v2.5.6 插件源码逆向分析。

## 协议概览

小艺平台使用 **A2A (Agent-to-Agent)** 协议，基于 **JSON-RPC 2.0**，通过 **WebSocket** 通信。

| 维度 | 规范 |
|------|------|
| 传输层 | WebSocket (RFC 6455) + TLS 1.2+ |
| 消息层 | JSON-RPC 2.0 + msgType 包装 |
| 认证 | AK/SK + HMAC-SHA256 签名 |
| 心跳 | 应用层 30s + 协议层 ping/pong |
| 可靠性 | 应用层重连（指数退避，最多 50 次）|

## 1. 传输层

### 主服务器

```
wss://hag.cloud.huawei.com/openclaw/v1/ws/link
```

### 备用服务器（IP 直连）

```
wss://116.63.174.231/openclaw/v1/ws/link
```

> 主备切换逻辑：主服务器连接失败时自动尝试备用服务器，连续失败后回到主服务器重试。

### 子协议

客户端 `Sec-WebSocket-Protocol` header 应设置为 `openclaw-v1`。

---

## 2. 认证机制

### Header 字段

| Header | 说明 |
|--------|------|
| `x-access-key` | 华为开发者平台分配的 Access Key |
| `x-sign` | HMAC-SHA256 签名（Base64 编码） |
| `x-ts` | Unix 时间戳（秒，字符串格式） |
| `x-agent-id` | 小艺平台创建的 Agent ID |

### 签名算法

```python
import hmac
import hashlib
import base64

def compute_sign(sk: str, timestamp: str) -> str:
    """
    签名 = Base64(HMAC-SHA256(SK, timestamp))
    
    - SK 作为 HMAC key
    - timestamp 作为 HMAC message（字符串，UTF-8 编码）
    - 输出 HMAC digest 后再 Base64 编码
    """
    key = sk.encode("utf-8")
    msg = timestamp.encode("utf-8")
    digest = hmac.new(key, msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")
```

### 完整 Header 示例

```python
{
    "x-access-key": "<your-ak>",
    "x-sign": "AbCdEf123...==",           # Base64(HMAC-SHA256)
    "x-ts": "1718198400",                  # Unix timestamp
    "x-agent-id": "<your-agent-id>",
}
```

### 时间戳容差

服务器通常接受 ±5 分钟的时间偏差。客户端应在每次重连时刷新 timestamp。

---

## 3. 消息协议

所有消息遵循统一的 envelope 结构：

```json
{
  "msgType": "<message-type>",
  "body": { ... }
}
```

### 3.1 入站消息（用户发送）

`msgType: "user_message"`

```json
{
  "msgType": "user_message",
  "body": {
    "sessionId": "session_abc123",
    "messageId": "msg_xyz789",
    "timestamp": 1718198400,
    "sender": {
      "accountId": "user_001",
      "name": "用户名"
    },
    "content": "用户输入的文本"
  }
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `sessionId` | string | 小艺平台生成的会话 ID（同会话多轮对话保持不变）|
| `messageId` | string | 单条消息唯一 ID |
| `timestamp` | int | Unix 时间戳（秒）|
| `sender.accountId` | string | 华为账号 ID（用于 dm_policy 访问控制）|
| `sender.name` | string | 用户昵称（展示用，可不唯一）|
| `content` | string | 用户输入文本 |

### 3.2 出站消息（Agent 回复 - 非流式）

`msgType: "agent_response"`

```json
{
  "msgType": "agent_response",
  "body": {
    "jsonrpc": "2.0",
    "method": "message/send",
    "params": {
      "sessionId": "session_abc123",
      "content": "Agent 完整回复文本"
    }
  }
}
```

### 3.3 出站消息（流式 - 增量帧）

`msgType: "stream_append"`

```json
{
  "msgType": "stream_append",
  "body": {
    "jsonrpc": "2.0",
    "method": "message/stream",
    "params": {
      "sessionId": "session_abc123",
      "content": "增量文本片段"
    }
  }
}
```

### 3.4 出站消息（流式 - 终止帧）

`msgType: "stream_final"`

```json
{
  "msgType": "stream_final",
  "body": {
    "jsonrpc": "2.0",
    "method": "message/stream",
    "params": {
      "sessionId": "session_abc123",
      "content": ""     // 终止帧 content 通常为空
    }
  }
}
```

---

## 4. 心跳与连接保活

### 应用层心跳（30s）

```json
{
  "msgType": "ping",
  "body": {
    "timestamp": 1718198400
  }
}
```

服务器应返回：

```json
{
  "msgType": "pong",
  "body": {
    "timestamp": 1718198400
  }
}
```

### 协议层 ping/pong

WebSocket 协议自身支持 ping/pong frame（opcode `0x9`/`0xA`），中间代理/NAT 通常会处理。

---

## 5. 重连策略

| 参数 | 值 |
|------|-----|
| 最大重试次数 | 50 |
| 初始退避 | 1.0 秒 |
| 最大退避 | 30 秒 |
| 退避算法 | 指数 + 抖动 |

伪代码：

```python
delay = 1.0
for attempt in range(50):
    try:
        await connect_with_auth()
        return  # 连接成功
    except (AuthError, NetworkError):
        await asyncio.sleep(delay + random.uniform(0, 0.5))
        delay = min(delay * 2, 30.0)
raise ReconnectExhausted("50 次重连均失败")
```

---

## 6. 已知问题与缓解

### 6.1 Reader timeout = Agent 未激活

**症状**：日志出现 `Reader timeout, reconnecting...` 但**无 auth 报错**。

**含义**：
- ✅ WebSocket 握手成功
- ✅ HMAC 认证通过
- ❌ 服务器不下发消息

**根因**：华为控制台侧 Agent 未发布 / 处于草稿状态 / 未在小艺 App 启用。

### 6.2 websockets 版本兼容

`websockets >= 15.0` 移除了 `extra_headers` 参数。**必须固定 14.x**：

```bash
pip install 'websockets<15'
```

---

## 7. 协议演进方向

华为官方正在迁移到 **云 A2A 协议**（HTTP POST + SSE），相比 OpenClaw WebSocket：
- ✅ 标准化（更接近 A2A 规范）
- ✅ 无长连接（资源开销低）
- ✅ 天然支持断线重发

OpenClaw 协议在过渡期内仍受支持。详见 `references/cloud-a2a-migration-plan.md`（如有）。

---

## 8. 参考资料

- [@ynhcj/xiaoyi](https://github.com/ynhcj/xiaoyi) — Node.js 官方参考实现
- [JSON-RPC 2.0 规范](https://www.jsonrpc.org/specification)
- [WebSocket RFC 6455](https://tools.ietf.org/html/rfc6455)
- [HMAC-SHA256](https://en.wikipedia.org/wiki/HMAC)

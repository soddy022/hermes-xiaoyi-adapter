# Hermes × 华为小艺 平台适配器

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![Hermes Agent](https://img.shields.io/badge/Hermes-Agent-purple.svg)](https://github.com/NousResearch/hermes-agent)

将 [Hermes Agent](https://github.com/NousResearch/hermes-agent) 接入华为小艺（Huawei Xiaoyi / OpenClaw A2A）平台，让小艺 App 用户可以直接与 Hermes 对话。

> 这是 Hermes Agent 的官方小艺平台适配器，基于 [@ynhcj/xiaoyi](https://github.com/ynhcj/xiaoyi) v2.5.6 插件协议逆向分析实现。

---

## ✨ 功能特性

| 功能 | 状态 |
|------|------|
| WebSocket 双向通信 | ✅ |
| 主备服务器故障转移 | ✅ |
| HMAC-SHA256 认证 | ✅ |
| A2A JSON-RPC 2.0 消息解析 | ✅ |
| 流式响应（stream_append/final） | ✅ |
| 应用层心跳保活（30s） | ✅ |
| 指数退避自动重连（最多 50 次） | ✅ |
| DM 访问控制 | ✅ |
| 跨平台消息投递（Cron/工具集成） | ✅ |

---

## 📋 协议概述

小艺平台使用 **A2A (Agent-to-Agent)** 协议，基于 **JSON-RPC 2.0**，通过 **WebSocket** 通信。

### 核心参数

| 参数 | 值 |
|------|-----|
| WebSocket URL | `wss://hag.cloud.huawei.com/openclaw/v1/ws/link` |
| 备用服务器 | `wss://116.63.174.231/openclaw/v1/ws/link` |
| 认证方式 | AK/SK + HMAC-SHA256 签名 |
| 心跳间隔 | 应用层 30s + 协议层 ping |

### 认证机制

```python
# HMAC-SHA256(SK, timestamp) → Base64
headers = {
    "x-access-key": AK,
    "x-sign": Base64(HMAC-SHA256(SK, timestamp)),
    "x-ts": timestamp,
    "x-agent-id": agentId
}
```

> 详见 [docs/protocol.md](docs/protocol.md) 了解完整协议规范。

---

## 🚀 安装

### 前置要求

- Python 3.11+
- 运行中的 Hermes Agent（v0.x+）
- 华为开发者平台账号 + 已创建/发布的 Agent

### 1. 安装依赖

```bash
pip install 'websockets<15'
```

> ⚠️ **重要**：`websockets >= 15.0` 移除了 `extra_headers` 参数，必须固定 14.x。

### 2. 部署适配器

将 `xiaoyi.py` 拷贝到 Hermes Agent 的 `gateway/platforms/` 目录：

```bash
cp xiaoyi.py ~/.hermes/hermes-agent/gateway/platforms/
```

### 3. 应用 Hermes 集成补丁

本仓库的 `hermes-patches/` 目录包含在 Hermes Agent 上游需要的改动（注册 xiaoyi platform 枚举、添加 CLI 状态显示等）。应用方式：

```bash
cd ~/.hermes/hermes-agent

# 应用补丁
patch -p1 < hermes-xiaoyi-adapter/hermes-patches/gateway-config.py.diff
patch -p1 < hermes-xiaoyi-adapter/hermes-patches/gateway-run.py.diff
patch -p1 < hermes-xiaoyi-adapter/hermes-patches/hermes_cli-status.py.diff
```

> 未来计划：这些改动会通过 PR 提交到 [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) 上游，合并后无需手动打补丁。

---

## ⚙️ 配置

### 获取凭证

1. 访问 [华为开发者联盟](https://developer.huawei.com)
2. 创建/选择你的小艺 Agent
3. 在 Agent 详情页获取：
   - **AK (Access Key)** — 访问密钥
   - **SK (Secret Key)** — 签名密钥
   - **Agent ID** — 智能体唯一标识

### 配置 `~/.hermes/config.yaml`

> ⚠️ **凭证必须放在 `platforms.xiaoyi.extra` 下**，不能放在顶级 `xiaoyi:` 节点（适配器不会读取）。

```yaml
platforms:
  xiaoyi:
    enabled: true
    extra:
      ak: "<your-ak-here>"
      sk: "<your-sk-here>"
      agent_id: "<your-agent-id-here>"
      # 可选：自定义 WebSocket URL（默认华为官方）
      ws_url: "wss://hag.cloud.huawei.com/openclaw/v1/ws/link"
      # 可选：自定义备份服务器（默认华为官方备用 IP）
      backup_ip: "116.63.174.231"
```

或者用环境变量（适合容器/无头环境）：

```bash
export XIAOYI_AK="<your-ak>"
export XIAOYI_SK="<your-sk>"
export XIAOYI_AGENT_ID="<your-agent-id>"
```

### 使用 hermes CLI（推荐）

```bash
hermes config set platforms.xiaoyi.enabled true
hermes config set platforms.xiaoyi.extra.ak "<your-ak>"
hermes config set platforms.xiaoyi.extra.sk "<your-sk>"
hermes config set platforms.xiaoyi.extra.agent_id "<your-agent-id>"
```

### 验证配置

```bash
grep -A 6 "xiaoyi:" ~/.hermes/config.yaml
```

### 重启 Gateway

```bash
hermes gateway restart
```

启动后日志应出现：

```
[Xiaoyi] Connected to wss://hag.cloud.huawei.com/openclaw/v1/ws/link
```

---

## 🧪 测试

### 1. 在华为开发者控制台发布 Agent

确保 Agent 状态为 **"已发布"**（Production），而非草稿/审核中。

### 2. 在小艺 App 中启用 Agent

1. 打开"小艺"App（注意不是小艺输入法）
2. 进入"智能体"市场
3. 搜索你刚发布的 Agent
4. **必须先点开"添加/启用"** — 未启用的 Agent 不会推送消息

### 3. 发送测试消息

在小艺 App 中点开 Agent → 发送任意文字（如"测试"）→ Hermes 会在 1-2 秒内收到并回复。

### 4. 验证 Hermes 端

查看 Gateway 日志：

```bash
tail -f ~/.hermes/logs/gateway.log | grep -i "xiaoyi\|user_message"
```

成功标志：日志中出现 `[Xiaoyi] Received user_message` + Agent 回复发出。

---

## 🐛 排障指南

### 现象：日志出现 `Reader timeout, reconnecting...` 但无 auth 报错

**含义**：连接已建立，HMAC 认证通过（否则服务器会立即 close），但服务器不下发消息。

**原因**：华为侧 Agent 未激活。

**排查顺序**：
1. 华为开发者控制台 → Agent 状态是否为"已发布"
2. 小艺 App 里能否搜索到此 Agent 并打开对话
3. 控制台手动发一条消息测试

### 现象：`BaseEventLoop.create_connection() got an unexpected keyword argument 'extra_headers'`

**原因**：`websockets >= 15.0` 改变了 `connect()` API。

**修复**：
```bash
pip install 'websockets<15'
```

### 现象：日志出现 `Xiaoyi: XIAOYI_AK not configured` 警告

**原因**：凭证未读取到。

**修复**：检查 `~/.hermes/config.yaml` 中凭证是否在 `platforms.xiaoyi.extra.*` 路径下（而非顶级 `xiaoyi.*`）。

---

## 📁 项目结构

```
hermes-xiaoyi-adapter/
├── README.md                    # 本文档
├── LICENSE                      # MIT License
├── .gitignore                   # 排除敏感文件
├── xiaoyi.py                    # 核心适配器（731 行）
├── hermes-patches/              # Hermes 上游改动 diff
│   ├── gateway-config.py.diff
│   ├── gateway-run.py.diff
│   └── hermes_cli-status.py.diff
├── docs/
│   └── protocol.md              # 完整协议规范
└── examples/
    └── config.yaml.example      # 脱敏配置示例
```

---

## 🤝 贡献

欢迎 PR！特别欢迎：
- 🐛 Bug 修复
- 📝 协议分析补充（华为后续可能改协议）
- 🔌 新功能（如 `push` 推送、`tasks/cancel` 实现）
- 📚 文档改进

提交前请确保：
- 无硬编码凭证（AK/SK/Agent ID/任何 API key）
- 无 `.bak` 调试残留文件
- 核心改动有相应测试

---

## 📜 License

MIT License — 详见 [LICENSE](LICENSE) 文件。

---

## 🙏 致谢

- [Hermes Agent](https://github.com/NousResearch/hermes-agent) — 提供优秀的 AI Agent 框架
- [@ynhcj/xiaoyi](https://github.com/ynhcj/xiaoyi) — 小艺官方 Node.js 插件（协议逆向参考）
- 华为小艺平台团队 — 提供 A2A 协议基础设施

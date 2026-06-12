# 更新日志

本项目遵循 [Semantic Versioning](https://semver.org/) 规范。

## [Unreleased]

### Added
- 初始开源版本
- 完整 A2A JSON-RPC 2.0 协议支持（OpenClaw WebSocket 模式）
- 主备服务器故障转移
- HMAC-SHA256 认证
- 流式响应（stream_append + stream_final 帧）
- 应用层心跳保活（30s）
- 指数退避自动重连（最多 50 次）
- DM 访问控制
- Hermes Agent 集成补丁（config.py / run.py / status.py）

### Documentation
- README.md 完整安装 + 配置 + 排障指南
- docs/protocol.md 完整协议规范
- examples/config.yaml.example 脱敏配置示例

### Security
- 凭证严格走 env / config，不硬编码
- .gitignore 排除所有凭证/备份文件
- .bak 调试残留已清理

## [1.0.0] - 2026-06-12

### Added
- 首个稳定版本
- 在生产环境验证：WebSocket 连接 + HMAC 认证通过
- 等待华为开发者平台 Agent 发布后即可激活双向收发

[Unreleased]: https://github.com/Soddy022/hermes-xiaoyi-adapter/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/Soddy022/hermes-xiaoyi-adapter/releases/tag/v1.0.0

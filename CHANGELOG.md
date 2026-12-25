# Changelog

本项目遵循 [Semantic Versioning 2.0.0](https://semver.org/lang/zh-CN/) 语义化版本规范。

## [1.1.2] - 2026-12-25

### 修复并发请求的限流处理

- 多个请求同时使用同一把密钥时，迟到的 HTTP 429 只会延长该密钥的冷却，不会误停已经切换到的新密钥。
- 同一密钥收到多个限流响应时，保留最晚的冷却截止时间。单密钥配置也适用。
- 通过 `custom_headers` 固定 `Authorization` 或 `X-Goog-Api-Key` 时，不再轮换未使用的密钥，也不会因轮换重复发送相同请求。常规请求重试仍由 `request_max_retries` 控制。
- 更新插件简介与诊断命令的结果说明。已有配置可直接沿用。

## [1.1.1] - 2026-12-12

### 🔧 插件市场审核规范修复
- 将 `gemini_decision_provider.py` 中的日志导入由 `from astrbot import logger` 改为官方规范要求的 `from astrbot.api import logger`。
- 将 `DecisionProvider` 及决策模型实体类导入统一收口至公共接口 `astrbot.api.provider`。
- 在单元测试中新增全仓库 AST 静态导入审计，确保持续符合 AstrBot 插件市场规范。

## [1.1.0] - 2026-12-12

### 🛡️ 对标 AstrBot 官方规范与竞品交叉调研加固
- **所有权隔离（对标 `piexian/astrbot_plugin_mmx_cli_tool`）**：新增 `owns_gemini_decision_adapter()` 所有权标记；未来 AstrBot 核心合并 `#11095`/`#11617` 原生自带 `gemini_decision` 时自动让位，绝不覆盖或误删核心适配器。
- **优雅关闭排空（对标 PR `#11095` Review #5）**：`terminate()` 等待在途请求排空后再关闭 `httpx.AsyncClient`，关闭后拒绝新请求。
- **多模态内存上限与校验（对标 PR `#11095` Review #2 & `#11617`）**：无需解码即可按 Base64 长度拦截超 50 MB PDF 与超 100 MB 单次内联媒体，校验 HTTPS URI、分辨率合法性，并支持 `bytes` 与 `data:<mime>;base64,...` 自动转换。
- **配置与鉴权边界加固（对标 PR `#11095` Review #1 & `#11617`）**：拦截 `bool` 伪装为 `timeout`/`max_concurrency`；非回环明文 `http://` 发告警；支持 `custom_headers` 自定义 `Authorization: Bearer` 中转站鉴权。
- **下游消费插件拒答识别兼容（对标 `piexian/astrbot_plugin_simple_long_memory`）**：安全拦截统一抛出 `Gemini decision model refused input (...)`，便于下游插件区分安全拒答与网络抖动。

## [1.0.0] - 2026-12-12

### ✨ 首次发布
- 新增原生 Google Gemini Decisions API (`POST /v1beta/decisions`, `gemini-decision-1`) 决策模型适配器 `gemini_decision`。
- 在 AstrBot WebUI「决策模型」中注入带 Google 图标的 `Google Gemini Decisions` 模板，并复用原生多语言 `total_timeout` / `max_concurrency` 字段（零原始 i18n 键泄露）。
- 完整实现 `DecisionBooleanQuestion` (`noul`)、`DecisionChoiceQuestion` (`choice`) 与 `DecisionScoreQuestion` (`score`) 协议映射及多题并行批处理。
- 解决 AstrBot v4.30+ 核心 `validate_config` 校验、热重载幂等注册、空输入/空测试条件兼容、2 位小数概率舍入容差、安全过滤双形态解析、中文问题键映射与多 Key HTTP 429 自动轮换。
- 提供 `GeminiDecisionInput` 可选多模态输入支持与管理员诊断指令 `/gemini_decision_test`。

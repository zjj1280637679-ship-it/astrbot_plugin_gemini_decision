# TECH_SPEC — `astrbot_plugin_gemini_decision`（Gemini 裁判官）

## 1. 定位与 Non-Goals
- **核心定位**：为 AstrBot `DecisionProvider` 抽象新增 Google 原生 Gemini Decisions API（`POST /v1beta/decisions`，模型 `gemini-decision-1`）供应商支持，承载 `noul`（布尔）、`choice`（单选）、`score`（评分）三题型批量决策与多模态决策输入。
- **Non-Goals**：不做通用对话生成；不做 Provider 层业务语义缓存；不引入重复的大媒体流式分块或全局字节信号量。

## 2. 对外工具、命令与注册契约
- **Provider 适配器**：模块导入与插件初始化时注册 `gemini_decision` 适配器；`initialize()` 自动热装载或刷新已启用的 `gemini_decision` 实例；`terminate()` 优雅排空在途请求并注销适配器。
- **命令**：管理员诊断命令 `/gemini_decision_test [provider_id]`（联测三题型连通性，可由 `enable_test_command` 关闭）。
- **LLM Tools**：0 个（不占用主代理工具前缀）。

## 3. 硬边界（超时 / 并发 / 429 冷却 / 安全）
1. **超时与并发**：默认单次 `timeout=5s`、总预算 `total_timeout=10s`、`max_concurrency=4`（`asyncio.Semaphore`）。
2. **多 Key 429 冷却轮换与保底**：
   - 遇 HTTP 429 时解析 `Retry-After`（数值秒 / HTTP-date）或 Google RPC `error.details[google.rpc.RetryInfo].retryDelay`，安全夹紧至 `[5, 120]s`（缺省 `30s`）并标记该槽位冷却；
   - 无论 `request_max_retries` 是否大于 `0`，均允许在多 Key 间即时轮换；
   - `_select_key_slot()` 优先选健康槽位；当**全部 Key 均在冷却中**时选择最早到期槽位保底尝试，绝不硬拒单。
3. **输入与凭据安全**：问题键统一映射为 ASCII `q0, q1, ...`；多模态内联媒体限制 `100 MB`（PDF `50 MB`）且外链仅限 HTTPS；错误日志通过 `_scrub_secrets()` 脱敏，非 loopback 明文 HTTP 发出安全告警。

## 4. 可量化 SLO
- 单次文本决策 P95 延迟：`<2s`（硬上限 `total_timeout=10s`）。
- 多 Key 场景单槽 429 冷却期内重复命中率：`0%`。
- 错误日志明文 API Key 泄露率：`0%`。

## 5. 补丁 vs 机制 ADR 与仓归属
- **ADR 决策**：
  - 采用 **精准内存补丁**（`_key_cooldown_until` 单调时钟表 + 修复 `request_max_retries > 0` 轮转清零），保留成熟 `httpx.AsyncClient` 连接池与既有接口零破坏，随时可回滚；
  - **刻意 NO-OP**：不做底层短 TTL 去重缓存（群聊每条消息上下文均变化，上游 `tracker_workbench` 已负责同层合批与冷却）、不重写大媒体并发内存上限（已有 `MAX_INLINE_MEDIA_BYTES` + `Semaphore(4)` 预校验）。
- **仓归属与脱敏**：公开仓 `astrbot_plugin_gemini_decision` + 私有备份仓 `astrbot-plugins-assets`；公开仓严禁任何真实 API Key/QQ/代理地址，排除 `data/`、`__pycache__`。

## 6. 测试隔离契约
- 全量单测（`test_gemini_decision.py`）使用 `httpx.MockTransport` 离线运行，零外网请求、零磁盘写入；
- 使用 AstrBot venv `-B` 连续双跑全量单测（含 AST 日志规范审计），验证生产目录零污染。

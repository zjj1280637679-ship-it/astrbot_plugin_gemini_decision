# TECH_SPEC — `astrbot_plugin_gemini_decision`（Gemini 裁判官 v1.1.2）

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
   - 每次 HTTP 请求在发送前记录实际使用的密钥槽位。收到 429 时以该次请求的槽位更新冷却表，其他并发请求仍可选用可用密钥。
   - 解析 `Retry-After`（秒数或 HTTP 日期）或 Google RPC `RetryInfo.retryDelay`。冷却时长限定在 5 至 120 秒，缺省 30 秒。截止时间取原值与“当前单调时钟时间 + 冷却时长”两者中的较晚值。
   - 每次决策最多追加“密钥数减一”次轮换尝试，与 `request_max_retries` 的常规重试预算分开。仅有一把密钥时照常记录冷却，不增加轮换尝试。
   - `_select_key_slot()` 优先选择已过冷却期的密钥。全部密钥都在冷却时，仍会选择最早到期的一把立即尝试，单密钥也适用。该策略不保证等待完整的 `Retry-After` 时长。
   - 固定认证头 `Authorization` 或 `X-Goog-Api-Key` 优先。此时请求跳过密钥池，429 不触发轮换或修改冷却表。
3. **输入与凭据安全**：问题键统一映射为 ASCII `q0, q1, ...`；多模态内联媒体限制 `100 MB`（PDF `50 MB`）且外链仅限 HTTPS；错误日志通过 `_scrub_secrets()` 脱敏，非 loopback 明文 HTTP 发出安全告警。

## 4. 可量化 SLO
- 单次文本决策 P95 延迟目标为 `<2s`，默认请求总预算为 `10s`。离线模拟不衡量真实服务延迟。
- 有其他可用密钥时，新请求误选冷却中密钥的次数应为零。已经发出的并发请求和全部密钥冷却时的回退另计。
- 错误日志明文 API Key 泄露率：`0%`。

## 5. 补丁 vs 机制 ADR 与仓归属
- **ADR 决策**：
  - v1.1.2 只修复限流响应归属。旧实现从共享的 `_key_index` 判断哪把密钥限流，这个值可能在等待 HTTP 返回时被另一个请求改写。新实现将槽位保存在每次发送的局部变量中，更新截止时间时没有异步等待。沿用现有连接池、并发上限和配置格式，不加跨请求串行锁。
  - **刻意 NO-OP**：不做底层短 TTL 去重缓存（群聊每条消息上下文均变化，上游 `tracker_workbench` 已负责同层合批与冷却）、不重写大媒体并发内存上限（已有 `MAX_INLINE_MEDIA_BYTES` + `Semaphore(4)` 预校验）。
- **仓归属与脱敏**：公开仓 `astrbot_plugin_gemini_decision` + 私有备份仓 `astrbot-plugins-assets`；公开仓严禁任何真实 API Key/QQ/代理地址，排除 `data/`、`__pycache__`。

## 6. 测试隔离契约
- 使用 AstrBot 虚拟环境与独立临时数据目录，设置 `-B` 后连续运行两次 `test_gemini_decision.py`。所有模型请求通过 `httpx.MockTransport` 离线模拟。
- `test_15` 用 `asyncio.Event` 固定两个并发请求的返回顺序。两次都发往 A，先收到 90 秒限流并转向 B，后收到 5 秒限流。断言 B 未进入冷却且 A 的原截止时间保持不变。
- `test_16` 覆盖单密钥回退和截止时间，`test_17` 分别验证两种固定认证头不会触发池内轮换。

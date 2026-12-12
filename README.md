# astrbot_plugin_gemini_decision

为 **AstrBot (`>= v4.29.4`)** 的 **决策模型（Decision Provider）** 新增 **Google Gemini Decisions API (`gemini-decision-1`)** 原生供应商插件。

## 为什么需要这个插件？

AstrBot 内置的决策模型仅包含 `System One` 与 `OpenAI Decisions`，尚未原生收录 Google 推出的 **Gemini Decisions API (`gemini-decision-1`)**。

- **原生零输出 Token**：单次前向传递即可并行评估 `1 ~ 1,000` 个问题，输出 Token 恒为 `0`，返回校准后的概率与置信度。
- **支持免费额度 & 超低成本**：Google AI Studio 提供 Free Tier，Paid Tier 仅 `$0.10 / 1M input tokens`（262,144 上下文窗口）。
- **三种完整题型**：完整映射 AstrBot `DecisionBooleanQuestion` (`noul`)、`DecisionChoiceQuestion` (`choice`) 与 `DecisionScoreQuestion` (`score`)。

## 本插件解决的深层工程坑点（非表面包装）

在实查 AstrBot `v4.30.4` 前后端源码与 Google Gemini Decisions API 官方规范后，本插件针对以下容易静默崩溃的问题做了彻底处理：

1. **WebUI `validate_config` 类型冲突**：AstrBot 后端仅对 `system_one_decision` / `openai_decision` 将 `provider.key` 特判为 `string`，插件注册的新决策适配器若填字符串会在保存配置时报错。本插件原生采用 `key: list[str]`（完全通过核心校验，同时兼容 `$GEMINI_API_KEY` 环境变量解析），并解锁 **多 Key 在 HTTP 429 时自动轮换**。
2. **WebUI 条件字段隐藏与 i18n 键泄露**：核心 `total_timeout` / `max_concurrency` 硬编码了 `condition: {type: "system_one_decision"}`，且 Dashboard 会将新增自定义字段强行转为 `provider_group.provider.<key>.description`（若前端未编译对应翻译则会显示原始英文 key）。本插件直接复用 AstrBot 原生多语言 `total_timeout` / `max_concurrency` 字段并解除硬编码条件限制（卸载时自动恢复），在 WebUI 中呈现 100% 原生中/英/日/俄翻译、零原始 i18n 键泄露。
3. **插件热重载崩溃**：AstrBot 的 `@register_provider_adapter` 重复注册会抛出 `ValueError`。本插件采用幂等注册 + 卸载清理 + `initialize()` 自动热挂载已配置的 `gemini_decision` 实例，支持反复重载与重启无感生效。
4. **`DecisionProvider.test()` 连通测试空条件/空输入踩坑**：AstrBot 内置测试会传入 `criteria={"true": "", "false": ""}` 与 `state={}`；而 Gemini Decisions API 要求字段名为 `true_description`/`false_description` 且禁止空 `input`。本插件自动映射并剔除空描述，同时将空输入安全序列化为 `"{}"`。
5. **2 位小数概率舍入容差**：Gemini 官方返回的校准概率常保留 2 位小数（例如官方文档示例 `0.03 + 0.83 + 0.15 = 1.01`）。若沿用 OpenAI/SystemOne 的 `1e-3` 或 `5e-7` 固定阈值会频繁误报 `DecisionError`。本插件按选项数量动态计算舍入容差（`max(1e-3, N * 0.005 + 1e-6)`）。
6. **中文/特殊字符问题键限制**：Gemini 要求问题键必须匹配 `^[A-Za-z0-9_-]{1,64}$`（且模型本身看不到问题键）。本插件自动将调用方键名映射为 `q0, q1, ...` 并在返回时还原，彻底避免中文键名触发 HTTP 400。
7. **JSON 业务字段与多模态块碰撞**：遵循 Google 官方建议，普通 `dict`/`list` 状态统一序列化为 JSON 文本发送，避免业务字段里的 `"type"` 被误判为内容块；需要发送图片/音频/视频/PDF 时可通过 `GeminiDecisionInput` 显式传入。
8. **安全过滤拦截双形态解析**：同时识别 HTTP 400 的 `error.code`（`safety` / `prohibited_content` / `blocklist` / `image_safety` / `content_blocked`）与 HTTP 200 的 `prompt_feedback.block_reason`，并对所有错误日志进行密钥脱敏。
9. **URL 与代理鲁棒性**：兼容官方地址（带或不带末尾 `/`）、`/v1beta`、`/v1beta/decisions`、Cloudflare AI Gateway 及自定义反代；配置显式 `proxy` 时关闭 `trust_env` 避免系统环境变量冲突，留空时自动继承系统代理。

## 快速上手

1. 安装并启用本插件后，打开 AstrBot WebUI → **模型提供商** → 切换到 **决策模型** 标签页。
2. 点击新增，选择带 Google 图标的 **Google Gemini Decisions**。
3. 填入你的 Google AI Studio API Key（支持填多个 Key 用于 429 自动轮换，也支持 `$GEMINI_API_KEY`），国内网络环境请填写 `proxy`（如 `http://127.0.0.1:7890`）或中转 `api_base`。
4. 点击 **保存** 并点击 **测试** 按钮，或在聊天中发送 `/gemini_decision_test` 联测全部三种题型。

## 插件调用示例

```python
from astrbot.api.provider import (
    DecisionBooleanQuestion,
    DecisionChoiceQuestion,
    DecisionScoreQuestion,
)

# 1. 是/否判断
should_reply = await self.context.decision.yes_no(
    question="用户是否在询问退款或售后问题？",
    state="我昨天买的耳机左耳没声音，能退货吗？",
    threshold=0.7,
)

# 2. 单选路由
route = await self.context.decision.choose(
    question="这条消息应该交给哪个处理分支？",
    criteria={"qa": "问答咨询", "action": "执行操作", "chitchat": "闲聊"},
    state="帮我查一下今天的天气",
)
print(route.choice, route.probability, route.confidence)

# 3. 单次并发多题 + 评分
answers = await self.context.decision.ask(
    {
        "是否紧急": DecisionBooleanQuestion("是否是线上故障？"),
        "严重度": DecisionScoreQuestion(
            instructions="问题严重程度如何？",
            criteria=["轻微", "中等", "严重"],
        ),
    },
    state={"msg": "接口大面积 503"},
)
```

### 多模态输入（可选）

```python
from data.plugins.astrbot_plugin_gemini_decision.gemini_decision_provider import (
    GeminiDecisionInput,
)

multimodal_state = GeminiDecisionInput(
    blocks=[
        {"type": "text", "text": "请检查这张群聊截图"},
        {"type": "image", "data": image_b64, "mime_type": "image/jpeg", "resolution": "low"},
    ]
)
res = await self.context.decision.yes_no(
    question="图片中是否包含报错弹窗？",
    state=multimodal_state.to_state(),
)
```

## 开源协议

MIT License

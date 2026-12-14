<div align="center">

<img src="https://raw.githubusercontent.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision/main/logo.png" width="116" height="116" alt="Gemini裁判官 Logo" />

# ⚖️ Gemini裁判官 (`astrbot_plugin_gemini_decision`)

**为 AstrBot 决策模型接入原生 Google Gemini Decisions API (`gemini-decision-1`)：零输出 Token · 单次并发 1~1000 题 · 深度填平 AstrBot v4.30+ 全链路坑点**

[![Version](https://img.shields.io/badge/version-v1.1.1-3b82f6?style=flat-square)](https://github.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.29.4-10b981?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![Output Tokens](https://img.shields.io/badge/Output%20Tokens-0%20Zero--Output-8b5cf6?style=flat-square)](#为什么要做gemini裁判官)
[![LLM Tools](https://img.shields.io/badge/LLM%20Tools-0%20占用-f59e0b?style=flat-square)](#核心架构与协议桥接)
[![License](https://img.shields.io/badge/License-MIT-64748b?style=flat-square)](LICENSE)

</div>

---

## 为什么要做「Gemini裁判官」？

AstrBot 原生内置的决策模型（Decision Provider）目前仅支持 `System One` 与 `OpenAI Decisions`，尚未内置 Google 推出的 **`gemini-decision-1` Decisions API**。

相比用普通聊天模型做分类/路由/读空气判断，**Gemini Decisions API** 具备降维打击级优势：
- **原生零输出 Token**：单次前向推理即可并行评估 **`1 ~ 1,000` 个问题**，输出 Token 恒为 `0`，直接返回校准后的概率分布与置信度；
- **极低成本 + Free Tier**：Google AI Studio 提供免费额度，付费档仅 `$0.10 / 1M input tokens`（262,144 上下文窗口）；
- **全题型覆盖**：原生映射 AstrBot `DecisionBooleanQuestion` (`noul`)、`DecisionChoiceQuestion` (`choice`) 与 `DecisionScoreQuestion` (`score`)，并支持多模态输入（图片 / 音频 / 视频 / PDF）。

---

## 核心架构与协议桥接

```mermaid
flowchart LR
    CALLER["AstrBot 插件 / 读空气工作台<br/>context.decision.yes_no / choose / ask"] --> ADAPTER["GeminiDecisionProvider<br/>(幂等热重载注册)"]
    ADAPTER --> MAP["协议适配层<br/>中文键 q0..qn 映射 · 空输入保护<br/>动态舍入容差 · 多 Key 429 轮换"]
    MAP -->|HTTPS + 可选 Proxy / AI Gateway| API["Google Gemini Decisions API<br/>POST /v1beta/decisions"]
    API -->|校准概率 + 置信度 + 安全拦截解析| MAP
    MAP -->|还原原始中文键名与强类型结果| CALLER
```

### 我们替你填平的 9 个深层工程坑点（非表面包装）

| # | 隐蔽坑点 | ⚖️ Gemini裁判官的根治方案 |
|---|---|---|
| 1 | **WebUI `validate_config` 密钥类型报错** | 原生采用 `key: list[str]`（兼容 `$GEMINI_API_KEY`），100% 通过核心校验并解锁 **HTTP 429 多 Key 自动轮换** |
| 2 | **WebUI 字段隐藏与 i18n 键泄露** | 复用核心多语言 `total_timeout` / `max_concurrency` 并动态解除硬编码条件（卸载时干净恢复），零原始 i18n 键泄露 |
| 3 | **插件热重载重复注册崩溃** | 幂等注册 + 卸载清理 + `initialize()` 自动热挂载已配置实例，反复重载无感生效 |
| 4 | **`DecisionProvider.test()` 空条件/空输入报错** | 自动映射并剔除空 `true_description`/`false_description`，空 `state={}` 安全序列化为 `"{}"` |
| 5 | **2 位小数概率和 ≠ 1.00 误报异常** | 按选项数 `N` 动态计算舍入容差 `max(1e-3, N * 0.005 + 1e-6)`，彻底消除 `0.03+0.83+0.15=1.01` 误判 |
| 6 | **中文/特殊字符问题键触发 HTTP 400** | 自动映射为 `q0, q1, ...` 发送并在返回时无损还原原始中文键名 |
| 7 | **业务 JSON 的 `"type"` 与多模态块碰撞** | 普通 `dict`/`list` 统一 JSON 文本序列化；多模态通过 `GeminiDecisionInput` 显式构造 |
| 8 | **安全拦截双形态漏判** | 同时识别 HTTP 400 `error.code` 与 HTTP 200 `prompt_feedback.block_reason`，错误日志全程密钥脱敏 |
| 9 | **代理与自定义反代兼容** | 自动兼容 `/v1beta`、`/v1beta/decisions`、Cloudflare AI Gateway；显式 `proxy` 时关闭 `trust_env` 防环境变量冲突 |

---

## 30 秒快速上手

1. 安装并启用本插件后，进入 AstrBot WebUI → **模型提供商** → **决策模型** 标签页；
2. 点击新增，选择带 Google 图标的 **`Google Gemini Decisions`**；
3. 填入 Google AI Studio API Key（支持多 Key 轮换或 `$GEMINI_API_KEY`），按需配置 `proxy` 或中转 `api_base`；
4. 点击 **保存 → 测试**，或在聊天中发送 `/gemini_decision_test` 联测全部三种题型。

### 插件调用示例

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

# 3. 单次并发多题 + 评分（仍为 0 输出 Token）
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

<details>
<summary>点击展开：多模态输入示例（图片 / 音频 / 视频 / PDF）</summary>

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

</details>

---

## 安全设计与架构边界

- **密钥全程脱敏**：所有异常堆栈与日志输出自动掩码 API Key，不落盘任何明文凭据；
- **零主模型槽位占用**：作为纯原生 `DecisionProvider` 注入，不向主模型注册冗余 `@llm_tool`；
- 完整架构契约与验收指标见 [TECH_SPEC.md](TECH_SPEC.md)。

## 安装方式

```text
https://github.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision
```

## 开源许可

[MIT License](LICENSE)

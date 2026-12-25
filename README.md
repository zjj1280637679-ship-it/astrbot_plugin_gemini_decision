<div align="center">
<img src="https://raw.githubusercontent.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision/main/logo.png" width="104" height="104" alt="Gemini 裁判官">
<h1>Gemini 裁判官</h1>
<p>为 AstrBot 接入 Google Gemini Decisions，让插件用同一份输入完成判断、单选和评分。</p>
<p><strong>v1.1.2</strong> · AstrBot ≥ 4.29.4 · <a href="LICENSE">MIT</a> · <a href="CHANGELOG.md">更新记录</a></p>
</div>

## 安装与首次验证

1. 在 AstrBot 插件市场搜索「Gemini裁判官」，或通过[仓库地址](https://github.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision)安装并启用。请核对已安装版本，本文的并发限流处理从 1.1.2 起生效。
2. 打开 WebUI 的 **模型提供商 → 决策模型**，新增 **Google Gemini Decisions**。记下提供商 ID，模板预填的是 `google_gemini_decision`。
3. 在密钥列表中填入 [Google AI Studio](https://aistudio.google.com/apikey) 的 API 密钥。若已给 AstrBot 进程设置环境变量，也可以填 `$GEMINI_API_KEY`。保存并启用提供商。
4. 用管理员账号发送下面的命令。若修改过提供商 ID，请替换命令中的最后一项。

```text
/gemini_decision_test google_gemini_decision
```

命令会把一条内置的 API 故障示例发给选定服务，返回紧急故障概率、处理团队、故障等级和耗时。**联测会发起真实请求，可能消耗配额或产生费用。** 请勿把密钥发到聊天里。

省略 ID 时，命令优先选择已加载的第一个 Gemini Decisions 实例。如果没有找到，会交给 AstrBot 的默认决策提供商。因此，验证指定实例时建议带上 ID。插件设置中的 `enable_test_command` 可以关闭此命令。

安装后，其他插件可以通过 `self.context.decision` 调用它。群聊是否自动接话、何时转交工单等行为由调用方决定。

## 配置与用量

| 提供商字段 | 模板默认值 | 用途 |
| --- | --- | --- |
| `model` | `gemini-decision-1` | 决策模型 ID |
| `api_base` | `https://generativelanguage.googleapis.com` | 默认发送到 `POST /v1beta/decisions`，中转服务也需支持该协议 |
| `key` | 空 | 每项填写一把密钥或一个环境变量引用 |
| `timeout` / `total_timeout` | 5 秒 / 10 秒 | HTTP 超时和一次决策的总时间预算 |
| `max_concurrency` | 4 | 同一提供商实例允许同时处理的请求数 |
| `proxy` / `custom_headers` | 空 | 可选的网络代理和自定义请求头 |

插件设置里的 `default_model` 和 `default_api_base` 只影响新建模板。已有实例请在对应的提供商配置里修改。

插件每次接受 1 到 1,000 道题。按 [Google 的计费说明](https://aistudio.google.com/docs/pricing#gemini-decision-1)，同一次请求的共享输入计一次，每道题的说明、选项和格式也会增加输入用量。若要从同一段消息判断紧急程度和处理团队，可用一次 `ask()` 合并提问。实际费用和额度请在所用服务的控制台核对。

### 遇到 HTTP 429 时

- 配置多把密钥后，插件优先使用当前可用的密钥。并发请求收到限流响应时，只更新该请求实际使用的密钥。较晚返回的短冷却不会缩短已有期限。
- 插件从 `Retry-After` 或 Google `RetryInfo` 读取等待时间，限制在 5 到 120 秒之间，缺省为 30 秒。配置 N 把密钥时，每次决策最多追加 N − 1 次轮换尝试。
- 如果所有密钥都在冷却，插件仍会立即尝试最早到期的一把。单密钥也适用，且不会追加轮换请求。持续限流时可先降低 `max_concurrency`，并核对项目配额。
- 如果在 `custom_headers` 固定了 `Authorization` 或 `X-Goog-Api-Key`，请求始终使用该认证头。此时 429 不会改变密钥池，也不会触发轮换。

## 在其他插件里调用

以下示例按 AstrBot 4.30.4 的[判断提供商接口](https://docs.astrbot.app/dev/star/guides/ai/models.html)编写。请把方法放在已有的插件类里，并使用你实际配置的 `provider_id`。普通插件调用省略 ID 时使用 AstrBot 的默认决策提供商。

### 一次处理多道题

```python
from astrbot.api.provider import (
    DecisionBooleanQuestion,
    DecisionChoiceQuestion,
    DecisionScoreQuestion,
)


async def assess_incident(self, message: str):
    answers = await self.context.decision.ask(
        {
            "是否紧急": DecisionBooleanQuestion("是否需要立即处理？"),
            "处理团队": DecisionChoiceQuestion(
                instructions="应该交给哪个团队？",
                criteria={"infra": "服务故障", "billing": "账单或退款", "other": "其他问题"},
            ),
            "严重度": DecisionScoreQuestion(
                instructions="故障对使用的影响有多大？",
                criteria=["不影响使用", "部分功能受限", "完全不可用"],
            ),
        },
        state={"message": message},
        provider_id="google_gemini_decision",
    )
    return (
        answers["是否紧急"].probability,
        answers["处理团队"].choice,
        answers["严重度"].score,
    )
```

返回值依次是肯定概率、选项键和评分。上例的三个评分等级对应 0 到 2，分数可以带小数。若服务不可用或返回无效结果，调用方可以捕获 `astrbot.api.provider.DecisionError`。

### 只需要一个判断

```python
async def needs_refund_review(self, message: str) -> bool:
    return await self.context.decision.yes_no(
        question="用户是否在申请退款？",
        state=message,
        threshold=0.7,
        provider_id="google_gemini_decision",
    )
```

`yes_no()` 在肯定概率达到阈值时返回 `True`。只想选出一个处理分支时，可调用 `choose(question=..., criteria=..., state=..., provider_id=...)`，通过结果的 `.choice` 读取选项键。

### 传入图片

普通字典和列表会序列化成 JSON 文本。要传入图片、音频、视频或 PDF，可显式使用插件的多模态输入格式。下面的 `png` 是图片文件的原始字节。

```python
async def has_error_dialog(self, png: bytes) -> bool:
    return await self.context.decision.yes_no(
        question="截图中是否有报错弹窗？",
        state={
            "__gemini_decision_input__": [
                {"type": "image", "data": png, "mime_type": "image/png"},
            ]
        },
        provider_id="google_gemini_decision",
    )
```

多模态内容会发送到配置的服务。上传截图前请遮盖密钥和个人信息。更多输入类型见 [Google Decisions API](https://aistudio.google.com/docs/decisions-api)。

## 本地测试

使用已安装 AstrBot 及其 Dashboard 依赖的 Python 环境，另需 [httpx ≥ 0.27.0](requirements.txt) 和 Pillow。确认仓库目录名为 `astrbot_plugin_gemini_decision`，切换到它的**父目录**后运行以下命令。

```bash
python -m unittest -v astrbot_plugin_gemini_decision.test_gemini_decision
```

测试通过 `httpx.MockTransport` 模拟模型请求，无需真实 API 密钥。覆盖三种题型、多模态输入、并发限流、固定认证头和插件注册。

[技术说明](TECH_SPEC.md) · [更新记录](CHANGELOG.md) · [MIT 许可](LICENSE)

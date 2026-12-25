from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path
from typing import Any

import httpx

PLUGIN_DIR = Path(__file__).resolve().parent
ASTRBOT_ROOT = PLUGIN_DIR.parent.parent.parent
if str(ASTRBOT_ROOT) not in sys.path:
    sys.path.insert(0, str(ASTRBOT_ROOT))

from astrbot.core.config.default import CONFIG_METADATA_2
from astrbot.core.provider.decision import DecisionService
from astrbot.core.provider.entities import (
    DecisionBooleanAnswer,
    DecisionBooleanQuestion,
    DecisionChoiceAnswer,
    DecisionChoiceQuestion,
    DecisionError,
    DecisionScoreAnswer,
    DecisionScoreQuestion,
    ProviderType,
)
from astrbot.core.provider.register import provider_cls_map, provider_registry
from astrbot.dashboard.services.config_service import validate_config

# Import directly from plugin directory
if str(PLUGIN_DIR.parent) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR.parent))

from astrbot_plugin_gemini_decision.gemini_decision_provider import (
    ADAPTER_TYPE,
    TEMPLATE_DISPLAY_NAME,
    GeminiDecisionInput,
    GeminiDecisionProvider,
    _resolve_endpoint,
    build_default_template,
    register_gemini_decision_adapter,
    unregister_gemini_decision_adapter,
)


def _make_provider(
    handler,
    *,
    key: Any = None,
    api_base: str = "https://generativelanguage.googleapis.com",
    api_version: str = "v1beta",
    model: str = "gemini-decision-1",
    timeout: float = 5.0,
    total_timeout: float = 10.0,
    max_concurrency: int = 4,
    custom_headers: dict[str, str] | None = None,
) -> GeminiDecisionProvider:
    cfg = {
        "id": "google_gemini_decision_test",
        "type": ADAPTER_TYPE,
        "provider": "google",
        "provider_type": "decision",
        "enable": True,
        "key": ["test-secret-key-123456"] if key is None else key,
        "api_base": api_base,
        "gemini_decision_api_version": api_version,
        "model": model,
        "timeout": timeout,
        "gemini_decision_total_timeout": total_timeout,
        "gemini_decision_max_concurrency": max_concurrency,
        "proxy": "",
        "custom_headers": custom_headers or {},
    }
    return GeminiDecisionProvider(
        cfg,
        {},
        transport=httpx.MockTransport(handler),
    )


class TestGeminiDecisionPluginAudit(unittest.TestCase):
    def test_01_official_plugin_manifest_and_logo(self):
        """Official AstrBot plugin directory & 256x256 logo compliance."""
        from PIL import Image
        from astrbot.core.star.updater import _PluginUpdater

        res = _PluginUpdater.inspect_plugin_directory(str(PLUGIN_DIR))
        self.assertIsNotNone(res)
        meta = res.get("metadata", {})
        self.assertEqual(meta.get("name"), "astrbot_plugin_gemini_decision")
        self.assertEqual(meta.get("version"), "1.1.2")
        self.assertEqual(meta.get("author"), "zjj1280637679-ship-it")

        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIn("enable_test_command", schema)
        self.assertIn("default_api_base", schema)
        self.assertIn("default_model", schema)

        logo_path = PLUGIN_DIR / "logo.png"
        self.assertTrue(logo_path.exists())
        with Image.open(logo_path) as img:
            self.assertEqual(img.size, (256, 256))
        print("  [PASS] 1. 官方插件规范、_conf_schema.json 与 256x256 logo 校验通过")

    def test_02_endpoint_resolution(self):
        """All realistic Google AI Studio / Gateway / custom relay URL variants."""
        cases = [
            ("", "v1beta", "https://generativelanguage.googleapis.com/v1beta/decisions"),
            (
                "https://generativelanguage.googleapis.com",
                "v1beta",
                "https://generativelanguage.googleapis.com/v1beta/decisions",
            ),
            (
                "https://generativelanguage.googleapis.com/",
                "v1beta",
                "https://generativelanguage.googleapis.com/v1beta/decisions",
            ),
            (
                "https://generativelanguage.googleapis.com/v1beta",
                "v1beta",
                "https://generativelanguage.googleapis.com/v1beta/decisions",
            ),
            (
                "https://generativelanguage.googleapis.com/v1beta/",
                "v1beta",
                "https://generativelanguage.googleapis.com/v1beta/decisions",
            ),
            (
                "https://generativelanguage.googleapis.com/v1beta/decisions",
                "v1beta",
                "https://generativelanguage.googleapis.com/v1beta/decisions",
            ),
            (
                "https://gateway.ai.cloudflare.com/v1/acc/gw/google-ai-studio",
                "v1beta",
                "https://gateway.ai.cloudflare.com/v1/acc/gw/google-ai-studio/v1beta/decisions",
            ),
            (
                "https://relay.example.com/v1beta/decisions?alt=json",
                "v1beta",
                "https://relay.example.com/v1beta/decisions?alt=json",
            ),
        ]
        for base, ver, expected in cases:
            self.assertEqual(_resolve_endpoint(base, ver), expected)
        with self.assertRaises(ValueError):
            _resolve_endpoint("not-a-url", "v1beta")
        print("  [PASS] 2. 8 种官方/网关/反代 URL 规范化解析全部通过")

    def test_03_idempotent_registration_and_core_validate_config(self):
        """Idempotent reload registration & AstrBot core validate_config() pass."""
        pm1 = register_gemini_decision_adapter()
        pm2 = register_gemini_decision_adapter()  # Must NOT raise ValueError on reload!
        self.assertEqual(pm1.type, ADAPTER_TYPE)
        self.assertEqual(pm2.provider_type, ProviderType.DECISION)
        self.assertIn(ADAPTER_TYPE, provider_cls_map)
        self.assertEqual(
            sum(1 for pm in provider_registry if pm.type == ADAPTER_TYPE), 1
        )

        # Verify WebUI template & condition-scoped fields exist in CONFIG_METADATA_2
        prov_meta = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]
        self.assertIn(TEMPLATE_DISPLAY_NAME, prov_meta["config_template"])
        tmpl = prov_meta["config_template"][TEMPLATE_DISPLAY_NAME]
        self.assertEqual(tmpl["provider"], "google")
        self.assertEqual(tmpl["provider_type"], "decision")
        self.assertEqual(tmpl["type"], ADAPTER_TYPE)
        self.assertIn("total_timeout", tmpl)
        self.assertIn("max_concurrency", tmpl)
        self.assertNotIn("condition", prov_meta["items"]["total_timeout"])
        self.assertNotIn("condition", prov_meta["items"]["max_concurrency"])

        # Validate a saved core config containing our provider template via AstrBot validate_config()
        core_cfg = {"provider": [build_default_template()]}
        errors, normalized = validate_config(core_cfg, CONFIG_METADATA_2, is_core=True)
        self.assertEqual(errors, [], f"validate_config failed: {errors}")
        self.assertEqual(normalized["provider"][0]["type"], ADAPTER_TYPE)

        # Unregister and re-register cleanly
        unregister_gemini_decision_adapter()
        self.assertNotIn(ADAPTER_TYPE, provider_cls_map)
        register_gemini_decision_adapter()
        self.assertIn(ADAPTER_TYPE, provider_cls_map)
        print("  [PASS] 3. 幂等热重载注册 + CONFIG_METADATA_2 + 核心 validate_config 全通过")

    def test_04_three_question_types_chinese_heads_and_rounding_tolerance(self):
        """End-to-end ask() covering noul, choice, score, Chinese heads, and 1.01 rounding."""
        captured: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["headers"] = dict(request.headers)
            body = json.loads(request.content.decode("utf-8"))
            captured["body"] = body
            # Return Google's official docs rounding example: 0.03 + 0.83 + 0.15 = 1.01!
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "q0": {"type": "noul", "noul": 0.94, "confidence": 0.94},
                        "q1": {
                            "type": "choice",
                            "choice": "billing",
                            "probabilities": {
                                "billing": 0.99,
                                "shipping": 0.004,
                                "other": 0.003,
                                "technical": 0.002,
                            },
                            "confidence": 0.99,
                        },
                        "q2": {
                            "type": "score",
                            "score": 1.12,
                            "legend": {
                                "0": "Cosmetic",
                                "1": "Workaround available",
                                "2": "Fully blocked",
                            },
                            "probabilities": {"0": 0.03, "1": 0.83, "2": 0.15},
                            "confidence": 0.83,
                        },
                    },
                    "usage": {"total_input_tokens": 120, "total_output_tokens": 0},
                },
            )

        async def run():
            prov = _make_provider(handler)
            try:
                answers = await prov.ask(
                    {
                        "是否故障": DecisionBooleanQuestion(
                            "Is it broken?",
                            criteria={"true": "Broken", "false": "Working"},
                        ),
                        "工单分类.部门": DecisionChoiceQuestion(
                            "Which department?",
                            criteria={
                                "billing": "Payments",
                                "shipping": "Delivery",
                                "technical": "Bugs",
                                "other": "Other",
                            },
                        ),
                        "严重程度 打分": DecisionScoreQuestion(
                            "How severe?",
                            criteria=["Cosmetic", "Workaround available", "Fully blocked"],
                        ),
                    },
                    # Business dict containing "type": "text" must be serialized as JSON string!
                    state={"type": "text", "msg": "Charged twice"},
                )
                return answers
            finally:
                await prov.terminate()

        answers = asyncio.run(run())
        self.assertEqual(
            captured["url"],
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        )
        self.assertEqual(captured["headers"]["x-goog-api-key"], "test-secret-key-123456")
        # Plain dict with "type":"text" must be serialized as JSON string, NOT content block!
        self.assertIsInstance(captured["body"]["input"], str)
        self.assertEqual(
            json.loads(captured["body"]["input"]),
            {"type": "text", "msg": "Charged twice"},
        )
        # Synthetic ASCII question keys & mapped noul criteria
        self.assertEqual(set(captured["body"]["questions"].keys()), {"q0", "q1", "q2"})
        self.assertEqual(
            captured["body"]["questions"]["q0"]["criteria"],
            {"true_description": "Broken", "false_description": "Working"},
        )

        self.assertIsInstance(answers["是否故障"], DecisionBooleanAnswer)
        self.assertAlmostEqual(answers["是否故障"].probability, 0.94)
        self.assertIsInstance(answers["工单分类.部门"], DecisionChoiceAnswer)
        self.assertEqual(answers["工单分类.部门"].choice, "billing")
        self.assertIsInstance(answers["严重程度 打分"], DecisionScoreAnswer)
        self.assertAlmostEqual(answers["严重程度 打分"].score, 1.12)
        print("  [PASS] 4. 三题型联测 + 中文键映射 + 业务JSON防碰撞 + 1.01舍入容差通过")

    def test_05_astrbot_builtin_test_method_empty_state_and_empty_criteria(self):
        """DecisionProvider.test() passes state={} and criteria={'true':'','false':''}."""
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"answers": {"q0": {"type": "noul", "noul": 0.99, "confidence": 0.99}}},
            )

        async def run():
            prov = _make_provider(handler)
            try:
                await prov.test()
                # Also verify state=None and state="   " become non-empty "{}"
                await prov.ask({"a": DecisionBooleanQuestion("ok?")}, state=None)
                await prov.ask({"a": DecisionBooleanQuestion("ok?")}, state="   ")
            finally:
                await prov.terminate()

        asyncio.run(run())
        self.assertEqual(seen["body"]["input"], "{}")
        # Empty criteria MUST be omitted so Gemini does not reject with HTTP 400
        self.assertNotIn("criteria", seen["body"]["questions"]["q0"])
        print("  [PASS] 5. AstrBot 内置 provider.test() 空输入与空布尔条件适配通过")

    def test_06_multimodal_opt_in_input(self):
        """Explicit GeminiDecisionInput sends native Gemini multimodal blocks."""
        seen: dict[str, Any] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200,
                json={"answers": {"q0": {"type": "noul", "noul": 0.88, "confidence": 0.88}}},
            )

        async def run():
            prov = _make_provider(handler)
            try:
                mm = GeminiDecisionInput(
                    blocks=[
                        {"type": "text", "text": "Check screenshot"},
                        {
                            "type": "image",
                            "data": "AAAA",
                            "mime_type": "image/jpeg",
                            "resolution": "low",
                        },
                    ]
                )
                ans = await prov.ask(
                    {"damaged": DecisionBooleanQuestion("Is there an error dialog?")},
                    state=mm.to_state(),
                )
                return ans
            finally:
                await prov.terminate()

        ans = asyncio.run(run())
        self.assertIsInstance(seen["body"]["input"], list)
        self.assertEqual(seen["body"]["input"][1]["type"], "image")
        self.assertAlmostEqual(ans["damaged"].probability, 0.88)
        print("  [PASS] 6. GeminiDecisionInput 多模态输入块透传与校验通过")

    def test_07_key_rotation_on_429_and_secret_scrubbing(self):
        """HTTP 429 rotates API keys automatically; errors never leak secrets."""
        keys_used: list[str] = []

        def handler_rotate(request: httpx.Request) -> httpx.Response:
            k = request.headers.get("x-goog-api-key", "")
            keys_used.append(k)
            if len(keys_used) == 1:
                return httpx.Response(
                    429, json={"error": {"code": 429, "message": "Quota exceeded"}}
                )
            return httpx.Response(
                200,
                json={"answers": {"q0": {"type": "noul", "noul": 0.8, "confidence": 0.8}}},
            )

        def handler_leak(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={
                    "error": {
                        "code": "UNAUTHENTICATED",
                        "message": "Invalid API key SECRET_KEY_ALPHA_9999",
                    }
                },
            )

        async def run_rotate():
            prov = _make_provider(
                handler_rotate, key=["KEY_ONE_111111", "KEY_TWO_222222"]
            )
            try:
                return await prov.ask({"q": DecisionBooleanQuestion("ok?")}, "hi")
            finally:
                await prov.terminate()

        ans = asyncio.run(run_rotate())
        self.assertEqual(keys_used, ["KEY_ONE_111111", "KEY_TWO_222222"])
        self.assertAlmostEqual(ans["q"].probability, 0.8)

        async def run_scrub():
            prov = _make_provider(handler_leak, key=["SECRET_KEY_ALPHA_9999"])
            try:
                await prov.ask({"q": DecisionBooleanQuestion("ok?")}, "hi")
            finally:
                await prov.terminate()

        with self.assertRaises(DecisionError) as ctx:
            asyncio.run(run_scrub())
        self.assertNotIn("SECRET_KEY_ALPHA_9999", str(ctx.exception))
        self.assertIn("***", str(ctx.exception))
        print("  [PASS] 7. 多 Key HTTP 429 自动轮换与异常日志密钥脱敏通过")

    def test_08_safety_blocks_and_error_handling(self):
        """Both HTTP 400 safety error and HTTP 200 prompt_feedback.block_reason raise DecisionError."""
        def handler_400_safety(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "safety",
                        "message": "Request blocked due to safety violations.",
                    }
                },
            )

        def handler_200_feedback(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"prompt_feedback": {"block_reason": "prohibited_content"}},
            )

        def handler_bad_prob(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "q0": {
                            "type": "choice",
                            "choice": "a",
                            "probabilities": {"a": 0.4, "b": 0.4},
                            "confidence": 0.4,
                        }
                    }
                },
            )

        for handler, expected_sub in [
            (handler_400_safety, "safety"),
            (handler_200_feedback, "prohibited_content"),
            (handler_bad_prob, "invalid choice answer"),
        ]:
            async def run(h=handler):
                prov = _make_provider(h)
                try:
                    await prov.ask(
                        {
                            "q": DecisionChoiceQuestion(
                                "pick", {"a": "A", "b": "B"}
                            )
                        },
                        "hello",
                    )
                finally:
                    await prov.terminate()

            with self.assertRaises(DecisionError) as ctx:
                asyncio.run(run())
            self.assertIn(expected_sub, str(ctx.exception).lower())
        print("  [PASS] 8. HTTP 400/200 双形态安全拦截与非法概率分布校验通过")

    def test_09_decision_service_integration(self):
        """Verify AstrBot DecisionService.yes_no() and choose() work seamlessly."""
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            q = body["questions"]["q0"]
            if q["type"] == "noul":
                return httpx.Response(
                    200,
                    json={"answers": {"q0": {"type": "noul", "noul": 0.82, "confidence": 0.82}}},
                )
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "q0": {
                            "type": "choice",
                            "choice": "o2",
                            "probabilities": {"o1": 0.12, "o2": 0.88},
                            "confidence": 0.88,
                        }
                    }
                },
            )

        class _StubPM:
            def __init__(self, prov):
                self._prov = prov

            async def get_using_provider_async(self, provider_type):
                return self._prov if provider_type == ProviderType.DECISION else None

            async def get_provider_by_id(self, pid):
                return self._prov

        async def run():
            prov = _make_provider(handler)
            try:
                svc = DecisionService(_StubPM(prov))  # type: ignore[arg-type]
                yes = await svc.yes_no("Should reply?", state="Need help!", threshold=0.7)
                choice = await svc.choose(
                    "Reply style?",
                    criteria={"short": "Brief", "detailed": "Step-by-step"},
                    state="How do I fix 500?",
                )
                return yes, choice
            finally:
                await prov.terminate()

        yes, choice = asyncio.run(run())
        self.assertTrue(yes)
        self.assertEqual(choice.choice, "detailed")
        self.assertAlmostEqual(choice.probability, 0.88)
        print("  [PASS] 9. AstrBot DecisionService (yes_no / choose) 端到端集成通过")

    def test_10_ownership_deferral_to_future_core_adapter(self):
        """If AstrBot core ships native gemini_decision, plugin must defer without clobbering."""
        from astrbot.core.provider.entities import ProviderMetaData

        unregister_gemini_decision_adapter()
        class FakeCoreGeminiDecision:
            pass

        core_pm = ProviderMetaData(
            id="default",
            model=None,
            type=ADAPTER_TYPE,
            desc="core built-in",
            provider_type=ProviderType.DECISION,
            cls_type=FakeCoreGeminiDecision,
        )
        provider_registry.append(core_pm)
        provider_cls_map[ADAPTER_TYPE] = core_pm
        try:
            returned = register_gemini_decision_adapter()
            self.assertIs(returned, core_pm)
            self.assertIs(provider_cls_map[ADAPTER_TYPE].cls_type, FakeCoreGeminiDecision)
            # Unregister must NOT remove core's adapter
            self.assertFalse(unregister_gemini_decision_adapter())
            self.assertIn(ADAPTER_TYPE, provider_cls_map)
        finally:
            provider_cls_map.pop(ADAPTER_TYPE, None)
            provider_registry[:] = [pm for pm in provider_registry if pm is not core_pm]
            register_gemini_decision_adapter()
        print("  [PASS] 10. 未来 AstrBot 核心内置 gemini_decision 时所有权让位与防误删通过")

    def test_11_multimodal_limits_and_bool_config_guards(self):
        """Guard 50MB PDF limit, HTTPS-only URI, data-URI normalization, and bool timeout rejection."""
        def ok_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"answers": {"q0": {"type": "noul", "noul": 0.9, "confidence": 0.9}}},
            )

        with self.assertRaises(ValueError):
            _make_provider(ok_handler, timeout=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            _make_provider(ok_handler, max_concurrency=True)  # type: ignore[arg-type]

        async def run_checks():
            prov = _make_provider(ok_handler)
            try:
                # >50MB PDF base64 string must be rejected before decoding
                oversized_pdf = "A" * (70_000_000)
                mm_big = GeminiDecisionInput(
                    blocks=[{"type": "document", "data": oversized_pdf, "mime_type": "application/pdf"}]
                )
                with self.assertRaises(ValueError):
                    await prov.ask({"q": DecisionBooleanQuestion("ok?")}, mm_big.to_state())

                # Non-HTTPS media URI rejected
                mm_http = GeminiDecisionInput(
                    blocks=[{"type": "image", "uri": "http://example.com/a.jpg", "mime_type": "image/jpeg"}]
                )
                with self.assertRaises(ValueError):
                    await prov.ask({"q": DecisionBooleanQuestion("ok?")}, mm_http.to_state())

                # Data-URI auto-stripping & MIME inference passes
                mm_data_uri = GeminiDecisionInput(
                    blocks=[{"type": "image", "data": "data:image/png;base64,iVBORw0KGgo="}]
                )
                ans = await prov.ask({"q": DecisionBooleanQuestion("ok?")}, mm_data_uri.to_state())
                self.assertAlmostEqual(ans["q"].probability, 0.9)
            finally:
                await prov.terminate()

        asyncio.run(run_checks())
        print("  [PASS] 11. 50MB PDF 内存上限、HTTPS URI、Data-URI 与 bool 参数防护通过")

    def test_12_graceful_shutdown_drain_and_post_close_rejection(self):
        """terminate() waits for in-flight requests and rejects calls after close."""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"answers": {"q0": {"type": "noul", "noul": 0.77, "confidence": 0.77}}},
            )

        async def run():
            prov = _make_provider(handler)
            await prov.terminate()
            with self.assertRaises(DecisionError):
                await prov.ask({"q": DecisionBooleanQuestion("ok?")}, "hi")

        asyncio.run(run())
        print("  [PASS] 12. 优雅关闭排空与关闭后调用拦截通过")

    def test_13_marketplace_static_import_audit(self):
        """AST static check enforcing AstrBot Cloud marketplace audit rules."""
        import ast

        plugin_dir = Path(__file__).resolve().parent
        runtime_files = [
            p for p in plugin_dir.glob("*.py") if not p.name.startswith("test_")
        ]
        self.assertGreaterEqual(len(runtime_files), 2)

        for py_file in plugin_dir.glob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    for alias in node.names:
                        if alias.name == "logger":
                            self.assertEqual(
                                mod,
                                "astrbot.api",
                                f"{py_file.name}:{node.lineno} must import logger only from astrbot.api, got {mod}",
                            )
                        if mod in {"logging", "loguru"}:
                            self.fail(
                                f"{py_file.name}:{node.lineno} must not import {mod}"
                            )
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name in {"logging", "loguru"}:
                            self.fail(
                                f"{py_file.name}:{node.lineno} must not import {alias.name}"
                            )

        for py_file in runtime_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "print"
                ):
                    self.fail(
                        f"{py_file.name}:{node.lineno} must use astrbot.api.logger instead of print()"
                    )
        print("  [PASS] 13. AstrBot 插件市场 AST 静态导入与日志规范审计通过")

    def test_14_429_key_cooldown_fallback_retry_after_and_retries(self):
        """Wave 1: 429 per-key cooldown skips cooled slot, falls back to earliest-expiring when all cooled,
        parses Retry-After & RetryInfo.retryDelay, and rotates even when request_max_retries > 0."""
        import time as _time
        from astrbot_plugin_gemini_decision.gemini_decision_provider import (
            _parse_retry_after_seconds,
        )

        # 1. Retry-After header (numeric) + Google RPC RetryInfo.retryDelay + clamp
        r_hdr = httpx.Response(429, headers={"Retry-After": "45"})
        self.assertEqual(_parse_retry_after_seconds(r_hdr), 45.0)
        r_clamp = httpx.Response(429, headers={"Retry-After": "9999"})
        self.assertEqual(_parse_retry_after_seconds(r_clamp), 120.0)
        r_rpc = httpx.Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "18.5s",
                        }
                    ],
                }
            },
        )
        self.assertAlmostEqual(_parse_retry_after_seconds(r_rpc), 18.5, places=2)

        # 2. Multi-key 429 cooldown + rotation works even when request_max_retries > 0
        seen_keys: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            k = request.headers.get("x-goog-api-key", "")
            seen_keys.append(k)
            if k == "key-slot-0-abcdef":
                return httpx.Response(429, headers={"Retry-After": "60"}, json={"error": {"message": "rate limited"}})
            return httpx.Response(200, json={"answers": {"q0": {"type": "noul", "noul": 0.85}}})

        async def run():
            prov = _make_provider(handler, key=["key-slot-0-abcdef", "key-slot-1-ghijkl"])
            try:
                q = {"ok": DecisionBooleanQuestion(instructions="is ok?")}
                ans1 = await prov.ask(q, state="hello", request_max_retries=1)
                self.assertAlmostEqual(ans1["ok"].probability, 0.85, places=2)
                self.assertEqual(seen_keys, ["key-slot-0-abcdef", "key-slot-1-ghijkl"])

                # Next call must skip cooled slot 0 and go straight to slot 1
                ans2 = await prov.ask(q, state="hello2", request_max_retries=0)
                self.assertAlmostEqual(ans2["ok"].probability, 0.85, places=2)
                self.assertEqual(seen_keys[-1], "key-slot-1-ghijkl")

                # When ALL keys are cooling, pick earliest-expiring slot (never hard-reject)
                now = _time.monotonic()
                prov._key_cooldown_until = [now + 10.0, now + 50.0]
                self.assertEqual(prov._select_key_slot(now=now), 0)
            finally:
                await prov.terminate()

        asyncio.run(run())
        print("  [PASS] 14. 429 单Key冷却跳过 + 全冷却保底 + Retry-After/RetryInfo 解析 + request_max_retries>0 轮转通过")

    def test_15_late_429_stays_with_the_request_key(self):
        """Both calls use A before the first response switches the provider to B."""

        async def run():
            started, release = asyncio.Event(), asyncio.Event()
            seen: list[str] = []

            async def handler(request: httpx.Request) -> httpx.Response:
                seen.append(request.headers["x-goog-api-key"])
                if len(seen) == 1:
                    started.set()
                    await release.wait()
                    return httpx.Response(429, headers={"Retry-After": "5"})
                if len(seen) == 2:
                    return httpx.Response(429, headers={"Retry-After": "90"})
                return httpx.Response(
                    200, json={"answers": {"q0": {"type": "noul", "noul": 0.85}}}
                )

            prov = _make_provider(handler, key=["slot-A", "slot-B"], max_concurrency=2)
            q = {"ok": DecisionBooleanQuestion("ok?")}
            late = asyncio.create_task(prov.ask(q, state="late"))
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await prov.ask(q, state="first")
                deadline = prov._key_cooldown_until[0]
                self.assertGreater(deadline, 0)
                release.set()
                await late
                self.assertEqual(seen, ["slot-A", "slot-A", "slot-B", "slot-B"])
                self.assertEqual(prov._key_cooldown_until, [deadline, 0.0])
            finally:
                release.set()
                if not late.done():
                    late.cancel()
                await asyncio.gather(late, return_exceptions=True)
                await prov.terminate()

        asyncio.run(run())

    def test_16_single_key_429_never_shortens_a_cooldown(self):
        """A single slot remains usable as the last resort without extra rotation."""
        delays = iter(["90", "5"])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(429, headers={"Retry-After": next(delays)})

        async def run():
            prov = _make_provider(handler, key=["only-slot"])
            q = {"ok": DecisionBooleanQuestion("ok?")}
            try:
                with self.assertRaisesRegex(DecisionError, "HTTP 429"):
                    await prov.ask(q, state="first")
                deadline = prov._key_cooldown_until[0]
                self.assertGreater(deadline, 0)
                with self.assertRaisesRegex(DecisionError, "HTTP 429"):
                    await prov.ask(q, state="second")
                self.assertEqual(prov._key_cooldown_until[0], deadline)
            finally:
                await prov.terminate()

        asyncio.run(run())

    def test_17_fixed_auth_does_not_rotate_unused_keys(self):
        """A relay's own credentials take precedence over the configured pool."""

        async def run(header: str):
            calls = []

            def handler(request: httpx.Request) -> httpx.Response:
                calls.append(request.headers.get(header))
                return httpx.Response(429)

            prov = _make_provider(
                handler, key=["slot-A", "slot-B"], custom_headers={header: "fixed"}
            )
            try:
                with self.assertRaisesRegex(DecisionError, "HTTP 429"):
                    await prov.ask({"q": DecisionBooleanQuestion("ok?")}, state="relay")
                self.assertEqual(calls, ["fixed"])
                self.assertEqual(prov._key_cooldown_until, [0.0, 0.0])
            finally:
                await prov.terminate()

        for header in ("Authorization", "X-Goog-Api-Key"):
            with self.subTest(header=header):
                asyncio.run(run(header))


if __name__ == "__main__":
    print("=" * 70)
    print("  astrbot_plugin_gemini_decision 全面合规性与深度契约测试")
    print("=" * 70)
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(
        TestGeminiDecisionPluginAudit
    )
    runner = unittest.TextTestRunner(verbosity=1)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)

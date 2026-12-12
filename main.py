from __future__ import annotations

import importlib
import sys
import time
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import (
    DecisionBooleanQuestion,
    DecisionChoiceQuestion,
    DecisionError,
    DecisionScoreQuestion,
)
from astrbot.api.star import Context, Star, register

from . import gemini_decision_provider as _gdp_mod

if _gdp_mod.__name__ in sys.modules:
    _gdp_mod = importlib.reload(_gdp_mod)

ADAPTER_TYPE = _gdp_mod.ADAPTER_TYPE
DEFAULT_API_BASE = _gdp_mod.DEFAULT_API_BASE
DEFAULT_MODEL = _gdp_mod.DEFAULT_MODEL
GeminiDecisionInput = _gdp_mod.GeminiDecisionInput
GeminiDecisionProvider = _gdp_mod.GeminiDecisionProvider
register_gemini_decision_adapter = _gdp_mod.register_gemini_decision_adapter
unregister_gemini_decision_adapter = _gdp_mod.unregister_gemini_decision_adapter

# Register immediately on module import so ProviderManager.initialize() (which runs
# right after PluginManager.reload() during AstrBot boot) always sees gemini_decision.
register_gemini_decision_adapter()

__all__ = [
    "ADAPTER_TYPE",
    "GeminiDecisionInput",
    "GeminiDecisionPlugin",
    "GeminiDecisionProvider",
]


@register(
    "astrbot_plugin_gemini_decision",
    "zjj1280637679-ship-it",
    "为 AstrBot 决策模型（Decision Provider）新增 Google Gemini Decisions API (gemini-decision-1) 供应商支持",
    "1.1.1",
    "https://github.com/zjj1280637679-ship-it/astrbot_plugin_gemini_decision",
)
class GeminiDecisionPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.enable_test_command: bool = bool(
            self.config.get("enable_test_command", True)
        )
        self.default_api_base: str = (
            str(self.config.get("default_api_base") or DEFAULT_API_BASE).strip()
            or DEFAULT_API_BASE
        )
        self.default_model: str = (
            str(self.config.get("default_model") or DEFAULT_MODEL).strip()
            or DEFAULT_MODEL
        )

        # Re-apply registration with user's configured default template values
        register_gemini_decision_adapter(
            api_base=self.default_api_base,
            model=self.default_model,
        )

    async def initialize(self) -> None:
        """Hot-load or refresh any configured gemini_decision providers when the
        plugin is installed or reloaded while AstrBot is already running.
        """
        pm = getattr(self.context, "provider_manager", None)
        if pm is None:
            return

        providers_cfg = list(getattr(pm, "providers_config", []) or [])
        inst_map = getattr(pm, "inst_map", {}) or {}
        reloaded = 0

        for cfg in providers_cfg:
            if not isinstance(cfg, dict):
                continue
            if cfg.get("type") != ADAPTER_TYPE or not cfg.get("enable", False):
                continue
            pid = cfg.get("id")
            if not pid:
                continue
            existing = inst_map.get(pid)
            # Reload if not instantiated yet or instantiated from a stale class before reload
            if existing is None or type(existing) is not GeminiDecisionProvider:
                try:
                    await pm.reload(cfg)
                    reloaded += 1
                except Exception as exc:
                    logger.error(
                        f"[Gemini Decision] Failed to hot-load provider {pid}: {exc}"
                    )

        if reloaded:
            logger.info(
                f"[Gemini Decision] Hot-loaded {reloaded} configured gemini_decision provider(s)."
            )

    async def terminate(self) -> None:
        """Clean up adapter registration on plugin unload/disable."""
        unregister_gemini_decision_adapter()
        logger.info("[Gemini Decision] Plugin terminated and adapter unregistered.")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("gemini_decision_test")
    async def cmd_gemini_decision_test(
        self, event: AstrMessageEvent, provider_id: str = ""
    ):
        """管理员诊断指令：测试 Google Gemini 决策模型（支持 yes/no、choice、score 联测）"""
        if not self.enable_test_command:
            return

        decision_service = getattr(self.context, "decision", None)
        if decision_service is None:
            yield event.plain_result(
                "❌ 当前 AstrBot 版本未暴露 context.decision 服务（需要 AstrBot v4.29.4+）。"
            )
            return

        pm = getattr(self.context, "provider_manager", None)
        target_id = provider_id.strip() or None
        if target_id is None and pm is not None:
            # Prefer an enabled gemini_decision provider if caller didn't specify one
            for inst in getattr(pm, "decision_provider_insts", []) or []:
                if isinstance(inst, GeminiDecisionProvider):
                    target_id = inst.meta().id
                    break

        t0 = time.perf_counter()
        try:
            answers = await decision_service.ask(
                {
                    "is_urgent": DecisionBooleanQuestion(
                        instructions="Does this message describe an urgent service outage?",
                        criteria={
                            "true": "Users cannot access the service or production is down.",
                            "false": "General question, feature request, or minor UI issue.",
                        },
                    ),
                    "category": DecisionChoiceQuestion(
                        instructions="Which team should handle this message?",
                        criteria={
                            "infra": "Server outage, network failure, or database downtime.",
                            "billing": "Payments, invoices, or refunds.",
                            "general": "General inquiries or feedback.",
                        },
                    ),
                    "severity": DecisionScoreQuestion(
                        instructions="How severe is this incident?",
                        criteria=[
                            "Cosmetic or informational",
                            "Degraded experience with workaround",
                            "Complete outage affecting users",
                        ],
                    ),
                },
                state={
                    "message": "Production API has been returning HTTP 503 for all users for 10 minutes."
                },
                provider_id=target_id,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000
            b_ans: Any = answers["is_urgent"]
            c_ans: Any = answers["category"]
            s_ans: Any = answers["severity"]
            yield event.plain_result(
                f"✅ Gemini 决策模型连通性与三题型实测通过（{elapsed_ms:.0f} ms）\n"
                f"• Provider: {target_id or '(default)'}\n"
                f"• [noul] is_urgent: P(yes)={b_ans.probability:.3f}\n"
                f"• [choice] category: {c_ans.choice} (p={c_ans.probability:.3f}, conf={c_ans.confidence:.3f})\n"
                f"• [score] severity: {s_ans.score:.2f} / 2.00 (conf={s_ans.confidence:.3f})"
            )
        except DecisionError as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            yield event.plain_result(
                f"❌ 决策模型测试失败（{elapsed_ms:.0f} ms）：{exc}"
            )
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            yield event.plain_result(
                f"❌ 决策模型测试异常（{elapsed_ms:.0f} ms）：{type(exc).__name__}: {exc}"
            )

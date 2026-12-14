from __future__ import annotations

import asyncio
import email.utils
import json
import math
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeGuard

import httpx

from astrbot.api import logger
from astrbot.api.provider import (
    DecisionAnswer,
    DecisionBooleanAnswer,
    DecisionBooleanQuestion,
    DecisionChoiceAnswer,
    DecisionChoiceQuestion,
    DecisionError,
    DecisionProvider,
    DecisionQuestion,
    DecisionScoreAnswer,
    DecisionScoreQuestion,
    DecisionState,
    ProviderMetaData,
    ProviderType,
)
from astrbot.core.provider.register import provider_cls_map, provider_registry
from astrbot.core.provider.sources.request_retry import retry_provider_request
from astrbot.core.utils.network_utils import log_connection_failure

ADAPTER_TYPE = "gemini_decision"
PLUGIN_OWNER_TAG = "astrbot_plugin_gemini_decision"
TEMPLATE_DISPLAY_NAME = "Google Gemini Decisions"
DEFAULT_API_BASE = "https://generativelanguage.googleapis.com"
DEFAULT_API_VERSION = "v1beta"
DEFAULT_MODEL = "gemini-decision-1"
DEFAULT_TIMEOUT = 5.0
DEFAULT_TOTAL_TIMEOUT = 10.0
DEFAULT_MAX_CONCURRENCY = 4
DEFAULT_KEY_COOLDOWN_SECONDS = 30.0
MIN_KEY_COOLDOWN_SECONDS = 5.0
MAX_KEY_COOLDOWN_SECONDS = 120.0

# Gemini Decisions API limits (https://aistudio.google.com/docs/decisions-api)
MAX_QUESTIONS_PER_REQUEST = 1000
MIN_CHOICES = 2
MAX_CHOICES = 255
MIN_SCORE_LEVELS = 2
MAX_SCORE_LEVELS = 255
MAX_OPTION_KEY_CHARS = 128
MAX_OPTION_KEY_BYTES = 512
MAX_INLINE_MEDIA_BYTES = 100_000_000
MAX_INLINE_PDF_BYTES = 50_000_000
_VALID_MEDIA_RESOLUTIONS = frozenset({"low", "medium", "high", "ultra_high"})
_SAFETY_ERROR_CODES = frozenset(
    {"safety", "prohibited_content", "blocklist", "image_safety", "content_blocked"}
)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Gemini returns calibrated probabilities often rounded to 2 decimal places
# (e.g. official docs: 0.03 + 0.83 + 0.15 = 1.01). Allow 0.005 rounding per
# option/level plus floating-point epsilon so valid responses never fail.
_PROBABILITY_PER_OPTION_ROUNDING = 0.005
_PROBABILITY_BASE_TOLERANCE = 1e-3
_RESPONSE_SUMMARY_CHARS = 500
_API_VERSION_PATH_RE = re.compile(r"/(?:v\d+(?:alpha|beta)?)$")
_VALID_MULTIMODAL_TYPES = frozenset({"text", "image", "audio", "video", "document"})
_MULTIMODAL_WRAPPER_KEY = "__gemini_decision_input__"


@dataclass(frozen=True, slots=True)
class GeminiDecisionInput:
    """Explicit opt-in container for Gemini Decisions multimodal input blocks.

    Plain dicts/lists passed as ``state`` are always serialized as JSON text so
    arbitrary business keys (such as ``"type"``) never collide with Gemini
    content blocks. Wrap validated Gemini content blocks in
    ``GeminiDecisionInput(blocks=[...])`` (or ``{"__gemini_decision_input__": [...]}``)
    when you intentionally want to send image/audio/video/PDF blocks.
    """

    blocks: Sequence[Mapping[str, Any]]

    def to_state(self) -> dict[str, Any]:
        return {_MULTIMODAL_WRAPPER_KEY: [dict(b) for b in self.blocks]}


def _is_finite_number(value: Any) -> TypeGuard[float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_unit_number(value: Any) -> TypeGuard[float]:
    return _is_finite_number(value) and 0.0 <= value <= 1.0


def _summarize_response(value: Any) -> str:
    summary = json.dumps(value, ensure_ascii=False, default=str)
    if len(summary) <= _RESPONSE_SUMMARY_CHARS:
        return summary
    return f"{summary[: _RESPONSE_SUMMARY_CHARS - 3]}..."


def _scrub_secrets(text: str, secrets: Sequence[str]) -> str:
    cleaned = text
    for secret in secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "***")
    return cleaned


def _validate_option_key(option_id: str, head: str) -> None:
    if not option_id:
        raise ValueError(f"question {head} option key must not be empty")
    if len(option_id) > MAX_OPTION_KEY_CHARS:
        raise ValueError(
            f"question {head} option key exceeds {MAX_OPTION_KEY_CHARS} characters"
        )
    if len(option_id.encode("utf-8")) > MAX_OPTION_KEY_BYTES:
        raise ValueError(
            f"question {head} option key exceeds {MAX_OPTION_KEY_BYTES} UTF-8 bytes"
        )
    if option_id[0] == " " or option_id[-1] == " ":
        raise ValueError(
            f"question {head} option key must not have leading or trailing spaces"
        )
    for ch in option_id:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or (0x80 <= code <= 0x9F):
            raise ValueError(
                f"question {head} option key must not contain control characters"
            )
        if ch.isspace() and ch != " ":
            raise ValueError(
                f"question {head} option key must not contain non-ASCII or control whitespace"
            )


def _resolve_endpoint(api_base: str, api_version: str) -> str:
    """Resolve Gemini Decisions REST endpoint from base URL and API version.

    Handles:
    - empty string -> https://generativelanguage.googleapis.com/v1beta/decisions
    - https://generativelanguage.googleapis.com[/] -> .../v1beta/decisions
    - https://generativelanguage.googleapis.com/v1beta[/] -> .../v1beta/decisions
    - https://.../v1beta/decisions[?query] -> preserved as-is
    - Cloudflare AI Gateway / custom relays -> appends /{api_version}/decisions
    """
    raw_base = (api_base or "").strip() or DEFAULT_API_BASE
    version = (api_version or DEFAULT_API_VERSION).strip().strip("/") or DEFAULT_API_VERSION
    parsed = httpx.URL(raw_base)
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        raise ValueError(f"Invalid Gemini decision api_base URL: {raw_base!r}")

    path_bytes, sep, query = parsed.raw_path.partition(b"?")
    path_str = path_bytes.decode("ascii", errors="strict").rstrip("/")

    if path_str.endswith("/decisions"):
        final_path = path_str
    elif _API_VERSION_PATH_RE.search(path_str):
        final_path = f"{path_str}/decisions"
    else:
        final_path = f"{path_str}/{version}/decisions"

    return str(parsed.copy_with(raw_path=final_path.encode("ascii") + sep + query))


def _extract_api_keys(provider_config: Mapping[str, Any]) -> list[str]:
    """Extract and normalize API keys from ``key`` (list or str), ``api_key``, or env."""
    raw = provider_config.get("key")
    keys: list[str] = []

    if isinstance(raw, str):
        if raw.strip():
            keys.append(raw.strip())
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("Gemini decision API key entries must be strings")
            stripped = item.strip()
            if stripped:
                keys.append(stripped)
    elif raw is not None:
        raise ValueError("Gemini decision API key must be a string or list of strings")

    if not keys:
        fallback = provider_config.get("api_key")
        if isinstance(fallback, str) and fallback.strip():
            keys.append(fallback.strip())

    # Resolve $ENV_VAR / ${ENV_VAR} if ProviderManager didn't already resolve them
    resolved: list[str] = []
    for key in keys:
        if key.startswith("$"):
            env_name = key[1:]
            if env_name.startswith("{") and env_name.endswith("}"):
                env_name = env_name[1:-1]
            if env_name:
                val = os.getenv(env_name, "").strip()
                if val:
                    resolved.append(val)
                else:
                    logger.warning(
                        f"[Gemini Decision] Environment variable {env_name} is not set"
                    )
                continue
        resolved.append(key)

    return resolved


def _serialize_decision_input(state: DecisionState | GeminiDecisionInput | None) -> str | list[dict[str, Any]]:
    """Convert AstrBot DecisionState into a non-empty Gemini Decisions ``input``."""
    if isinstance(state, GeminiDecisionInput):
        return _validate_multimodal_blocks(state.blocks)

    if state is None:
        return "{}"

    if isinstance(state, str):
        # Gemini Decisions API rejects empty input; preserve non-empty strings verbatim.
        return state if state.strip() else "{}"

    if isinstance(state, dict):
        if (
            len(state) == 1
            and _MULTIMODAL_WRAPPER_KEY in state
            and isinstance(state[_MULTIMODAL_WRAPPER_KEY], list)
        ):
            return _validate_multimodal_blocks(state[_MULTIMODAL_WRAPPER_KEY])
        try:
            return json.dumps(state, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Gemini decision state is not JSON serializable: {exc}"
            ) from exc

    if isinstance(state, list):
        try:
            return json.dumps(state, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Gemini decision state is not JSON serializable: {exc}"
            ) from exc

    raise ValueError(
        "Gemini decision state must be a string, dict, list, or GeminiDecisionInput"
    )


def _coerce_positive_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be finite and greater than 0")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{field_name} must be finite and greater than 0")
    return parsed


def _coerce_positive_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be greater than 0")
    parsed = int(value)
    if parsed <= 0:
        raise ValueError(f"{field_name} must be greater than 0")
    return parsed


def _estimate_base64_bytes(b64_text: str) -> int:
    """Estimate decoded byte length from base64 string without allocating decoded bytes."""
    length = len(b64_text)
    padding = 2 if b64_text.endswith("==") else (1 if b64_text.endswith("=") else 0)
    return max(0, (length // 4) * 3 - padding)


def _validate_multimodal_blocks(blocks: Sequence[Any]) -> list[dict[str, Any]]:
    if not blocks:
        raise ValueError("Gemini decision multimodal input blocks must not be empty")
    normalized: list[dict[str, Any]] = []
    inline_total_bytes = 0
    for idx, block in enumerate(blocks):
        if not isinstance(block, Mapping):
            raise ValueError(f"Multimodal input block[{idx}] must be a mapping")
        block_type = block.get("type")
        if block_type not in _VALID_MULTIMODAL_TYPES:
            raise ValueError(
                f"Multimodal input block[{idx}] has unsupported type {block_type!r}; "
                f"expected one of {sorted(_VALID_MULTIMODAL_TYPES)}"
            )
        item = dict(block)
        if block_type == "text":
            text_val = item.get("text")
            if not isinstance(text_val, str) or not text_val:
                raise ValueError(f"Multimodal text block[{idx}] requires non-empty 'text'")
            normalized.append(item)
            continue

        # Media / document block validation (aligns with Gemini Decisions API & AstrBot #11095)
        data = item.get("data")
        uri = item.get("uri")
        if (data is None) == (uri is None):
            raise ValueError(
                f"Multimodal {block_type} block[{idx}] requires exactly one of 'data' or 'uri'"
            )
        if data is not None:
            if isinstance(data, (bytes, bytearray)):
                import base64

                media_bytes = len(data)
                if block_type == "document" and media_bytes > MAX_INLINE_PDF_BYTES:
                    raise ValueError("Gemini inline PDF exceeds 50 MB limit")
                inline_total_bytes += media_bytes
                if inline_total_bytes > MAX_INLINE_MEDIA_BYTES:
                    raise ValueError("Gemini inline media exceeds 100 MB per request limit")
                item["data"] = base64.b64encode(bytes(data)).decode("ascii")
            elif isinstance(data, str) and data:
                b64_payload = data
                if b64_payload.startswith("data:") and ";base64," in b64_payload:
                    header, b64_payload = b64_payload.split(";base64,", 1)
                    inferred_mime = header[len("data:") :].strip()
                    if inferred_mime and not item.get("mime_type"):
                        item["mime_type"] = inferred_mime
                    item["data"] = b64_payload
                media_bytes = _estimate_base64_bytes(b64_payload)
                if block_type == "document" and media_bytes > MAX_INLINE_PDF_BYTES:
                    raise ValueError("Gemini inline PDF exceeds 50 MB limit")
                inline_total_bytes += media_bytes
                if inline_total_bytes > MAX_INLINE_MEDIA_BYTES:
                    raise ValueError("Gemini inline media exceeds 100 MB per request limit")
            else:
                raise ValueError(
                    f"Multimodal {block_type} block[{idx}] 'data' must be non-empty base64 string or bytes"
                )
        else:
            if not isinstance(uri, str) or not uri.strip():
                raise ValueError(f"Multimodal {block_type} block[{idx}] 'uri' must be a non-empty HTTPS URI")
            try:
                parsed_uri = httpx.URL(uri.strip())
            except httpx.InvalidURL:
                raise ValueError(f"Multimodal {block_type} block[{idx}] has invalid URI") from None
            if parsed_uri.scheme != "https" or not parsed_uri.host:
                raise ValueError(
                    f"Multimodal {block_type} block[{idx}] 'uri' must use HTTPS"
                )
            item["uri"] = uri.strip()

        mime = item.get("mime_type")
        if not isinstance(mime, str) or not mime.strip():
            raise ValueError(f"Multimodal {block_type} block[{idx}] requires non-empty 'mime_type'")
        item["mime_type"] = mime.strip()

        resolution = item.get("resolution")
        if resolution is not None:
            if block_type == "audio" or resolution not in _VALID_MEDIA_RESOLUTIONS:
                raise ValueError(
                    f"Multimodal {block_type} block[{idx}] has unsupported resolution {resolution!r}"
                )
            if resolution == "ultra_high" and block_type != "image":
                raise ValueError("ultra_high resolution is supported for image blocks only")

        normalized.append(item)
    return normalized


def _extract_error_detail(response: httpx.Response, secrets: Sequence[str]) -> tuple[str | None, str]:
    """Parse Gemini JSON error payload cleanly without leaking secrets."""
    try:
        payload = response.json()
    except Exception:
        return None, ""

    if not isinstance(payload, Mapping):
        return None, ""

    err = payload.get("error")
    if isinstance(err, Mapping):
        code = err.get("code") or err.get("status")
        msg = err.get("message") or ""
        code_str = str(code) if code is not None else None
        msg_str = _scrub_secrets(str(msg).strip(), secrets)[:300]
        return code_str, msg_str

    return None, ""


def _parse_retry_after_seconds(
    response: httpx.Response,
    *,
    default_seconds: float = DEFAULT_KEY_COOLDOWN_SECONDS,
) -> float:
    """Parse 429 cooldown delay from HTTP Retry-After (seconds or HTTP-date)
    or Google RPC error.details[google.rpc.RetryInfo].retryDelay, clamped to [5, 120]s."""
    parsed_delay: float | None = None

    raw_hdr = (response.headers.get("retry-after") or "").strip()
    if raw_hdr:
        try:
            val = float(raw_hdr)
            if math.isfinite(val):
                parsed_delay = val
        except ValueError:
            try:
                dt = email.utils.parsedate_to_datetime(raw_hdr)
                if dt is not None:
                    now_ts = time.time()
                    parsed_delay = dt.timestamp() - now_ts
            except Exception:
                pass

    if parsed_delay is None:
        try:
            payload = response.json()
        except Exception:
            payload = None
        if isinstance(payload, Mapping):
            err = payload.get("error")
            details = err.get("details") if isinstance(err, Mapping) else None
            if isinstance(details, list):
                for item in details:
                    if not isinstance(item, Mapping):
                        continue
                    t = str(item.get("@type") or "")
                    if t.endswith("google.rpc.RetryInfo") or "retryDelay" in item:
                        rd = str(item.get("retryDelay") or "").strip()
                        if rd.endswith("s"):
                            rd = rd[:-1].strip()
                        try:
                            val = float(rd)
                            if math.isfinite(val):
                                parsed_delay = val
                                break
                        except ValueError:
                            continue

    if parsed_delay is None:
        parsed_delay = default_seconds
    return max(MIN_KEY_COOLDOWN_SECONDS, min(MAX_KEY_COOLDOWN_SECONDS, float(parsed_delay)))


class GeminiDecisionProvider(DecisionProvider):
    """Decision provider backed by Google's native Gemini Decisions API
    (``POST /v1beta/decisions``, model ``gemini-decision-1``).

    Implements AstrBot's ``DecisionProvider`` contract cleanly:
    - Supports ``DecisionBooleanQuestion`` (``noul``), ``DecisionChoiceQuestion``
      (``choice``), and ``DecisionScoreQuestion`` (``score``) in parallel batch calls.
    - Maps caller question heads to ASCII-safe ``q0, q1, ...`` keys so Chinese or
      arbitrary caller identifiers never trigger HTTP 400 key-pattern rejections.
    - Adapts AstrBot boolean ``criteria`` (``true``/``false``) to Gemini's
      ``true_description``/``false_description`` and omits empty test criteria.
    - Handles Gemini's 2-decimal probability rounding tolerance, ``prompt_feedback``
      safety blocks, multi-key rotation on HTTP 429, proxies, custom headers,
      concurrency semaphore, graceful shutdown drain, and total timeout budgets.
    """

    _OWNED_BY: str = PLUGIN_OWNER_TAG

    def __init__(
        self,
        provider_config: dict,
        provider_settings: dict,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        super().__init__(provider_config, provider_settings)
        self.api_version = (
            str(
                provider_config.get("gemini_decision_api_version")
                or provider_config.get("api_version")
                or DEFAULT_API_VERSION
            ).strip()
            or DEFAULT_API_VERSION
        )
        self.endpoint = _resolve_endpoint(
            str(provider_config.get("api_base") or ""),
            self.api_version,
        )
        self.model = str(provider_config.get("model") or DEFAULT_MODEL).strip()
        if not self.model:
            raise ValueError("Gemini decision provider requires model")

        self.api_keys: list[str] = _extract_api_keys(provider_config)
        self._key_index: int = 0
        self._key_cooldown_until: list[float] = [0.0] * len(self.api_keys)

        parsed_endpoint = httpx.URL(self.endpoint)
        if (
            parsed_endpoint.scheme == "http"
            and self.api_keys
            and (parsed_endpoint.host or "").lower() not in _LOOPBACK_HOSTS
        ):
            logger.warning(
                f"[Gemini Decision] Endpoint '{parsed_endpoint.host}' uses plaintext HTTP "
                "while API keys are configured; prefer HTTPS to protect credentials in transit."
            )

        self.proxy = str(provider_config.get("proxy") or "").strip() or None

        self.timeout = _coerce_positive_float(
            provider_config.get("timeout", DEFAULT_TIMEOUT), "timeout"
        )

        raw_total_timeout = provider_config.get(
            "gemini_decision_total_timeout",
            provider_config.get("total_timeout", DEFAULT_TOTAL_TIMEOUT),
        )
        self.total_timeout = _coerce_positive_float(
            raw_total_timeout, "total_timeout"
        )

        raw_max_concurrency = provider_config.get(
            "gemini_decision_max_concurrency",
            provider_config.get("max_concurrency", DEFAULT_MAX_CONCURRENCY),
        )
        self.max_concurrency = _coerce_positive_int(
            raw_max_concurrency, "max_concurrency"
        )

        self.request_semaphore = asyncio.Semaphore(self.max_concurrency)
        self._closed: bool = False
        self._in_flight: int = 0
        self._idle_event: asyncio.Event = asyncio.Event()
        self._idle_event.set()

        base_headers = httpx.Headers(self.request_headers)
        client_kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "transport": transport,
            "headers": base_headers,
        }
        if self.proxy:
            client_kwargs["proxy"] = self.proxy
            client_kwargs["trust_env"] = False
        else:
            client_kwargs["trust_env"] = True

        self.client = httpx.AsyncClient(**client_kwargs)
        self.set_model(self.model)

    def _select_key_slot(self, now: float | None = None) -> int | None:
        """Select the next non-cooled key slot; if all slots are cooling, fall back to
        the slot whose cooldown expires earliest (never hard-reject)."""
        n = len(self.api_keys)
        if n == 0:
            return None
        if len(self._key_cooldown_until) != n:
            self._key_cooldown_until = [0.0] * n
        ts = time.monotonic() if now is None else now
        start = self._key_index % n
        for offset in range(n):
            idx = (start + offset) % n
            if ts >= self._key_cooldown_until[idx]:
                self._key_index = idx
                return idx
        # All keys are cooling: pick earliest-expiring slot as fail-open fallback
        earliest_idx = min(range(n), key=lambda i: self._key_cooldown_until[i])
        self._key_index = earliest_idx
        return earliest_idx

    def _current_api_key(self) -> str:
        slot = self._select_key_slot()
        if slot is None:
            return ""
        return self.api_keys[slot]

    def _mark_key_cooldown(self, slot: int, cooldown_seconds: float) -> None:
        n = len(self.api_keys)
        if not (0 <= slot < n):
            return
        if len(self._key_cooldown_until) != n:
            self._key_cooldown_until = [0.0] * n
        self._key_cooldown_until[slot] = time.monotonic() + cooldown_seconds

    def _rotate_api_key(self, *, cooldown_seconds: float | None = None) -> bool:
        n = len(self.api_keys)
        if n == 0:
            return False
        cur_slot = self._key_index % n
        if cooldown_seconds is not None:
            self._mark_key_cooldown(cur_slot, cooldown_seconds)
        if n <= 1:
            return False
        self._key_index = (cur_slot + 1) % n
        next_slot = self._select_key_slot()
        if next_slot is not None:
            self._key_index = next_slot
        logger.info(
            f"[Gemini Decision] Rotated API key to slot "
            f"{self._key_index + 1}/{n}"
            + (f" (prev slot cooled {cooldown_seconds:.0f}s)" if cooldown_seconds else "")
        )
        return True

    async def ask(
        self,
        questions: Mapping[str, DecisionQuestion],
        state: DecisionState | GeminiDecisionInput | None = None,
        *,
        request_max_retries: int = 0,
    ) -> Mapping[str, DecisionAnswer]:
        """Answer 1 to 1,000 decision questions in one Gemini Decisions API request."""
        if self._closed:
            raise DecisionError("Gemini decision provider has been terminated")

        if not 1 <= len(questions) <= MAX_QUESTIONS_PER_REQUEST:
            raise ValueError(
                f"Gemini decision requests require 1 to {MAX_QUESTIONS_PER_REQUEST} questions"
            )

        heads_by_key: dict[str, str] = {}
        payload_questions: dict[str, dict[str, Any]] = {}

        for idx, (head, question) in enumerate(questions.items()):
            # Gemini requires question keys matching ^[A-Za-z0-9_-]{1,64}$ and
            # never exposes keys to the model; synthetic q{idx} guarantees safety.
            api_key_name = f"q{idx}"
            heads_by_key[api_key_name] = head

            if not isinstance(
                question,
                (
                    DecisionBooleanQuestion,
                    DecisionChoiceQuestion,
                    DecisionScoreQuestion,
                ),
            ):
                raise ValueError(
                    f"question {head} has unsupported type {type(question).__name__}"
                )
            if not isinstance(question.instructions, str):
                raise ValueError(f"question {head} instructions must be a string")
            instructions = question.instructions.strip()
            if not instructions:
                raise ValueError(f"question {head} must not be empty")

            if isinstance(question, DecisionChoiceQuestion):
                if not isinstance(question.criteria, Mapping):
                    raise ValueError(f"question {head} criteria must be a mapping")
                if not MIN_CHOICES <= len(question.criteria) <= MAX_CHOICES:
                    raise ValueError(
                        f"question {head} requires {MIN_CHOICES} to {MAX_CHOICES} criteria entries"
                    )
                normalized_criteria: dict[str, str] = {}
                for option_id, description in question.criteria.items():
                    opt_key = str(option_id)
                    _validate_option_key(opt_key, head)
                    if opt_key in normalized_criteria:
                        raise ValueError(f"question {head} has duplicate option key {opt_key!r}")
                    normalized_criteria[opt_key] = str(description)
                payload_questions[api_key_name] = {
                    "type": "choice",
                    "instructions": instructions,
                    "criteria": normalized_criteria,
                }
            elif isinstance(question, DecisionScoreQuestion):
                if (
                    not isinstance(question.criteria, list)
                    or not MIN_SCORE_LEVELS <= len(question.criteria) <= MAX_SCORE_LEVELS
                    or not all(
                        isinstance(level, str) and level.strip()
                        for level in question.criteria
                    )
                ):
                    raise ValueError(
                        f"question {head} requires {MIN_SCORE_LEVELS} to {MAX_SCORE_LEVELS} "
                        f"non-empty criteria entries"
                    )
                payload_questions[api_key_name] = {
                    "type": "score",
                    "instructions": instructions,
                    "criteria": list(question.criteria),
                }
            else:
                q_payload: dict[str, Any] = {
                    "type": "noul",
                    "instructions": instructions,
                }
                if question.criteria is not None:
                    if not isinstance(question.criteria, Mapping):
                        raise ValueError(
                            f"question {head} criteria must be a mapping"
                        )
                    allowed_keys = {
                        "true",
                        "false",
                        "true_description",
                        "false_description",
                    }
                    for k, v in question.criteria.items():
                        if k not in allowed_keys or not isinstance(v, str):
                            raise ValueError(
                                f"question {head} criteria must map true/false "
                                "(or true_description/false_description) to strings"
                            )
                    true_desc = (
                        question.criteria.get("true_description")
                        or question.criteria.get("true")
                        or ""
                    ).strip()
                    false_desc = (
                        question.criteria.get("false_description")
                        or question.criteria.get("false")
                        or ""
                    ).strip()
                    noul_criteria: dict[str, str] = {}
                    if true_desc:
                        noul_criteria["true_description"] = true_desc
                    if false_desc:
                        noul_criteria["false_description"] = false_desc
                    # Omit empty criteria (e.g. DecisionProvider.test() sends {"true": "", "false": ""})
                    if noul_criteria:
                        q_payload["criteria"] = noul_criteria
                payload_questions[api_key_name] = q_payload

        request_input = _serialize_decision_input(state)
        try:
            request_body = json.dumps(
                {
                    "model": self.model,
                    "input": request_input,
                    "questions": payload_questions,
                },
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"Gemini decision request is not JSON serializable: {exc}"
            ) from exc

        # Allow multi-key rotation on HTTP 429 regardless of request_max_retries
        effective_attempts = max(1, int(request_max_retries) + 1)
        key_rotations_remaining = max(0, len(self.api_keys) - 1)

        async def _post() -> Any:
            nonlocal key_rotations_remaining
            while True:
                req_headers = {"Content-Type": "application/json"}
                api_key = self._current_api_key()
                existing_header_names = {
                    k.lower() for k in self.client.headers.keys()
                }
                if (
                    api_key
                    and "x-goog-api-key" not in existing_header_names
                    and "authorization" not in existing_header_names
                ):
                    req_headers["x-goog-api-key"] = api_key

                response = await self.client.post(
                    self.endpoint,
                    content=request_body,
                    headers=req_headers,
                )
                if response.status_code == 429:
                    cooldown_s = _parse_retry_after_seconds(response)
                    if self._rotate_api_key(cooldown_seconds=cooldown_s):
                        if key_rotations_remaining > 0:
                            key_rotations_remaining -= 1
                            continue
                response.raise_for_status()
                return response.json()

        async def _request() -> Any:
            async with self.request_semaphore:
                return await retry_provider_request(
                    "Gemini Decision",
                    _post,
                    max_attempts=effective_attempts,
                    log_error_details=False,
                )

        self._in_flight += 1
        self._idle_event.clear()
        try:
            body = await asyncio.wait_for(_request(), timeout=self.total_timeout)
        except TimeoutError:
            logger.warning(
                f"[Gemini Decision] Total request timed out after "
                f"{self.total_timeout:g}s"
            )
            raise DecisionError(
                f"Gemini decision total request timed out after {self.total_timeout:g}s"
            ) from None
        except httpx.TimeoutException as exc:
            log_connection_failure("Gemini Decision", exc, self.proxy)
            raise DecisionError(
                f"Gemini decision attempt timed out after {self.timeout:g}s"
            ) from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            err_code, err_msg = _extract_error_detail(exc.response, self.api_keys)
            detail = f" ({err_code}: {err_msg})" if err_code and err_msg else (
                f" ({err_msg})" if err_msg else (f" ({err_code})" if err_code else "")
            )
            logger.error(f"[Gemini Decision] HTTP {status}{detail}")
            if status == 400 and (err_code or "").lower() in _SAFETY_ERROR_CODES:
                raise DecisionError(
                    f"Gemini decision model refused input ({err_code}: {err_msg})"
                ) from None
            hint = ""
            if status in {401, 403}:
                hint = " — 请检查 Google AI Studio API Key 是否有效及已启用 Gemini API"
            elif status == 404:
                hint = " — 请检查 API Base URL、API 版本 (应为 v1beta) 与模型 ID (gemini-decision-1)"
            elif status == 429:
                hint = " — 已触发 Gemini API 速率限制，可配置多个 Key 自动轮换或降低并发"
            raise DecisionError(
                f"Gemini decision endpoint returned HTTP {status}{detail}{hint}"
            ) from None
        except httpx.RequestError as exc:
            log_connection_failure("Gemini Decision", exc, self.proxy)
            raise DecisionError(
                "Gemini decision request failed: unable to connect "
                "(check network or proxy)"
            ) from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            logger.error("[Gemini Decision] Invalid JSON or text encoding")
            raise DecisionError(
                "Gemini decision endpoint returned invalid JSON or text encoding"
            ) from None
        finally:
            self._in_flight = max(0, self._in_flight - 1)
            if self._in_flight == 0:
                self._idle_event.set()

        if not isinstance(body, Mapping):
            summary = _summarize_response(body)
            logger.warning(f"[Gemini Decision] Invalid response: {summary}")
            raise DecisionError(
                f"Gemini decision endpoint returned an invalid response: {summary}"
            )

        # Handle HTTP 200 safety/content block via prompt_feedback.block_reason
        prompt_feedback = body.get("prompt_feedback")
        if isinstance(prompt_feedback, Mapping) and prompt_feedback.get("block_reason"):
            reason = str(prompt_feedback["block_reason"])
            logger.warning(f"[Gemini Decision] Input blocked by safety filter: {reason}")
            raise DecisionError(
                f"Gemini decision model refused input ({reason})"
            )

        raw_answers = body.get("answers")
        if not isinstance(raw_answers, Mapping):
            summary = _summarize_response(body)
            logger.warning(f"[Gemini Decision] Missing answers map: {summary}")
            raise DecisionError(
                f"Gemini decision endpoint returned an invalid response: {summary}"
            )

        answers: dict[str, DecisionAnswer] = {}
        for api_key_name, head in heads_by_key.items():
            question = questions[head]
            raw_answer = raw_answers.get(api_key_name)
            if not isinstance(raw_answer, Mapping):
                logger.warning(f"[Gemini Decision] Missing answer for {head}")
                raise DecisionError(
                    f"Gemini decision endpoint returned no answer for {head}"
                )

            answer_type = raw_answer.get("type")

            if isinstance(question, DecisionScoreQuestion):
                answers[head] = self._parse_score_answer(
                    head, question, raw_answer, answer_type
                )
                continue

            if isinstance(question, DecisionChoiceQuestion):
                answers[head] = self._parse_choice_answer(
                    head, question, raw_answer, answer_type
                )
                continue

            answers[head] = self._parse_boolean_answer(
                head, raw_answer, answer_type
            )

        return answers

    @staticmethod
    def _prob_sum_tolerance(num_items: int) -> float:
        return max(
            _PROBABILITY_BASE_TOLERANCE,
            num_items * _PROBABILITY_PER_OPTION_ROUNDING + 1e-6,
        )

    def _parse_score_answer(
        self,
        head: str,
        question: DecisionScoreQuestion,
        raw_answer: Mapping[str, Any],
        answer_type: Any,
    ) -> DecisionScoreAnswer:
        score = raw_answer.get("score")
        probabilities = raw_answer.get("probabilities")
        confidence = raw_answer.get("confidence")
        legend = raw_answer.get("legend")
        expected_legend = {
            str(index): level for index, level in enumerate(question.criteria)
        }
        max_level = len(question.criteria) - 1

        valid_score = _is_finite_number(score) and 0.0 <= float(score) <= max_level
        valid_probs = (
            isinstance(probabilities, Mapping)
            and _is_unit_number(confidence)
            and all(_is_unit_number(v) for v in probabilities.values())
        )
        tol = self._prob_sum_tolerance(len(expected_legend))
        if not (
            (answer_type in {None, "score"})
            and valid_score
            and valid_probs
            and set(probabilities.keys()) == set(expected_legend.keys())
            and abs(math.fsum(float(v) for v in probabilities.values()) - 1.0) <= tol
        ):
            summary = _summarize_response(raw_answer)
            logger.warning(
                f"[Gemini Decision] Invalid score answer for {head}: {summary}"
            )
            raise DecisionError(
                f"Gemini decision endpoint returned an invalid score answer for {head}"
            )

        # Prefer API legend when it matches expected keys, otherwise fill from question criteria
        if isinstance(legend, Mapping) and set(legend.keys()) == set(expected_legend.keys()):
            final_legend = {str(k): str(v) for k, v in legend.items()}
        else:
            final_legend = expected_legend

        return DecisionScoreAnswer(
            score=float(score),
            legend=final_legend,
            probabilities={
                str(level): float(prob) for level, prob in probabilities.items()
            },
            confidence=float(confidence),
        )

    def _parse_choice_answer(
        self,
        head: str,
        question: DecisionChoiceQuestion,
        raw_answer: Mapping[str, Any],
        answer_type: Any,
    ) -> DecisionChoiceAnswer:
        choice = raw_answer.get("choice")
        probabilities = raw_answer.get("probabilities")
        confidence = raw_answer.get("confidence")
        option_ids = {str(option_id) for option_id in question.criteria}

        valid_probs = (
            isinstance(probabilities, Mapping)
            and _is_unit_number(confidence)
            and all(_is_unit_number(v) for v in probabilities.values())
        )
        tol = self._prob_sum_tolerance(len(option_ids))
        if not (
            (answer_type in {None, "choice"})
            and isinstance(choice, str)
            and choice in option_ids
            and valid_probs
            and set(probabilities.keys()) == option_ids
            and abs(math.fsum(float(v) for v in probabilities.values()) - 1.0) <= tol
            and float(probabilities[choice])
            >= max(float(v) for v in probabilities.values()) - 0.01 - 1e-6
        ):
            summary = _summarize_response(raw_answer)
            logger.warning(
                f"[Gemini Decision] Invalid choice answer for {head}: {summary}"
            )
            raise DecisionError(
                f"Gemini decision endpoint returned an invalid choice answer for {head}"
            )

        parsed_probs = {
            str(option_id): float(prob) for option_id, prob in probabilities.items()
        }
        return DecisionChoiceAnswer(
            choice=choice,
            probability=parsed_probs[choice],
            probabilities=parsed_probs,
            confidence=float(confidence),
        )

    def _parse_boolean_answer(
        self,
        head: str,
        raw_answer: Mapping[str, Any],
        answer_type: Any,
    ) -> DecisionBooleanAnswer:
        probability = raw_answer.get("noul")
        if not (
            (answer_type in {None, "noul"})
            and _is_unit_number(probability)
        ):
            summary = _summarize_response(raw_answer)
            logger.warning(
                f"[Gemini Decision] Invalid boolean answer for {head}: {summary}"
            )
            raise DecisionError(
                f"Gemini decision endpoint returned an invalid boolean answer for {head}"
            )
        return DecisionBooleanAnswer(probability=float(probability))

    async def terminate(self) -> None:
        """Drain in-flight requests briefly before closing the underlying httpx AsyncClient."""
        self._closed = True
        if self._in_flight > 0:
            drain_timeout = min(self.timeout, 2.0)
            try:
                await asyncio.wait_for(self._idle_event.wait(), timeout=drain_timeout)
            except TimeoutError:
                logger.warning(
                    f"[Gemini Decision] Closing client with {self._in_flight} "
                    f"in-flight request(s) after {drain_timeout:g}s drain timeout"
                )
        await self.client.aclose()


def build_default_template(
    *,
    api_base: str = DEFAULT_API_BASE,
    model: str = DEFAULT_MODEL,
) -> dict[str, Any]:
    """Build WebUI config_template matching AstrBot v4.30+ native i18n & validate_config()."""
    return {
        "id": "google_gemini_decision",
        "type": ADAPTER_TYPE,
        "provider": "google",
        "provider_type": "decision",
        "enable": True,
        "key": [""],
        "api_base": (api_base or DEFAULT_API_BASE).strip() or DEFAULT_API_BASE,
        "model": (model or DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        "timeout": 5,
        "total_timeout": 10.0,
        "max_concurrency": 4,
        "proxy": "",
        "custom_headers": {},
    }


_ORIGINAL_SHARED_CONDITIONS: dict[str, Any] = {}


def owns_gemini_decision_adapter() -> bool:
    """Return True if the currently registered ``gemini_decision`` adapter belongs to this plugin.

    Follows the ownership-isolation convention used by AstrBot community provider plugins
    (e.g. ``piexian/astrbot_plugin_mmx_cli_tool``) so that if AstrBot core natively ships
    ``gemini_decision`` in a future version (PR #11095 / #11617), this plugin will defer
    to core rather than clobbering or unregistering the built-in adapter.
    """
    existing = provider_cls_map.get(ADAPTER_TYPE)
    if existing is None:
        return False
    return getattr(existing.cls_type, "_OWNED_BY", None) == PLUGIN_OWNER_TAG


def register_gemini_decision_adapter(
    *,
    api_base: str = DEFAULT_API_BASE,
    model: str = DEFAULT_MODEL,
) -> ProviderMetaData:
    """Idempotently register ``gemini_decision`` in AstrBot's provider registry
    and WebUI schema metadata (safe across plugin hot-reloads & future core adoption).
    """
    existing = provider_cls_map.get(ADAPTER_TYPE)
    if existing is not None and getattr(existing.cls_type, "_OWNED_BY", None) != PLUGIN_OWNER_TAG:
        logger.info(
            f"[Gemini Decision] Core or another adapter already owns '{ADAPTER_TYPE}' "
            f"({existing.cls_type}); deferring to existing registration."
        )
        return existing

    # 1. Replace our own prior registration of ADAPTER_TYPE to avoid reload ValueError
    provider_registry[:] = [
        pm
        for pm in provider_registry
        if not (
            pm.type == ADAPTER_TYPE
            and getattr(pm.cls_type, "_OWNED_BY", None) == PLUGIN_OWNER_TAG
        )
    ]
    provider_cls_map.pop(ADAPTER_TYPE, None)

    pm = ProviderMetaData(
        id="default",
        model=None,
        type=ADAPTER_TYPE,
        desc="Google Gemini Decisions API (gemini-decision-1) 提供商适配器",
        provider_type=ProviderType.DECISION,
        cls_type=GeminiDecisionProvider,
        # Template is registered under TEMPLATE_DISPLAY_NAME in CONFIG_METADATA_2
        # so WebUI shows a single clean "Google Gemini Decisions" card with the Google icon.
        default_config_tmpl=None,
        provider_display_name=TEMPLATE_DISPLAY_NAME,
    )
    provider_registry.append(pm)
    provider_cls_map[ADAPTER_TYPE] = pm

    # 2. Inject WebUI template into CONFIG_METADATA_2 and allow native i18n
    #    decision fields (total_timeout / max_concurrency) to render for gemini_decision.
    #    VisualConfig only renders fields present in the provider object itself, so
    #    lifting the hardcoded system_one_decision condition affects zero non-decision
    #    providers while preserving AstrBot's built-in multi-language labels & hints.
    try:
        from astrbot.core.config.default import CONFIG_METADATA_2

        provider_meta = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]
        provider_meta["config_template"][TEMPLATE_DISPLAY_NAME] = build_default_template(
            api_base=api_base,
            model=model,
        )
        items = provider_meta.get("items", {})
        for shared_key in ("total_timeout", "max_concurrency"):
            item_meta = items.get(shared_key)
            if isinstance(item_meta, dict) and "condition" in item_meta:
                _ORIGINAL_SHARED_CONDITIONS.setdefault(
                    shared_key, dict(item_meta["condition"])
                )
                item_meta.pop("condition", None)
    except Exception as exc:
        logger.warning(
            f"[Gemini Decision] Failed to inject WebUI template into CONFIG_METADATA_2: {exc}"
        )
        # Fallback: expose via ProviderMetaData.default_config_tmpl
        pm.default_config_tmpl = build_default_template(api_base=api_base, model=model)

    logger.info(
        f"[Gemini Decision] Registered provider adapter '{ADAPTER_TYPE}' "
        f"(template='{TEMPLATE_DISPLAY_NAME}', default_model='{model}')"
    )
    return pm


def unregister_gemini_decision_adapter() -> bool:
    """Cleanly remove ``gemini_decision`` registration on plugin unload (only if owned by us)."""
    if not owns_gemini_decision_adapter():
        return False

    provider_registry[:] = [
        pm
        for pm in provider_registry
        if not (
            pm.type == ADAPTER_TYPE
            and getattr(pm.cls_type, "_OWNED_BY", None) == PLUGIN_OWNER_TAG
        )
    ]
    provider_cls_map.pop(ADAPTER_TYPE, None)
    try:
        from astrbot.core.config.default import CONFIG_METADATA_2

        provider_meta = CONFIG_METADATA_2["provider_group"]["metadata"]["provider"]
        provider_meta.get("config_template", {}).pop(TEMPLATE_DISPLAY_NAME, None)
        items = provider_meta.get("items", {})
        for shared_key, orig_cond in _ORIGINAL_SHARED_CONDITIONS.items():
            item_meta = items.get(shared_key)
            if isinstance(item_meta, dict) and "condition" not in item_meta:
                item_meta["condition"] = dict(orig_cond)
    except Exception:
        pass
    return True

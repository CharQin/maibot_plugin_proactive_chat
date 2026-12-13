"""LLM 调用与输出清洗。"""

from __future__ import annotations

import copy
import time
from typing import Any

from maibot_sdk.context import PluginContext

from .tool_markup_cleaner import clean_llm_text

_PREFERRED_TASKS: tuple[str, ...] = ("replyer", "utils", "planner", "fast_model", "chat")
_NON_TEXT_TASKS = frozenset({"embedding", "image_embedding", "voice", "tts", "web_search", "vlm"})
_MODEL_CACHE_SECONDS = 300.0


class LLMService:
    """调用宿主聊天模型并提取纯文本。

    默认优先复用 MaiBot 正常回复所用的 ``replyer`` 模型任务；
    若宿主未配置 ``replyer``，则按可用文本生成任务自动回退。
    """

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self._cached_task_name: str | None = None
        self._cached_at = 0.0

    @staticmethod
    def _extract_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            parts = [LLMService._extract_text(item) for item in value]
            return "\n".join(part for part in parts if part).strip()
        if isinstance(value, dict):
            for key in ("response", "content", "text", "answer", "message"):
                if key in value:
                    text = LLMService._extract_text(value.get(key))
                    if text:
                        return text
            choices = value.get("choices")
            if isinstance(choices, list) and choices:
                first = choices[0]
                if isinstance(first, dict):
                    message = first.get("message", first)
                    return LLMService._extract_text(message)
        return ""

    @staticmethod
    def _task_has_models(task_config: Any) -> bool:
        if isinstance(task_config, dict):
            model_list = task_config.get("model_list")
            if isinstance(model_list, list):
                return any(str(item or "").strip() for item in model_list)
            return bool(task_config)
        if isinstance(task_config, list):
            return any(str(item or "").strip() for item in task_config)
        return bool(task_config)

    async def _discover_available_tasks(self) -> dict[str, Any]:
        llm = getattr(self.ctx, "llm", None)
        getter = getattr(llm, "get_available_models", None)
        raw: Any = None
        try:
            if callable(getter):
                raw = await getter()
            elif hasattr(self.ctx, "call_capability"):
                raw = await self.ctx.call_capability("llm.get_available_models")
        except Exception:
            return {}
        if isinstance(raw, dict):
            models = raw.get("models")
            if isinstance(models, dict):
                return models
            if "success" in raw and not isinstance(models, dict):
                return {}
            return raw
        return {}

    async def resolve_task_name(self, preferred: str = "") -> str | None:
        explicit = str(preferred or "").strip()
        if explicit:
            return explicit

        now = time.monotonic()
        if self._cached_task_name is not None and now - self._cached_at < _MODEL_CACHE_SECONDS:
            return self._cached_task_name or None

        available = await self._discover_available_tasks()
        chosen = "replyer"
        if available:
            chosen = ""
            for candidate in _PREFERRED_TASKS:
                if candidate in available and self._task_has_models(available[candidate]):
                    chosen = candidate
                    break
            if not chosen:
                for task_name, task_config in available.items():
                    key = str(task_name or "").strip()
                    if key and key.lower() not in _NON_TEXT_TASKS and self._task_has_models(task_config):
                        chosen = key
                        break
            if not chosen:
                for candidate in _PREFERRED_TASKS:
                    if candidate in available:
                        chosen = candidate
                        break

        self._cached_task_name = chosen
        self._cached_at = now
        return chosen or None

    @staticmethod
    def _is_missing_task_error(error_text: str) -> bool:
        lowered = str(error_text or "").lower()
        return any(
            token in lowered
            for token in (
                "未找到名为",
                "模型配置",
                "task_name",
                "unknown task",
                "not found",
            )
        )

    async def _call_llm(
        self,
        messages: list[dict[str, Any]],
        *,
        task_name: str | None,
        temperature: float | None,
    ) -> tuple[bool, str, str]:
        kwargs: dict[str, Any] = {"prompt": copy.deepcopy(messages)}
        if task_name:
            kwargs["task_name"] = task_name
        if temperature is not None:
            kwargs["temperature"] = temperature
        try:
            result = await self.ctx.llm.generate(**kwargs)
        except Exception as exc:
            self.ctx.logger.error(f"主动消息 LLM 调用失败: {exc}")
            return False, "", str(exc)

        if not isinstance(result, dict):
            return True, self._extract_text(result), ""
        if result.get("success") is False:
            error_msg = str(result.get("error") or result.get("message") or "未知错误")
            return False, "", error_msg
        return True, self._extract_text(result), ""

    async def generate_text(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        task_name: str = "",
    ) -> str:
        resolved_task = await self.resolve_task_name(task_name)
        ok, text, error_msg = await self._call_llm(
            messages,
            task_name=resolved_task,
            temperature=temperature,
        )
        if not ok and resolved_task and self._is_missing_task_error(error_msg):
            self.ctx.logger.warning(
                f"主动消息模型任务 `{resolved_task}` 不可用（{error_msg}），尝试自动回退到宿主默认模型。"
            )
            self._cached_task_name = ""
            self._cached_at = 0.0
            for fallback in ("utils", None):
                if fallback == resolved_task:
                    continue
                ok, text, error_msg = await self._call_llm(
                    messages,
                    task_name=fallback,
                    temperature=temperature,
                )
                if ok:
                    self._cached_task_name = fallback or ""
                    self._cached_at = time.monotonic()
                    break

        if not ok:
            self.ctx.logger.warning(f"主动消息 LLM 返回失败: {error_msg or '未知错误'}")
            return ""

        cleaned = clean_llm_text(text)
        if not cleaned:
            if text:
                self.ctx.logger.warning("主动消息 LLM 输出仅包含工具标记或对象残留，已丢弃。")
            else:
                self.ctx.logger.warning("主动消息 LLM 返回空文本。")
        return cleaned


__all__ = ["LLMService"]

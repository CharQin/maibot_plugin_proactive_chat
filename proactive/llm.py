"""LLM 调用与输出清洗。"""

from __future__ import annotations

import copy
from typing import Any

from maibot_sdk.context import PluginContext

from .tool_markup_cleaner import clean_llm_text


class LLMService:
    """调用宿主聊天模型并提取纯文本。"""

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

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

    async def generate_text(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.8,
    ) -> str:
        try:
            result = await self.ctx.llm.generate(
                prompt=copy.deepcopy(messages),
                task_name="chat",
                temperature=temperature,
            )
        except Exception as exc:
            self.ctx.logger.error(f"主动消息 LLM 调用失败: {exc}")
            return ""
        if not isinstance(result, dict):
            text = self._extract_text(result)
        else:
            if result.get("success") is False:
                self.ctx.logger.warning(
                    f"主动消息 LLM 返回失败: {result.get('error') or result.get('message') or '未知错误'}"
                )
                return ""
            text = self._extract_text(result)
        cleaned = clean_llm_text(text)
        if not cleaned:
            if text:
                self.ctx.logger.warning("主动消息 LLM 输出仅包含工具标记或对象残留，已丢弃。")
            else:
                self.ctx.logger.warning("主动消息 LLM 返回空文本。")
        return cleaned


__all__ = ["LLMService"]

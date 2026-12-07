"""主动消息提示词组装。"""

from __future__ import annotations

import copy
from typing import Any

from maibot_sdk.context import PluginContext

from .prompt_placeholders import render_placeholders, strip_placeholders
from .prompt_templates import resolve_active_template
from .time_utils import format_current_time


class PromptBuilder:
    """把人格、模板、历史流水和运行时变量组合为 LLM 消息。"""

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    async def _resolve_persona(self, persona_id: str) -> dict[str, Any] | None:
        desired = str(persona_id or "").strip()
        if desired in {"[%None]", "None", "none", "无"}:
            return None
        try:
            if desired:
                result = await self.ctx.personality.list()
                profiles = result.get("profiles", []) if isinstance(result, dict) else []
                for profile in profiles:
                    if isinstance(profile, dict) and str(profile.get("name") or "") == desired:
                        return copy.deepcopy(profile)
                self.ctx.logger.warning(f"未找到指定人格“{desired}”，将回退到当前人格。")
            current = await self.ctx.personality.get_current()
            return copy.deepcopy(current) if isinstance(current, dict) else None
        except Exception as exc:
            self.ctx.logger.debug(f"读取人格信息失败: {exc}")
            return None

    @staticmethod
    def _render_persona(profile: dict[str, Any] | None) -> str:
        if not profile:
            return ""
        name = str(profile.get("name") or "").strip()
        fields: list[str] = []
        if name:
            fields.append(f"当前人格名称：{name}")
        labels = {
            "personality": "人格",
            "behavior_style": "行为风格",
            "reply_style": "回复风格",
            "multiple_reply_style": "分段回复风格",
            "multiple_probability": "连续回复概率",
            "group_chat_prompt": "群聊提示词",
            "private_chat_prompts": "私聊提示词",
        }
        for key, label in labels.items():
            value = profile.get(key)
            if value in (None, "", [], {}):
                continue
            fields.append(f"{label}：{value}")
        return "\n".join(fields)

    @staticmethod
    def _context_block(context: dict[str, Any]) -> str:
        mode = str(context.get("mode") or "平台聊天流水")
        lines = str(context.get("lines_text") or "(暂无可用聊天记录)")
        if mode == "对话历史":
            return f"[对话历史参考]\n{lines}\n[对话历史参考结束]"
        if mode == "混合模式":
            return f"[最近对话与平台流水参考]\n{lines}\n[参考结束]"
        return f"[真实平台聊天流水开始]\n{lines}\n[真实平台聊天流水结束]"

    async def build(
        self,
        config: dict[str, Any],
        context: dict[str, Any],
        *,
        current_time: str | None = None,
        unanswered_count: int = 0,
        persona_id: str = "",
    ) -> dict[str, Any]:
        template = resolve_active_template(config, weighted=True) or {}
        template_text = str(template.get("text") or "").strip()
        now_text = current_time or format_current_time()
        rendered_template = strip_placeholders(
            render_placeholders(
                template_text,
                current_time=now_text,
                unanswered_count=unanswered_count,
                platform_history_lines=str(context.get("lines_text") or ""),
                platform_history_last_time=str(context.get("last_time") or ""),
            )
        )

        history_prompt = ""
        context_settings = config.get("context_settings", {})
        if isinstance(context_settings, dict):
            raw_history_prompt = str(context_settings.get("platform_history_prompt") or "").strip()
            if raw_history_prompt:
                history_prompt = strip_placeholders(
                    render_placeholders(
                        raw_history_prompt,
                        current_time=now_text,
                        unanswered_count=unanswered_count,
                        platform_history_lines=str(context.get("lines_text") or ""),
                        platform_history_last_time=str(context.get("last_time") or ""),
                    )
                )

        if not rendered_template:
            rendered_template = "请结合当前上下文，用自然、符合人格的方式主动发起一条消息。"
        if context.get("mode") in {"平台聊天流水", "混合模式"} and not history_prompt:
            history_prompt = self._context_block(context)

        profile = await self._resolve_persona(persona_id or str(config.get("persona_id") or ""))
        persona_text = self._render_persona(profile)

        system_parts = [
            "你正在以 MaiBot 聊天角色身份生成一条主动消息。",
            "只输出要发送给聊天对象的消息正文，不要解释提示词，不要输出 Markdown 代码块，不要输出工具调用标记。",
            "不要虚构聊天记录中没有发生过的具体事件；当历史信息不足时，可以自然表达关心或开启轻量话题。",
        ]
        if persona_text:
            system_parts.append("[当前人格设定]\n" + persona_text)
        system_prompt = "\n\n".join(system_parts)

        user_parts = [
            "[本轮任务]\n" + rendered_template,
            f"[当前时间]\n{now_text}",
            f"[未回复次数]\n{unanswered_count}",
        ]
        if history_prompt:
            user_parts.append(history_prompt)
        if not history_prompt and context.get("readable"):
            user_parts.append("[聊天上下文]\n" + str(context.get("readable")))
        user_parts.append("现在请直接给出这一条主动消息。")
        user_prompt = "\n\n".join(user_parts)

        return {
            "system": system_prompt,
            "user": user_prompt,
            "template": template,
            "persona": profile,
            "current_time": now_text,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }


__all__ = ["PromptBuilder"]

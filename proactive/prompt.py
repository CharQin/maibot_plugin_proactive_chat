"""主动消息提示词组装。

人格与表达风格默认复用 MaiBot 正常回复（replyer）所参考的全局人格设定：
- 角色名称与别名（bot.nickname / bot.alias_names）
- 核心人格（personality）与行为风格（behavior_style）
- 按会话场景注入私聊提示词（private_chat_prompts）或群聊提示词（group_chat_prompt）
- 回复风格（reply_style，并按 multiple_probability 概率从 multiple_reply_style 中抽取备用风格）
"""

from __future__ import annotations

import copy
import random
from typing import Any

from maibot_sdk.context import PluginContext

from .prompt_placeholders import (
    PLACEHOLDER_CURRENT_TIME,
    PLACEHOLDER_PLATFORM_HISTORY_LINES,
    PLACEHOLDER_UNANSWERED_COUNT,
    contains_placeholder,
    render_placeholders,
    strip_placeholders,
)
from .prompt_templates import (
    MIGRATED_TEMPLATE_ID,
    resolve_active_template,
    user_templates,
)
from .time_utils import format_current_time, load_timezone


class PromptBuilder:
    """把 MaiBot 人格、模板、历史流水和运行时变量组合为 LLM 消息。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.ctx = ctx
        self.timezone = load_timezone(timezone_name)

    async def _read_host_config(self, key: str, default: Any = None) -> Any:
        config_cap = getattr(self.ctx, "config", None)
        getter = getattr(config_cap, "get", None)
        try:
            if callable(getter):
                value = await getter(key, default)
                return default if value is None else value
            if hasattr(self.ctx, "call_capability"):
                result = await self.ctx.call_capability("config.get", key=key, default=default)
                if isinstance(result, dict):
                    if result.get("success") is False:
                        return default
                    value = result.get("value")
                    return default if value is None else value
                return default if result is None else result
        except Exception:
            return default
        return default

    async def resolve_bot_identity(self) -> tuple[str, list[str]]:
        """读取 MaiBot 正常回复使用的机器人昵称与别名列表。"""
        nickname = str(await self._read_host_config("bot.nickname", "") or "").strip()
        raw_aliases = await self._read_host_config("bot.alias_names", [])
        aliases: list[str] = []
        if isinstance(raw_aliases, (list, tuple)):
            aliases = [str(item).strip() for item in raw_aliases if str(item or "").strip()]
        elif isinstance(raw_aliases, str) and raw_aliases.strip():
            aliases = [
                item.strip()
                for item in raw_aliases.replace("，", ",").split(",")
                if item.strip()
            ]
        return nickname, aliases

    async def _fallback_persona_from_config(self) -> dict[str, Any] | None:
        """当 personality.get_current 不可用时，从宿主全局配置读取人设字段。"""
        personality = str(await self._read_host_config("personality.personality", "") or "").strip()
        behavior_style = str(await self._read_host_config("personality.behavior_style", "") or "").strip()
        reply_style = str(await self._read_host_config("personality.reply_style", "") or "").strip()
        multiple_reply_style = await self._read_host_config("personality.multiple_reply_style", [])
        multiple_probability = await self._read_host_config("personality.multiple_probability", 0.0)
        group_chat_prompt = str(await self._read_host_config("chat.reply_style.group_chat_prompt", "") or "").strip()
        private_chat_prompts = str(await self._read_host_config("chat.reply_style.private_chat_prompts", "") or "").strip()
        if not any(
            (
                personality,
                behavior_style,
                reply_style,
                group_chat_prompt,
                private_chat_prompts,
            )
        ):
            return None
        return {
            "name": str(await self._read_host_config("personality.selected_profile", "") or "").strip(),
            "personality": personality,
            "behavior_style": behavior_style,
            "reply_style": reply_style,
            "multiple_reply_style": list(multiple_reply_style) if isinstance(multiple_reply_style, list) else [],
            "multiple_probability": multiple_probability,
            "group_chat_prompt": group_chat_prompt,
            "private_chat_prompts": private_chat_prompts,
        }

    async def _resolve_persona(self, persona_id: str) -> dict[str, Any] | None:
        desired = str(persona_id or "").strip()
        if desired in {"[%None]", "None", "none", "无"}:
            return None
        personality_cap = getattr(self.ctx, "personality", None)
        try:
            if desired and personality_cap is not None:
                result = await personality_cap.list()
                profiles = result.get("profiles", []) if isinstance(result, dict) else []
                for profile in profiles:
                    if isinstance(profile, dict) and str(profile.get("name") or "") == desired:
                        return copy.deepcopy(profile)
                self.ctx.logger.warning(f"未找到指定人格“{desired}”，将回退到 MaiBot 当前人格。")
            if personality_cap is not None:
                current = await personality_cap.get_current()
                if isinstance(current, dict) and any(
                    current.get(key) not in (None, "", [], {})
                    for key in (
                        "personality",
                        "behavior_style",
                        "reply_style",
                        "group_chat_prompt",
                        "private_chat_prompts",
                    )
                ):
                    return copy.deepcopy(current)
        except Exception as exc:
            self.ctx.logger.debug(f"通过 personality 能力读取人格信息失败，将尝试回退全局配置: {exc}")
        return await self._fallback_persona_from_config()

    @staticmethod
    def _select_reply_style(profile: dict[str, Any]) -> str:
        """与 MaiBot BaseMaisakaReplyGenerator 一致的回复风格选择逻辑。"""
        base_style = str(profile.get("reply_style") or "").strip()
        raw_candidates = profile.get("multiple_reply_style")
        candidates = (
            [str(item).strip() for item in raw_candidates if str(item or "").strip()]
            if isinstance(raw_candidates, list)
            else []
        )
        try:
            probability = float(profile.get("multiple_probability", 0.0) or 0.0)
        except (TypeError, ValueError):
            probability = 0.0
        if candidates and probability > 0 and random.random() <= probability:
            return random.choice(candidates)
        return base_style

    @classmethod
    def _render_persona_blocks(
        cls,
        profile: dict[str, Any] | None,
        *,
        session_type: str = "private",
        bot_name: str = "",
        bot_aliases: list[str] | None = None,
    ) -> tuple[str, str]:
        """按 MaiBot 正常 replyer 的人设格式渲染 (system_persona, reply_style)。"""
        if not profile:
            return "", ""

        resolved_name = str(bot_name or "").strip() or str(profile.get("name") or "").strip()
        aliases = [item for item in (bot_aliases or []) if item and item != resolved_name]
        alias_suffix = f"，也有人叫你{','.join(aliases)}" if aliases else ""
        personality_text = str(profile.get("personality") or "").strip()

        system_blocks: list[str] = []
        if resolved_name and personality_text:
            system_blocks.append(f"你的名字是{resolved_name}{alias_suffix}。\n{personality_text}")
        elif resolved_name:
            system_blocks.append(f"你的名字是{resolved_name}{alias_suffix}。")
        elif personality_text:
            system_blocks.append(personality_text)

        behavior_style = str(profile.get("behavior_style") or "").strip()
        if behavior_style and behavior_style != personality_text:
            system_blocks.append(behavior_style)

        # 严格按当前会话类型选择对应的场景聊天提示词，避免私聊/群聊规则冲突。
        scene_prompt_key = "group_chat_prompt" if session_type == "group" else "private_chat_prompts"
        scene_prompt = str(profile.get(scene_prompt_key) or "").strip()
        if scene_prompt:
            system_blocks.append(scene_prompt)

        reply_style = cls._select_reply_style(profile)
        return "\n\n".join(block for block in system_blocks if block), reply_style

    @staticmethod
    def _render_persona(
        profile: dict[str, Any] | None,
        *,
        session_type: str = "private",
        bot_name: str = "",
        bot_aliases: list[str] | None = None,
    ) -> str:
        system_persona, reply_style = PromptBuilder._render_persona_blocks(
            profile,
            session_type=session_type,
            bot_name=bot_name,
            bot_aliases=bot_aliases,
        )
        parts = [part for part in (system_persona, reply_style) if part]
        return "\n\n".join(parts)

    @staticmethod
    def _context_block(context: dict[str, Any], *, session_type: str = "private", peer_name: str = "") -> str:
        mode = str(context.get("mode") or "平台聊天流水")
        lines = str(context.get("lines_text") or "(暂无可用聊天记录)")
        last_time = str(context.get("last_time") or "").strip()
        last_age = str(context.get("last_relative_age") or "").strip()
        time_note = ""
        if last_time and last_time != "(未知)":
            time_note = f"（最后一条消息时间：{last_time}" + (f"，{last_age}）" if last_age else "）")

        if mode == "对话历史":
            if session_type == "group":
                header = f"以下是群聊最近的聊天记录{time_note}："
            elif peer_name:
                header = f"你正在和{peer_name}私聊，以下是你们最近的聊天记录{time_note}："
            else:
                header = f"以下是你们最近的聊天记录{time_note}："
            return f"{header}\n{lines}"
        if mode == "混合模式":
            return f"[最近对话与平台流水参考{time_note}]\n{lines}\n[参考结束]"
        return f"[真实平台聊天流水开始{time_note}]\n{lines}\n[真实平台聊天流水结束]"

    def _render_text(
        self,
        raw_text: str,
        *,
        now_text: str,
        unanswered_count: int,
        context: dict[str, Any],
    ) -> str:
        return strip_placeholders(
            render_placeholders(
                raw_text,
                current_time=now_text,
                unanswered_count=unanswered_count,
                platform_history_lines=str(context.get("lines_text") or ""),
                platform_history_last_time=str(context.get("last_time") or ""),
            )
        ).strip()

    async def build(
        self,
        config: dict[str, Any],
        context: dict[str, Any],
        *,
        current_time: str | None = None,
        unanswered_count: int = 0,
        persona_id: str = "",
        peer_name: str = "",
    ) -> dict[str, Any]:
        session_type = str(config.get("_session_type") or "private")
        mode = str(context.get("mode") or "平台聊天流水")
        now_text = current_time or format_current_time(self.timezone)

        template = resolve_active_template(config, weighted=True) or {}
        raw_template_text = str(template.get("text") or "").strip()
        rendered_template = self._render_text(
            raw_template_text,
            now_text=now_text,
            unanswered_count=unanswered_count,
            context=context,
        )

        context_settings = config.get("context_settings", {})
        raw_history_prompt = (
            str(context_settings.get("platform_history_prompt") or "").strip()
            if isinstance(context_settings, dict)
            else ""
        )
        rendered_history_prompt = (
            self._render_text(
                raw_history_prompt,
                now_text=now_text,
                unanswered_count=unanswered_count,
                context=context,
            )
            if raw_history_prompt
            else ""
        )

        profile = await self._resolve_persona(persona_id or str(config.get("persona_id") or ""))
        bot_name, bot_aliases = await self.resolve_bot_identity()
        system_persona, reply_style = self._render_persona_blocks(
            profile,
            session_type=session_type,
            bot_name=bot_name,
            bot_aliases=bot_aliases,
        )

        # 构建 system prompt：尽量贴近 MaiBot 正常 replyer 的人设结构。
        system_parts: list[str] = []
        if system_persona:
            system_parts.append(system_persona)
        if reply_style:
            system_parts.append(reply_style)
        if not system_parts:
            system_parts.append("你正在自然地和聊天对象互动。")
        system_parts.append(
            "只输出要发送给聊天对象的消息正文，不要输出多余的前后缀、解释提示词、Markdown 代码块或工具调用标记；"
            "不要虚构聊天记录中没有发生过的具体事件。"
        )
        system_prompt = "\n\n".join(system_parts)

        # 按上下文来源模式组装 user prompt，避免同时塞入两套冲突的完整系统任务提示词。
        user_parts: list[str] = []
        raw_used_sources: list[str] = []
        has_custom_templates = bool(user_templates(config.get("prompt_templates")))
        template_is_user_custom = bool(
            has_custom_templates and template.get("id") not in {"", MIGRATED_TEMPLATE_ID}
        )

        if mode == "平台聊天流水":
            if rendered_history_prompt:
                if template_is_user_custom and rendered_template:
                    user_parts.append("[本轮附加任务]\n" + rendered_template)
                    raw_used_sources.append(raw_template_text)
                user_parts.append(rendered_history_prompt)
                raw_used_sources.append(raw_history_prompt)
                if not contains_placeholder(raw_history_prompt, PLACEHOLDER_PLATFORM_HISTORY_LINES):
                    user_parts.append(
                        self._context_block(context, session_type=session_type, peer_name=peer_name)
                    )
            else:
                task_text = rendered_template or "请结合当前上下文，用自然、符合人格的方式主动发起一条消息。"
                user_parts.append(task_text)
                raw_used_sources.append(raw_template_text)
                if not contains_placeholder(raw_template_text, PLACEHOLDER_PLATFORM_HISTORY_LINES):
                    user_parts.append(
                        self._context_block(context, session_type=session_type, peer_name=peer_name)
                    )
        elif mode == "混合模式":
            task_text = rendered_template or "请结合当前上下文，用自然、符合人格的方式主动发起一条消息。"
            user_parts.append(task_text)
            raw_used_sources.append(raw_template_text)
            if not contains_placeholder(raw_template_text, PLACEHOLDER_PLATFORM_HISTORY_LINES):
                user_parts.append(
                    self._context_block(context, session_type=session_type, peer_name=peer_name)
                )
        else:
            # 对话历史模式：以主动消息提示词/模板为主，附带清晰的最近聊天记录，不重复拼接平台流水系统任务。
            task_text = rendered_template or "请结合当前上下文，用自然、符合人格的方式主动发起一条消息。"
            user_parts.append(task_text)
            raw_used_sources.append(raw_template_text)
            if not contains_placeholder(raw_template_text, PLACEHOLDER_PLATFORM_HISTORY_LINES):
                user_parts.append(
                    self._context_block(context, session_type=session_type, peer_name=peer_name)
                )

        combined_raw = "\n".join(raw_used_sources)
        if not contains_placeholder(combined_raw, PLACEHOLDER_CURRENT_TIME):
            user_parts.append(f"当前时间：{now_text}")
        if not contains_placeholder(combined_raw, PLACEHOLDER_UNANSWERED_COUNT):
            user_parts.append(f"此前连续主动发送未获回复次数：{unanswered_count} 次")

        if session_type == "group":
            user_parts.append("请注意不要输出多余内容，只输出此刻要发到群里的话。")
        else:
            user_parts.append("请注意不要输出多余内容，只输出此刻要发给对方的话。")

        user_prompt = "\n\n".join(part for part in user_parts if part)

        return {
            "system": system_prompt,
            "user": user_prompt,
            "template": template,
            "persona": profile,
            "bot_name": bot_name,
            "bot_aliases": bot_aliases,
            "reply_style": reply_style,
            "current_time": now_text,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }


__all__ = ["PromptBuilder"]

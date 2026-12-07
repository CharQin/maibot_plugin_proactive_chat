"""聊天上下文读取与格式化。"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

from maibot_sdk.context import PluginContext

from .time_utils import format_history_clock


class ContextService:
    """从 MaiBot 消息历史读取主动消息所需上下文。"""

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @staticmethod
    def _components_text(raw_message: Any) -> str:
        if isinstance(raw_message, list):
            components = raw_message
        elif isinstance(raw_message, dict):
            components = raw_message.get("components")
        else:
            components = None
        if not isinstance(components, list):
            return ""
        parts: list[str] = []
        for component in components:
            if not isinstance(component, dict):
                continue
            kind = str(component.get("type") or "").strip().lower()
            value = component.get("data", component.get("content", ""))
            if kind == "text":
                text = str(value or "")
                if text:
                    parts.append(text)
            elif kind == "at":
                target = value
                if isinstance(target, dict):
                    target = (
                        target.get("target_user_cardname")
                        or target.get("target_user_nickname")
                        or target.get("target_user_id")
                        or ""
                    )
                target = str(target or component.get("target_user_id") or "").strip()
                if target:
                    parts.append(f"@{target}")
            elif kind in {"image", "emoji", "voice"}:
                label = {"image": "图片", "emoji": "表情", "voice": "语音"}[kind]
                parts.append(f"[{label}]")
            elif kind == "reply":
                parts.append("[回复]")
            elif kind == "file":
                parts.append("[文件]")
            elif kind == "forward":
                parts.append("[合并转发]")
        return " ".join(parts).strip()

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        text = str(message.get("processed_plain_text") or "").strip()
        if text:
            return text
        return ContextService._components_text(message.get("raw_message"))

    @staticmethod
    def _sender_info(message: dict[str, Any]) -> dict[str, str]:
        info = message.get("message_info")
        if not isinstance(info, dict):
            return {}
        user = info.get("user_info")
        return user if isinstance(user, dict) else {}

    @staticmethod
    def _bot_match(message: dict[str, Any], self_id: str, identifiers: list[str]) -> bool:
        info = message.get("message_info") if isinstance(message.get("message_info"), dict) else {}
        user = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
        user_id = str(user.get("user_id") or "")
        if self_id and user_id == str(self_id):
            return True
        if not identifiers:
            return False
        name = str(
            user.get("user_cardname")
            or user.get("user_nickname")
            or user.get("user_id")
            or ""
        ).strip().lower()
        if not name:
            return False
        return any(identifier.lower() in name for identifier in identifiers if identifier)

    async def fetch(self, stream_id: str, limit: int = 20, *, hours: int = 24 * 30) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        try:
            result = await self.ctx.call_capability(
                "message.get_recent",
                chat_id=stream_id,
                limit=min(max(limit, 1), 200),
                hours=hours,
                include_binary_data=False,
                limit_mode="latest",
            )
            if isinstance(result, list):
                return [copy.deepcopy(item) for item in result if isinstance(item, dict)]
            if isinstance(result, dict):
                messages = result.get("messages")
                if isinstance(messages, list):
                    return [copy.deepcopy(item) for item in messages if isinstance(item, dict)]
        except Exception as exc:
            self.ctx.logger.warning(f"读取聊天历史失败（{stream_id}）: {exc}")
        return []

    @staticmethod
    def _timestamp(message: dict[str, Any]) -> Any:
        value = message.get("timestamp") or message.get("created_at") or message.get("time")
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        try:
            return datetime.fromtimestamp(float(str(value)), tz=timezone.utc)
        except (TypeError, ValueError):
            return value

    async def build_lines(
        self,
        stream_id: str,
        *,
        count: int,
        self_id: str = "",
        bot_identifiers: list[str] | None = None,
        include_bot_messages: bool = True,
    ) -> tuple[list[str], str]:
        messages = await self.fetch(stream_id, count)
        lines: list[str] = []
        last_time = ""
        for message in messages:
            if not isinstance(message, dict):
                continue
            if not include_bot_messages and self._bot_match(message, self_id, bot_identifiers or []):
                continue
            text = self._message_text(message)
            if not text:
                continue
            sender = self._sender_info(message)
            name = str(
                sender.get("user_cardname")
                or sender.get("user_nickname")
                or sender.get("user_id")
                or "未知用户"
            )
            timestamp = self._timestamp(message)
            clock = format_history_clock(timestamp) if timestamp is not None else ""
            if clock:
                line = f"{clock} {name}: {text}"
                last_time = clock
            else:
                line = f"{name}: {text}"
            lines.append(line)
        return lines, last_time

    async def build_context(
        self,
        stream_id: str,
        config: dict[str, Any],
        *,
        unanswered_count: int = 0,
    ) -> dict[str, Any]:
        del unanswered_count
        context_settings = config.get("context_settings", {})
        if not isinstance(context_settings, dict):
            context_settings = {}
        mode = str(context_settings.get("source_mode") or "平台聊天流水")
        try:
            count = max(0, int(context_settings.get("platform_history_count", 20) or 0))
        except (TypeError, ValueError):
            count = 20
        self_id = str(config.get("_self_id") or "")
        identifiers = [
            item.strip()
            for item in str(context_settings.get("bot_identifiers") or "")
            .replace("，", ",")
            .split(",")
            if item.strip()
        ]
        include_bot = bool(context_settings.get("include_bot_messages", True))
        lines, last_time = await self.build_lines(
            stream_id,
            count=count,
            self_id=self_id,
            bot_identifiers=identifiers,
            include_bot_messages=include_bot,
        )
        selected = lines[-count:] if count > 0 else []
        return {
            "mode": mode,
            "lines": selected,
            "lines_text": "\n".join(selected) if selected else "(暂无可用聊天记录)",
            "last_time": last_time or "(未知)",
            "readable": "\n".join(selected),
            "count": len(selected),
        }

    async def build_conversation_text(self, stream_id: str, limit: int = 20) -> str:
        lines, _ = await self.build_lines(stream_id, count=limit)
        return "\n".join(lines)


__all__ = ["ContextService"]

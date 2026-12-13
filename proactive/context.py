"""聊天上下文读取与格式化。"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any

from maibot_sdk.context import PluginContext

from .time_utils import format_history_clock, format_relative_age, load_timezone


class ContextService:
    """从 MaiBot 消息历史读取主动消息所需上下文。"""

    def __init__(
        self,
        ctx: PluginContext,
        *,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.ctx = ctx
        self.timezone = load_timezone(timezone_name)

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
    def _bot_match(
        message: dict[str, Any],
        self_id: str,
        identifiers: list[str],
        bot_names: list[str] | None = None,
    ) -> bool:
        info = message.get("message_info") if isinstance(message.get("message_info"), dict) else {}
        user = info.get("user_info") if isinstance(info.get("user_info"), dict) else {}
        user_id = str(user.get("user_id") or "").strip()
        account_id = str(message.get("account_id") or "").strip()
        if self_id and user_id == str(self_id).strip():
            return True
        if account_id and user_id and user_id == account_id:
            return True
        name = str(
            user.get("user_cardname")
            or user.get("user_nickname")
            or user.get("user_id")
            or ""
        ).strip()
        lowered = name.lower()
        if not lowered:
            return False
        if bot_names:
            for bot_name in bot_names:
                candidate = str(bot_name or "").strip().lower()
                if candidate and lowered == candidate:
                    return True
        if not identifiers:
            return False
        return any(identifier.lower() in lowered for identifier in identifiers if identifier)

    async def fetch(
        self,
        stream_id: str,
        limit: int = 20,
        *,
        hours: int = 24 * 30,
        filter_mai: bool = False,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        try:
            kwargs: dict[str, Any] = {
                "chat_id": stream_id,
                "limit": min(max(limit, 1), 200),
                "hours": hours,
                "include_binary_data": False,
                "limit_mode": "latest",
            }
            if filter_mai:
                kwargs["filter_mai"] = True
            result = await self.ctx.call_capability("message.get_recent", **kwargs)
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

    @classmethod
    def _sort_messages_chronologically(
        cls,
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """确保消息按时间从旧到新排列，时间戳缺失时保持原序。"""
        indexed: list[tuple[int, float | None, dict[str, Any]]] = []
        sortable = 0
        for idx, msg in enumerate(messages):
            ts = cls._timestamp(msg)
            epoch: float | None = None
            if isinstance(ts, datetime):
                epoch = ts.timestamp()
                sortable += 1
            indexed.append((idx, epoch, msg))
        if sortable < 2:
            return messages
        indexed.sort(key=lambda item: (item[1] is None, item[1] or 0.0, item[0]))
        return [item[2] for item in indexed]

    async def build_lines(
        self,
        stream_id: str,
        *,
        count: int,
        self_id: str = "",
        bot_identifiers: list[str] | None = None,
        bot_names: list[str] | None = None,
        include_bot_messages: bool = True,
    ) -> tuple[list[str], str, str]:
        if count <= 0:
            return [], "", ""
        fetch_limit = min(200, count * 2 if not include_bot_messages else count)
        messages = await self.fetch(
            stream_id,
            fetch_limit,
            filter_mai=not include_bot_messages,
        )
        messages = self._sort_messages_chronologically(messages)
        lines: list[str] = []
        last_time = ""
        last_timestamp: Any = None
        for message in messages:
            if not isinstance(message, dict):
                continue
            is_bot = self._bot_match(message, self_id, bot_identifiers or [], bot_names=bot_names)
            if not include_bot_messages and is_bot:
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
            if is_bot and "(你)" not in name:
                name = f"{name}(你)"
            timestamp = self._timestamp(message)
            clock = format_history_clock(timestamp, self.timezone) if timestamp is not None else ""
            if clock:
                line = f"{clock} {name}: {text}"
                last_time = clock
                last_timestamp = timestamp
            else:
                line = f"{name}: {text}"
            lines.append(line)
        selected = lines[-count:] if count > 0 else []
        last_relative = (
            format_relative_age(last_timestamp, self.timezone)
            if last_timestamp is not None
            else ""
        )
        return selected, last_time, last_relative

    async def build_context(
        self,
        stream_id: str,
        config: dict[str, Any],
        *,
        unanswered_count: int = 0,
        bot_names: list[str] | None = None,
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
        selected, last_time, last_relative = await self.build_lines(
            stream_id,
            count=count,
            self_id=self_id,
            bot_identifiers=identifiers,
            bot_names=bot_names,
            include_bot_messages=include_bot,
        )
        return {
            "mode": mode,
            "lines": selected,
            "lines_text": "\n".join(selected) if selected else "(暂无可用聊天记录)",
            "last_time": last_time or "(未知)",
            "last_relative_age": last_relative,
            "readable": "\n".join(selected),
            "count": len(selected),
        }

    async def build_conversation_text(self, stream_id: str, limit: int = 20) -> str:
        lines, _, _ = await self.build_lines(stream_id, count=limit)
        return "\n".join(lines)


__all__ = ["ContextService"]

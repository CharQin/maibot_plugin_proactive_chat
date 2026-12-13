"""MaiBot 聊天流发现与真实 stream_id 解析。"""

from __future__ import annotations

import copy
import time
from typing import Any

from maibot_sdk.context import PluginContext


_GROUP_WORDS = {"group", "groupmessage", "群聊", "群组", "g"}
_PRIVATE_WORDS = {
    "private",
    "privatemessage",
    "friend",
    "friendmessage",
    "私聊",
    "好友",
    "p",
}


def normalize_chat_type(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in _GROUP_WORDS:
        return "group"
    if text in _PRIVATE_WORDS:
        return "private"
    return ""


class StreamResolver:
    """发现、缓存并解析 MaiBot 聊天流。"""

    def __init__(self, ctx: PluginContext, *, cache_seconds: float = 30.0) -> None:
        self.ctx = ctx
        self.cache_seconds = cache_seconds
        self._streams: dict[str, dict[str, Any]] = {}
        # 入站 Hook 拿到的流可能尚未被宿主登记到 chat.*_streams 中。
        # 单独保存这些“见过”的流，并在每次发现结果里合并，避免缓存刷新后丢失。
        self._remembered: dict[str, dict[str, Any]] = {}
        self._loaded_at = 0.0

    @staticmethod
    def normalize_stream(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {}
        stream = copy.deepcopy(raw)
        stream_id = str(
            stream.get("stream_id")
            or stream.get("session_id")
            or stream.get("id")
            or ""
        ).strip()
        if not stream_id:
            return {}
        stream["stream_id"] = stream_id
        stream["session_id"] = stream_id
        is_group = bool(stream.get("is_group_session"))
        chat_type = normalize_chat_type(stream.get("chat_type"))
        if not chat_type:
            chat_type = normalize_chat_type(stream.get("scope"))
        if chat_type:
            is_group = chat_type == "group"
        message_info = stream.get("message_info")
        if isinstance(message_info, dict):
            group_info = message_info.get("group_info")
            if isinstance(group_info, dict) and str(group_info.get("group_id") or "").strip():
                is_group = True
                if not stream.get("group_id"):
                    stream["group_id"] = str(group_info.get("group_id") or "").strip()
                if not stream.get("group_name") and group_info.get("group_name"):
                    stream["group_name"] = str(group_info.get("group_name") or "").strip()
            user_info = message_info.get("user_info")
            if isinstance(user_info, dict) and not is_group:
                if not stream.get("user_id") and user_info.get("user_id"):
                    stream["user_id"] = str(user_info.get("user_id") or "").strip()
                if not stream.get("user_nickname") and user_info.get("user_nickname"):
                    stream["user_nickname"] = str(user_info.get("user_nickname") or "").strip()
                if not stream.get("user_cardname") and user_info.get("user_cardname"):
                    stream["user_cardname"] = str(user_info.get("user_cardname") or "").strip()
        stream["is_group_session"] = is_group
        stream["chat_type"] = "group" if is_group else "private"
        stream["user_id"] = str(stream.get("user_id") or "")
        stream["group_id"] = str(stream.get("group_id") or "")
        stream["platform"] = str(stream.get("platform") or "")
        return stream

    def remember_stream(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """从入站 Hook 的序列化 SessionMessage 中缓存真实聊天流。"""

        if not isinstance(message, dict):
            return None
        stream_id = str(message.get("session_id") or "").strip()
        if not stream_id:
            return None

        message_info = message.get("message_info")
        if not isinstance(message_info, dict):
            message_info = {}
        user_info = message_info.get("user_info")
        if not isinstance(user_info, dict):
            user_info = {}
        group_info = message_info.get("group_info")
        if not isinstance(group_info, dict):
            group_info = {}

        group_id = str(group_info.get("group_id") or "").strip()
        user_id = str(user_info.get("user_id") or "").strip()
        is_group = bool(group_id)
        raw_stream: dict[str, Any] = {
            "stream_id": stream_id,
            "session_id": stream_id,
            "is_group_session": is_group,
            "chat_type": "group" if is_group else "private",
            "platform": str(message.get("platform") or "").strip(),
            "account_id": str(message.get("account_id") or "").strip(),
            "scope": str(message.get("scope") or "").strip(),
        }
        if is_group:
            raw_stream.update(
                {
                    "group_id": group_id,
                    "group_name": str(group_info.get("group_name") or "").strip(),
                }
            )
        else:
            raw_stream.update(
                {
                    "user_id": user_id,
                    "user_nickname": str(user_info.get("user_nickname") or "").strip(),
                    "user_cardname": str(user_info.get("user_cardname") or "").strip(),
                }
            )

        stream = self.normalize_stream(raw_stream)
        if not stream:
            return None
        self._remembered[stream_id] = copy.deepcopy(stream)
        self._streams[stream_id] = copy.deepcopy(stream)
        self._loaded_at = time.monotonic()
        return copy.deepcopy(stream)

    async def discover(self, *, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._streams and now - self._loaded_at < self.cache_seconds:
            return list(copy.deepcopy(self._streams).values())

        collected: dict[str, dict[str, Any]] = {}
        calls = (
            ("chat.get_all_streams", {"platform": "all_platforms"}),
            ("chat.get_group_streams", {"platform": "all_platforms"}),
            ("chat.get_private_streams", {"platform": "all_platforms"}),
        )
        for capability, payload in calls:
            try:
                result = await self.ctx.call_capability(capability, **payload)
                rows = result.get("streams", []) if isinstance(result, dict) else result
                if not isinstance(rows, list):
                    continue
                for raw in rows:
                    stream = self.normalize_stream(raw)
                    if stream:
                        collected[stream["stream_id"]] = stream
            except Exception as exc:
                self.ctx.logger.debug(f"读取聊天流失败（{capability}）: {exc}")

        # 以入站 Hook 记住的流为兜底，再由宿主最新发现结果覆盖，避免旧缓存覆盖新鲜元数据。
        merged: dict[str, dict[str, Any]] = copy.deepcopy(self._remembered)
        for stream_id, stream in collected.items():
            existing = merged.get(stream_id)
            if existing:
                combined = dict(existing)
                for key, value in stream.items():
                    if value not in (None, ""):
                        combined[key] = value
                merged[stream_id] = combined
            else:
                merged[stream_id] = stream
        self._streams = merged
        self._loaded_at = now
        return list(copy.deepcopy(self._streams).values())

    async def get_stream(self, stream_id: str, *, force: bool = False) -> dict[str, Any] | None:
        key = str(stream_id or "").strip()
        if not key:
            return None
        await self.discover(force=force)
        if key in self._streams:
            return copy.deepcopy(self._streams[key])
        # 配置里可能是旧版 UMO 或手工目标表达式，统一交给 resolve 处理。
        return await self.resolve(key, create_missing=False)

    @staticmethod
    def parse_identifier(identifier: str) -> dict[str, str] | None:
        """解析 ``平台:目标:类型``。

        同时兼容旧版 AstrBot 的 FriendMessage / GroupMessage 写法。
        目标本身若含冒号，仍取中间全部片段作为目标。
        """

        text = str(identifier or "").strip()
        parts = text.split(":")
        if len(parts) < 3:
            return None
        platform = parts[0].strip()
        middle_type = normalize_chat_type(parts[1])
        last_type = normalize_chat_type(parts[-1])
        if middle_type and not last_type:
            # 旧版 AstrBot UMO：平台:消息类型:目标ID。
            chat_type = middle_type
            target = ":".join(parts[2:]).strip()
        elif last_type:
            # MaiBot/新配置：平台:目标ID:private/group。
            chat_type = last_type
            target = ":".join(parts[1:-1]).strip()
        else:
            return None
        if not platform or not chat_type or not target:
            return None
        return {"platform": platform, "target_id": target, "chat_type": chat_type}

    async def resolve(
        self,
        identifier: str,
        *,
        create_missing: bool = True,
    ) -> dict[str, Any] | None:
        text = str(identifier or "").strip()
        if not text:
            return None

        await self.discover()
        if text in self._streams:
            return copy.deepcopy(self._streams[text])

        parsed = self.parse_identifier(text)
        if parsed:
            platform = parsed["platform"].lower()
            chat_type = parsed["chat_type"]
            target_id = parsed["target_id"]

            # 平台按小写比较；真实会话 platform 通常已是小写。
            for stream in self._streams.values():
                if str(stream.get("platform", "")).lower() != platform:
                    continue
                if bool(stream.get("is_group_session")) != (chat_type == "group"):
                    continue
                actual_target = (
                    str(stream.get("group_id") or "")
                    if chat_type == "group"
                    else str(stream.get("user_id") or "")
                )
                if actual_target == target_id:
                    return copy.deepcopy(stream)

            if not create_missing:
                return None
            try:
                if chat_type == "group":
                    result = await self.ctx.chat.open_session(
                        platform=platform,
                        chat_type="group",
                        group_id=target_id,
                    )
                else:
                    result = await self.ctx.chat.open_session(
                        platform=platform,
                        chat_type="private",
                        user_id=target_id,
                    )
                raw_stream = result.get("stream") if isinstance(result, dict) else None
                if raw_stream is None and isinstance(result, dict) and result.get("success"):
                    raw_stream = result
                stream = self.normalize_stream(raw_stream)
                if stream:
                    self._streams[stream["stream_id"]] = stream
                    return copy.deepcopy(stream)
            except Exception as exc:
                self.ctx.logger.warning(f"无法打开聊天流 {text}: {exc}")
            return None

        # 最后尝试把裸 ID 当作真实 session_id 交给宿主刷新一次。
        await self.discover(force=True)
        if text in self._streams:
            return copy.deepcopy(self._streams[text])
        return None

    async def resolve_many(self, identifiers: list[str]) -> list[dict[str, Any]]:
        resolved: dict[str, dict[str, Any]] = {}
        for identifier in identifiers:
            stream = await self.resolve(identifier)
            if stream:
                resolved[stream["stream_id"]] = stream
        return list(resolved.values())

    async def find_by_target(
        self,
        *,
        platform: str,
        target_id: str,
        chat_type: str,
        create_missing: bool = False,
    ) -> dict[str, Any] | None:
        platform = str(platform or "").strip().lower()
        target_id = str(target_id or "").strip()
        chat_type = normalize_chat_type(chat_type)
        if not platform or not target_id or not chat_type:
            return None
        await self.discover()
        for stream in self._streams.values():
            if str(stream.get("platform", "")).lower() != platform:
                continue
            if bool(stream.get("is_group_session")) != (chat_type == "group"):
                continue
            actual_target = (
                str(stream.get("group_id") or "")
                if chat_type == "group"
                else str(stream.get("user_id") or "")
            )
            if actual_target == target_id:
                return copy.deepcopy(stream)
        if create_missing:
            return await self.resolve(f"{platform}:{target_id}:{chat_type}", create_missing=True)
        return None


__all__ = ["StreamResolver", "normalize_chat_type"]

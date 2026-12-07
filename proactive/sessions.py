"""会话识别与配置解析。"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from maibot_sdk.context import PluginContext

from .storage import OverrideStore, RuntimeToggleStore, deep_merge
from .streams import StreamResolver, normalize_chat_type


class SessionManager:
    """处理私聊/群聊判定、session_list 匹配和会话覆写合并。"""

    def __init__(
        self,
        ctx: PluginContext,
        settings,
        streams: StreamResolver,
        overrides: OverrideStore,
        toggles: RuntimeToggleStore,
    ) -> None:
        self.ctx = ctx
        self._settings = settings
        self.streams = streams
        self.overrides = overrides
        self.toggles = toggles

    def update_settings(self, settings) -> None:
        self._settings = settings

    @property
    def settings(self):
        return self._settings

    @staticmethod
    def _as_dict(value: Any) -> dict[str, Any]:
        if hasattr(value, "to_legacy_dict"):
            return value.to_legacy_dict()
        if hasattr(value, "model_dump"):
            return value.model_dump(mode="python")
        return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}

    def _settings_dict(self) -> dict[str, Any]:
        return self._as_dict(self._settings)

    def _get_typed_settings(self, session_type: str) -> dict[str, Any]:
        key = "group_settings" if session_type == "group" else "friend_settings"
        return self._as_dict(self._settings_dict().get(key, {}))

    @staticmethod
    def _stream_candidates(stream: Mapping[str, Any] | None, stream_id: str) -> set[str]:
        candidates: set[str] = {str(stream_id).strip().lower()}
        if stream:
            platform = str(stream.get("platform") or "")
            if stream.get("is_group_session"):
                target = str(stream.get("group_id") or "")
                chat_type = "group"
            else:
                target = str(stream.get("user_id") or "")
                chat_type = "private"
            if platform and target:
                candidates.add(f"{platform}:{target}:{chat_type}".lower())
                if chat_type == "group":
                    candidates.add(f"{platform}:GroupMessage:{target}".lower())
                    candidates.add(f"{platform}:group:{target}".lower())
                else:
                    candidates.add(f"{platform}:FriendMessage:{target}".lower())
                    candidates.add(f"{platform}:PrivateMessage:{target}".lower())
                    candidates.add(f"{platform}:private:{target}".lower())
                candidates.add(target.strip().lower())
            group_id = str(stream.get("group_id") or "")
            user_id = str(stream.get("user_id") or "")
            if group_id:
                candidates.add(group_id.strip().lower())
            if user_id:
                candidates.add(user_id.strip().lower())
        return candidates

    async def stream_metadata(self, stream_id: str) -> dict[str, Any] | None:
        return await self.streams.get_stream(stream_id)

    async def resolve_stream_id(self, identifier: str) -> str:
        """把旧版 UMO 或手工目标表达式解析成宿主真实 stream_id。

        MaiBot 的发送与消息能力都需要真实聊天流 ID。管理员仍可能从旧版
        AstrBot 配置或文档中复制 ``平台:消息类型:目标`` 形式的 UMO，
        因此管理端与权限检查统一先经过这里解析；找不到活跃流时保留原值，
        方便用户稍后重新打开会话。
        """

        value = str(identifier or "").strip()
        if not value:
            return ""
        stream = await self.streams.resolve(value, create_missing=False)
        if stream:
            return str(stream.get("stream_id") or value)
        return value

    async def get_session_type(self, stream_id: str) -> str | None:
        stream = await self.streams.get_stream(stream_id)
        if stream:
            return "group" if stream.get("is_group_session") else "private"
        parsed = self.streams.parse_identifier(stream_id)
        if parsed:
            return parsed["chat_type"]
        return None

    async def _match_session_list(
        self,
        stream_id: str,
        stream_type: str,
        stream: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, bool]:
        settings = self._get_typed_settings(stream_type)
        if not settings.get("enable", False):
            return None, False
        if bool(settings.get("select_all_sessions", False)):
            return copy.deepcopy(settings), True
        session_list = settings.get("session_list", [])
        if not isinstance(session_list, list):
            session_list = []
        candidates = self._stream_candidates(stream, stream_id)
        matched = False
        for raw_item in session_list:
            item = str(raw_item or "").strip()
            if not item:
                continue
            if item.lower() in candidates:
                matched = True
                break
            parsed = self.streams.parse_identifier(item)
            if not parsed or not stream or parsed["chat_type"] != stream_type:
                continue
            if str(stream.get("platform") or "").lower() != parsed["platform"].lower():
                continue
            actual_target = str(
                stream.get("group_id") if stream_type == "group" else stream.get("user_id") or ""
            )
            if actual_target == parsed["target_id"]:
                matched = True
                break
        return (copy.deepcopy(settings), True) if matched else (None, False)

    async def get_base_config(
        self,
        stream_id: str,
        *,
        stream: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        key = str(stream_id or "").strip()
        if not key:
            return None
        stream = stream or await self.streams.get_stream(key)
        stream_type = (
            "group" if stream and stream.get("is_group_session") else "private"
        ) if stream else (self.streams.parse_identifier(key) or {}).get("chat_type")
        if stream_type not in {"group", "private"}:
            return None
        config, matched = await self._match_session_list(key, stream_type, stream)
        if not matched or config is None:
            return None
        config["_session_type"] = stream_type
        config["_from_session_list"] = True
        config["_stream_id"] = key
        return config

    async def get_session_config(self, stream_id: str) -> dict[str, Any] | None:
        key = str(stream_id or "").strip()
        base = await self.get_base_config(key)
        if not base:
            return None
        override = await self.overrides.get(key)
        effective = deep_merge(base, override)
        effective["_session_type"] = base.get("_session_type")
        effective["_from_session_list"] = True
        effective["_stream_id"] = key
        effective["_session_name"] = (
            override.get("session_name") if isinstance(override, dict) else None
        )
        effective["_override_keys"] = sorted(override)
        effective["_has_override"] = bool(override)
        return effective

    async def get_effective_config(self, stream_id: str) -> dict[str, Any] | None:
        return await self.get_session_config(stream_id)

    async def is_enabled(self, stream_id: str) -> bool:
        config = await self.get_session_config(stream_id)
        if not config or not bool(config.get("enable", False)):
            return False
        return await self.toggles.is_enabled(stream_id)

    async def get_display_name(
        self,
        stream_id: str,
        config: Mapping[str, Any] | None = None,
        *,
        stream: Mapping[str, Any] | None = None,
    ) -> str:
        config = config or await self.get_session_config(stream_id) or {}
        explicit = str(config.get("_session_name") or "").strip()
        if explicit:
            return explicit
        stream = stream or await self.streams.get_stream(stream_id)
        if stream:
            if stream.get("is_group_session"):
                name = str(stream.get("group_name") or "").strip()
            else:
                name = str(
                    stream.get("user_cardname")
                    or stream.get("user_nickname")
                    or stream.get("user_id")
                    or ""
                ).strip()
            if name:
                return name
        return str(stream_id)

    async def get_session_label(
        self,
        stream_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> str:
        stream = await self.streams.get_stream(stream_id)
        if stream and stream.get("is_group_session"):
            group_name = str(stream.get("group_name") or "").strip()
            group_id = str(stream.get("group_id") or "").strip()
            if group_name and group_id and group_name != group_id:
                return f"群聊「{group_name}」({group_id})"
            return f"群聊「{group_name or group_id or stream_id}」"
        if stream:
            name = str(
                stream.get("user_cardname") or stream.get("user_nickname") or stream.get("user_id") or ""
            ).strip()
            return f"私聊「{name or stream_id}」"
        return str(stream_id)

    async def known_stream_ids(self) -> list[str]:
        known: set[str] = set()
        settings = self._settings_dict()
        discovered: list[dict[str, Any]] | None = None
        for key in ("friend_settings", "group_settings"):
            section = settings.get(key, {})
            if not isinstance(section, dict):
                continue
            select_all = section.get("enable", False) and bool(
                section.get("select_all_sessions", False)
            )
            if select_all:
                if discovered is None:
                    discovered = await self.streams.discover()
                want_group = key == "group_settings"
                for stream in discovered:
                    if bool(stream.get("is_group_session")) != want_group:
                        continue
                    stream_id = str(stream.get("stream_id") or "").strip()
                    if stream_id:
                        known.add(stream_id)
                continue
            for identifier in section.get("session_list", []) or []:
                stream = await self.streams.resolve(str(identifier), create_missing=False)
                known.add(str(stream.get("stream_id")) if stream else str(identifier))
        known.update((await self.overrides.all()).keys())
        return sorted(item for item in known if item)

    async def get_group_idle_minutes(self, stream_id: str, config: Mapping[str, Any] | None = None) -> int:
        config = config or await self.get_session_config(stream_id) or {}
        value = config.get("group_idle_trigger_minutes", 30)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 30

    @staticmethod
    def config_category(config: Mapping[str, Any] | None) -> str:
        if not config:
            return "unknown"
        return str(config.get("_session_type") or "unknown")


__all__ = ["SessionManager"]

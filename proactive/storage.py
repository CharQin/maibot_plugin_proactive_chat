"""主动消息插件的异步 JSON 持久化层。

所有状态文件都位于 MaiBot 分配给插件的 ``ctx.paths.data_dir`` 下。
写入采用“同目录临时文件 + os.replace”的原子方式，避免在 Windows
上因文件占用或进程退出产生半截 JSON。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Generic, TypeVar


T = TypeVar("T")


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """递归合并字典，``override`` 中的值优先。"""

    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        if (
            isinstance(value, Mapping)
            and isinstance(merged.get(key), Mapping)
        ):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def deep_diff(base: Any, effective: Any, *, path: str = "") -> Any:
    """计算 effective 相对 base 的差异。

    返回 ``_UNCHANGED`` 表示没有差异；调用方据此避免把默认值误写成
    会话覆写。字典差异以嵌套字典形式返回，列表与标量按整体替换处理。
    """

    if isinstance(base, Mapping) and isinstance(effective, Mapping):
        result: dict[str, Any] = {}
        for key in effective:
            if key not in base:
                result[str(key)] = copy.deepcopy(effective[key])
                continue
            diff = deep_diff(base[key], effective[key], path=f"{path}.{key}".strip("."))
            if diff is not _UNCHANGED:
                result[str(key)] = diff
        return result if result else _UNCHANGED
    if base != effective:
        return copy.deepcopy(effective)
    return _UNCHANGED


class _Unchanged:
    def __repr__(self) -> str:
        return "<未变化>"


_UNCHANGED = _Unchanged()


class JsonFileStore(Generic[T]):
    """带读写锁的 JSON 文件存储。"""

    def __init__(
        self,
        path: Path,
        default_factory: Callable[[], T],
        *,
        validator: Callable[[Any], T] | None = None,
    ) -> None:
        self.path = Path(path)
        self._default_factory = default_factory
        self._validator = validator
        self._data: T = default_factory()
        self._loaded = False
        self._lock = asyncio.Lock()
        # 最近一次写入是否成功。JSON 持久化接口会返回业务数据，因此调用方
        # 需要一个独立标记来区分“内存已更新”和“已经原子落盘”。
        self.last_write_ok = False

    def _normalize(self, raw: Any) -> T:
        if self._validator is not None:
            return self._validator(raw)
        if isinstance(raw, type(self._default_factory())):
            return raw
        return raw  # type: ignore[return-value]

    async def load(self) -> T:
        """从磁盘读取数据；文件不存在或损坏时回退默认值。"""

        async with self._lock:
            if self._loaded:
                return copy.deepcopy(self._data)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self._data = self._default_factory()
                self._loaded = True
                return copy.deepcopy(self._data)
            try:
                raw = await asyncio.to_thread(
                    self.path.read_text,
                    encoding="utf-8",
                )
                parsed = json.loads(raw)
                self._data = self._normalize(parsed)
            except Exception:
                self._data = self._default_factory()
            self._loaded = True
            return copy.deepcopy(self._data)

    async def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        if not self.path.exists():
            self._data = self._default_factory()
            self._loaded = True
            return
        try:
            raw = await asyncio.to_thread(self.path.read_text, encoding="utf-8")
            self._data = self._normalize(json.loads(raw))
        except Exception:
            self._data = self._default_factory()
        self._loaded = True

    async def snapshot(self) -> T:
        async with self._lock:
            await self._ensure_loaded_locked()
            return copy.deepcopy(self._data)

    async def replace(self, data: T) -> bool:
        async with self._lock:
            await self._ensure_loaded_locked()
            self._data = copy.deepcopy(data)
            return await self._write_locked()

    async def update(self, mutator: Callable[[T], T | None]) -> T:
        """在锁内修改数据并原子落盘。

        ``mutator`` 可以直接修改传入对象并返回 None，也可以返回新对象。
        """

        async with self._lock:
            await self._ensure_loaded_locked()
            work = copy.deepcopy(self._data)
            result = mutator(work)
            self._data = copy.deepcopy(work if result is None else result)
            await self._write_locked()
            return copy.deepcopy(self._data)

    async def _write_locked(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            self._data,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        temp_path: Path | None = None
        try:
            fd, raw_temp_path = await asyncio.to_thread(
                tempfile.mkstemp,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            os.close(fd)
            temp_path = Path(raw_temp_path)

            def _write_and_replace() -> None:
                temp_path.write_text(payload, encoding="utf-8")
                os.replace(temp_path, self.path)

            await asyncio.to_thread(_write_and_replace)
            self.last_write_ok = True
            return True
        except Exception:
            self.last_write_ok = False
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return False


class SessionDataStore:
    """保存每个聊天流的调度与计数状态。"""

    def __init__(self, path: Path) -> None:
        self.store = JsonFileStore[dict[str, dict[str, Any]]](
            path,
            lambda: {},
            validator=self._validate,
        )

    @staticmethod
    def _validate(raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): copy.deepcopy(value)
            for key, value in raw.items()
            if isinstance(value, dict)
        }

    async def load(self) -> None:
        await self.store.load()

    async def all(self) -> dict[str, dict[str, Any]]:
        return await self.store.snapshot()

    async def get(self, stream_id: str) -> dict[str, Any]:
        data = await self.store.snapshot()
        return copy.deepcopy(data.get(str(stream_id), {}))

    async def set(self, stream_id: str, payload: Mapping[str, Any]) -> None:
        def mutate(data: dict[str, dict[str, Any]]) -> None:
            data[str(stream_id)] = copy.deepcopy(dict(payload))

        await self.store.update(mutate)

    async def patch(self, stream_id: str, **fields: Any) -> dict[str, Any]:
        key = str(stream_id)

        def mutate(data: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
            item = data.setdefault(key, {})
            item.update(copy.deepcopy(fields))
            return data

        result = await self.store.update(mutate)
        return copy.deepcopy(result.get(key, {}))

    async def remove_fields(self, stream_id: str, *fields: str) -> None:
        def mutate(data: dict[str, dict[str, Any]]) -> None:
            item = data.get(str(stream_id))
            if item is None:
                return
            for field in fields:
                item.pop(field, None)

        await self.store.update(mutate)

    async def delete(self, stream_id: str) -> None:
        def mutate(data: dict[str, dict[str, Any]]) -> None:
            data.pop(str(stream_id), None)

        await self.store.update(mutate)


class OverrideStore:
    """会话级配置覆写存储。"""

    ALLOWED_KEYS = frozenset(
        {
            "enable",
            "session_name",
            "persona_id",
            "proactive_prompt",
            "prompt_templates",
            "context_settings",
            "auto_trigger_settings",
            "schedule_settings",
            "tts_settings",
            "segmented_reply_settings",
            "group_idle_trigger_minutes",
        }
    )

    def __init__(self, path: Path) -> None:
        self.store = JsonFileStore[dict[str, dict[str, Any]]](
            path,
            lambda: {},
            validator=self._validate,
        )

    @classmethod
    def _validate(cls, raw: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(raw, dict):
            return {}
        return {
            str(key): cls.sanitize(value)
            for key, value in raw.items()
            if isinstance(value, dict)
        }

    @classmethod
    def sanitize(cls, value: Mapping[str, Any]) -> dict[str, Any]:
        result = {
            str(key): copy.deepcopy(item)
            for key, item in value.items()
            if key in cls.ALLOWED_KEYS
        }
        return result

    async def load(self) -> None:
        await self.store.load()

    async def get(self, stream_id: str) -> dict[str, Any]:
        data = await self.store.snapshot()
        return self.sanitize(data.get(str(stream_id), {}))

    async def list_sessions(self) -> list[str]:
        data = await self.store.snapshot()
        return sorted(data)

    async def all(self) -> dict[str, dict[str, Any]]:
        return await self.store.snapshot()

    async def set(self, stream_id: str, override: Mapping[str, Any]) -> bool:
        sanitized = self.sanitize(override)
        if not sanitized:
            return await self.delete(stream_id)

        def mutate(data: dict[str, dict[str, Any]]) -> None:
            data[str(stream_id)] = sanitized

        await self.store.update(mutate)
        return True

    async def update_from_effective(
        self,
        stream_id: str,
        base: Mapping[str, Any],
        effective: Mapping[str, Any],
    ) -> bool:
        diff = deep_diff(base, effective)
        if diff is _UNCHANGED:
            return await self.delete(stream_id)
        if not isinstance(diff, dict):
            return False
        return await self.set(stream_id, diff)

    async def delete(self, stream_id: str) -> bool:
        removed = False

        def mutate(data: dict[str, dict[str, Any]]) -> None:
            nonlocal removed
            removed = str(stream_id) in data
            data.pop(str(stream_id), None)

        await self.store.update(mutate)
        return removed


class RuntimeToggleStore:
    """管理端全局/会话开关。

    该状态不写入 config.toml，因为 MaiBot SDK 没有提供安全的插件配置
    写回接口；运行时开关仅影响调度和收消息行为。
    """

    def __init__(self, path: Path) -> None:
        self.store = JsonFileStore[dict[str, Any]](
            path,
            lambda: {"global": True, "sessions": {}},
            validator=self._validate,
        )

    @staticmethod
    def _validate(raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return {"global": True, "sessions": {}}
        sessions = raw.get("sessions")
        return {
            "global": bool(raw.get("global", True)),
            "sessions": {
                str(key): bool(value)
                for key, value in (sessions.items() if isinstance(sessions, dict) else [])
            },
        }

    async def load(self) -> None:
        await self.store.load()

    async def snapshot(self) -> dict[str, Any]:
        return await self.store.snapshot()

    async def is_enabled(self, stream_id: str) -> bool:
        data = await self.store.snapshot()
        sessions = data.get("sessions", {})
        if str(stream_id) in sessions:
            return bool(sessions[str(stream_id)])
        return bool(data.get("global", True))

    async def set_global(self, enabled: bool) -> None:
        def mutate(data: dict[str, Any]) -> None:
            data["global"] = bool(enabled)
            data.setdefault("sessions", {})

        await self.store.update(mutate)

    async def set_session(self, stream_id: str, enabled: bool | None) -> None:
        def mutate(data: dict[str, Any]) -> None:
            sessions = data.setdefault("sessions", {})
            if enabled is None:
                sessions.pop(str(stream_id), None)
            else:
                sessions[str(stream_id)] = bool(enabled)

        await self.store.update(mutate)


__all__ = [
    "JsonFileStore",
    "OverrideStore",
    "RuntimeToggleStore",
    "SessionDataStore",
    "deep_diff",
    "deep_merge",
]

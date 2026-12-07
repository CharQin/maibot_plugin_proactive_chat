"""远端通知中心：拉取、缓存、已读状态与后台轮询。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from maibot_sdk.context import PluginContext


class NotificationCenter:
    """同步插件发布方通知，网络故障不影响插件主流程。"""

    BASE_URL = "https://plugincenter.aloys23.link"
    APP_SLUG = "f1b3592e-be98-4398-a3be-596e4a1ea90f"

    def __init__(
        self,
        ctx: PluginContext,
        data_dir: Path,
        settings: Mapping[str, Any],
        *,
        plugin_version: str,
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.ctx = ctx
        self.data_dir = Path(data_dir)
        self.cache_file = self.data_dir / "notifications_cache.json"
        self.settings = dict(settings)
        self.plugin_version = str(plugin_version or "0.0.0").lstrip("vV") or "0.0.0"
        self.on_change = on_change
        self._cache: dict[str, Any] = {
            "last_sync_at": None,
            "items": [],
            "read_map": {},
        }
        self._lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_error = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    def is_enabled(self) -> bool:
        enabled = self.settings.get("enabled", True)
        return enabled if isinstance(enabled, bool) else True

    def _poll_interval(self) -> int:
        try:
            value = int(self.settings.get("poll_interval_seconds", 300))
        except (TypeError, ValueError):
            value = 300
        return max(30, value)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            )
        return self._session

    async def load_cache(self) -> None:
        async with self._lock:
            await self._load_cache_locked()

    async def _load_cache_locked(self) -> None:
        try:
            if not self.cache_file.exists():
                return
            raw = await asyncio.to_thread(self.cache_file.read_text, encoding="utf-8")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                return
            self._cache = {
                "last_sync_at": payload.get("last_sync_at"),
                "items": payload.get("items")
                if isinstance(payload.get("items"), list)
                else [],
                "read_map": payload.get("read_map")
                if isinstance(payload.get("read_map"), dict)
                else {},
            }
        except Exception as exc:
            self.ctx.logger.debug(f"读取通知缓存失败，将使用空缓存: {exc}")

    async def _save_cache_locked(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            self._cache,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        temp_path: Path | None = None
        try:
            fd, raw_path = await asyncio.to_thread(
                tempfile.mkstemp,
                prefix=".notifications.",
                suffix=".tmp",
                dir=str(self.data_dir),
            )
            os.close(fd)
            temp_path = Path(raw_path)

            def _write() -> None:
                temp_path.write_text(payload, encoding="utf-8")
                os.replace(temp_path, self.cache_file)

            await asyncio.to_thread(_write)
        except Exception as exc:
            self.ctx.logger.debug(f"保存通知缓存失败: {exc}")
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    @staticmethod
    def _normalize_item(raw: Any) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        try:
            notification_id = int(raw.get("id"))
        except (TypeError, ValueError):
            return None
        title = str(raw.get("title") or "").strip()
        content = str(raw.get("content") or "").strip()
        notification_type = str(raw.get("type") or "").strip().upper()
        created_at = str(raw.get("created_at") or "").strip()
        is_active = raw.get("is_active")
        if not title or not content or not notification_type or not isinstance(is_active, bool):
            return None
        try:
            created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        content_format = str(raw.get("content_format") or "text").strip().lower()
        if content_format in {"plain", "plaintext"}:
            content_format = "text"
        if content_format not in {"text", "markdown"}:
            content_format = "text"
        return {
            "id": notification_id,
            "app_id": raw.get("app_id"),
            "title": title,
            "content": content,
            "type": notification_type,
            "created_at": created.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "is_active": is_active,
            "content_format": content_format,
        }

    async def _fetch_remote_items(self) -> list[dict[str, Any]]:
        session = await self._get_session()
        url = (
            f"{self.BASE_URL.rstrip('/')}/api/v1/{self.APP_SLUG}/notifications/updates"
        )
        async with session.get(
            url,
            params={"plugin_version": self.plugin_version},
            headers={
                "Accept": "application/json",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Cache-Control": "no-cache",
            },
        ) as response:
            if response.status != 200:
                raise RuntimeError(f"通知接口返回 HTTP {response.status}")
            payload = await response.json(content_type=None)
        if isinstance(payload, dict):
            payload = payload.get("items") or payload.get("notifications")
        if not isinstance(payload, list):
            raise ValueError("通知接口返回内容不是数组")

        items: list[dict[str, Any]] = []
        for raw in payload:
            item = self._normalize_item(raw)
            if item and item.get("is_active") is True:
                items.append(item)
        return sorted(
            items,
            key=lambda item: (str(item.get("created_at") or ""), int(item.get("id", 0))),
            reverse=True,
        )

    async def refresh(self) -> bool:
        """拉取通知；并发调用时后到者直接返回 False。"""

        if not self.is_enabled():
            return False
        if self._sync_lock.locked():
            return False
        async with self._sync_lock:
            try:
                remote_items = await self._fetch_remote_items()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = type(exc).__name__
                self.ctx.logger.debug(f"同步远端通知失败（可忽略）: {exc}")
                return False

            async with self._lock:
                old_signature = json.dumps(
                    self._cache.get("items", []), ensure_ascii=False, sort_keys=True
                )
                new_signature = json.dumps(remote_items, ensure_ascii=False, sort_keys=True)
                changed = old_signature != new_signature
                active_ids = {str(item.get("id")) for item in remote_items}
                read_map = self._cache.get("read_map", {})
                self._cache["read_map"] = {
                    str(key): bool(value)
                    for key, value in read_map.items()
                    if str(key) in active_ids
                }
                self._cache["items"] = copy.deepcopy(remote_items)
                self._cache["last_sync_at"] = (
                    datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                )
                self._last_error = ""
                await self._save_cache_locked()
            if changed and self.on_change is not None:
                try:
                    await self.on_change()
                except Exception:
                    pass
            return changed

    @staticmethod
    def _meta_locked(cache: Mapping[str, Any]) -> dict[str, Any]:
        items = cache.get("items", [])
        read_map = cache.get("read_map", {})
        items = items if isinstance(items, list) else []
        read_map = read_map if isinstance(read_map, dict) else {}
        by_type: dict[str, int] = {}
        unread = 0
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("type") or "OTHER")
            by_type[item_type] = by_type.get(item_type, 0) + 1
            if not bool(read_map.get(str(item.get("id")), False)):
                unread += 1
        return {
            "total": len(items),
            "unread": unread,
            "last_sync_at": cache.get("last_sync_at"),
            "by_type": by_type,
        }

    async def get_payload(self) -> dict[str, Any]:
        async with self._lock:
            read_map = self._cache.get("read_map", {})
            items = []
            for item in self._cache.get("items", []):
                if not isinstance(item, dict):
                    continue
                is_read = bool(read_map.get(str(item.get("id")), False))
                items.append(
                    {
                        **copy.deepcopy(item),
                        "_read": is_read,
                        "read_status": "已读" if is_read else "未读",
                    }
                )
            meta = self._meta_locked(self._cache)
            meta["enabled"] = self.is_enabled()
            meta["last_error"] = self._last_error
            return {"items": items, "meta": meta}

    async def mark_as_read(self, notification_id: int) -> dict[str, Any]:
        async with self._lock:
            self._cache.setdefault("read_map", {})[str(int(notification_id))] = True
            await self._save_cache_locked()
            return {"ok": True, "id": int(notification_id), "meta": self._meta_locked(self._cache)}

    async def mark_all_as_read(self) -> dict[str, Any]:
        async with self._lock:
            read_map = self._cache.setdefault("read_map", {})
            for item in self._cache.get("items", []):
                if isinstance(item, dict):
                    read_map[str(item.get("id"))] = True
            await self._save_cache_locked()
            return {"ok": True, "meta": self._meta_locked(self._cache)}

    async def start(self) -> None:
        await self.load_cache()
        if not self.is_enabled() or self._poll_task is not None:
            return
        self._stop_event.clear()
        self._poll_task = asyncio.create_task(
            self._poll_loop(), name="proactive-notification-poll"
        )

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.debug(f"通知轮询异常（可忽略）: {exc}")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._poll_interval()
                )
            except asyncio.TimeoutError:
                continue

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
            self._poll_task = None
        async with self._lock:
            await self._save_cache_locked()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


__all__ = ["NotificationCenter"]

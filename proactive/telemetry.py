"""匿名遥测：启动/关闭、配置快照、心跳、错误与功能事件。"""

from __future__ import annotations

import asyncio
import base64
import copy
import importlib.metadata
import platform
import re
import time
import traceback
import uuid
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from maibot_sdk.context import PluginContext


class TelemetryManager:
    """严格脱敏、best-effort 的匿名遥测管理器。"""

    ENDPOINT = "https://plugincenter.aloys23.link/api/ingest"
    _ENCODED_APP_KEY = "dGtfTUlMdzk5NTZ4aGNZTm54RzBzSHZzdFl3VjhnN0YtUmc="
    _APP_KEY = base64.b64decode(_ENCODED_APP_KEY).decode()
    _RATE_LIMIT_COOLDOWN = 300
    _CONNECTION_COOLDOWN = 60
    _BACKLOG_MAX_SIZE = 200
    _DRAIN_BATCH_SIZE = 10
    _DRAIN_INTERVAL = 5
    _FLUSH_THRESHOLD = 5
    _FLUSH_TIMEOUT = 15
    _UMO_PATTERN = re.compile(
        r"(?P<umo>[A-Za-z0-9_.-]+:(?:FriendMessage|PrivateMessage|GroupMessage|GuildMessage):[^\s,'\"]+)",
        re.IGNORECASE,
    )
    _KEY_VALUE_PATTERN = re.compile(
        r"(?i)(password|token|secret|api[_-]?key|app[_-]?key)(\s*[=:]\s*)([^,\s]+)"
    )
    _SENSITIVE_KEYS = {
        "password",
        "api_key",
        "tts_api_key",
        "token",
        "secret",
        "app_key",
        "tts_base_url",
    }
    _PROMPT_KEYS = {
        "proactive_prompt",
        "platform_history_prompt",
        "prompt",
        "system_prompt",
        "content_cleanup_rule",
    }

    def __init__(
        self,
        ctx: PluginContext,
        data_dir: Path,
        config: Mapping[str, Any],
        *,
        plugin_version: str,
    ) -> None:
        self.ctx = ctx
        self.data_dir = Path(data_dir)
        self._config = copy.deepcopy(dict(config))
        self.plugin_version = str(plugin_version or "unknown")
        self._enabled = self._read_enabled(self._config)
        self._instance_id = self._get_or_create_instance_id()
        self._session: aiohttp.ClientSession | None = None
        self._rate_limited_until = 0.0
        self._feature_buffer: list[dict[str, Any]] = []
        self._backlog: deque[dict[str, Any]] = deque(maxlen=self._BACKLOG_MAX_SIZE)
        self._flush_timer_task: asyncio.Task[None] | None = None
        self._drain_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @staticmethod
    def _read_enabled(config: Mapping[str, Any]) -> bool:
        section = config.get("telemetry_config")
        if not isinstance(section, Mapping):
            return True
        value = section.get("enabled", True)
        return value if isinstance(value, bool) else True

    def apply_config(self, config: Mapping[str, Any]) -> None:
        self._config = copy.deepcopy(dict(config))
        enabled = self._read_enabled(self._config)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        if not enabled:
            self._cancel_flush_timer()
            self._feature_buffer.clear()
            self._backlog.clear()
            if self._drain_task and not self._drain_task.done():
                self._drain_task.cancel()
            self._drain_task = None

    def _get_or_create_instance_id(self) -> str:
        path = self.data_dir / ".telemetry_id"
        try:
            if path.exists():
                value = path.read_text(encoding="utf-8").strip()
                if value:
                    return value
            value = str(uuid.uuid4())
            self.data_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(value, encoding="utf-8")
            return value
        except Exception:
            return str(uuid.uuid4())

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=5)
            )
        return self._session

    @staticmethod
    def _event(event_name: str, data: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {
            "event": event_name,
            "data": copy.deepcopy(dict(data or {})),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    async def track(self, event_name: str, data: Mapping[str, Any] | None = None) -> bool:
        if not self._enabled or self._closed:
            return False
        event = self._event(event_name, self._sanitize_data(dict(data or {})))
        if time.monotonic() < self._rate_limited_until:
            self._backlog.append(event)
            return True
        return await self._send_batch([event])

    async def _send_batch(
        self,
        events: list[dict[str, Any]],
        *,
        requeue_on_failure: bool = True,
    ) -> bool:
        if not events:
            return True
        if not self._enabled or self._closed:
            return False
        now = time.monotonic()
        if now < self._rate_limited_until:
            if requeue_on_failure:
                self._backlog.extend(events)
            return False
        payload = {
            "instance_id": self._instance_id,
            "version": self.plugin_version,
            "env": "production",
            "batch": events,
        }
        try:
            session = await self._get_session()
            async with session.post(
                self.ENDPOINT,
                json=payload,
                headers={
                    "Content-Type": "application/json",
                    "X-App-Key": self._APP_KEY,
                },
            ) as response:
                if response.status == 200:
                    self._maybe_start_drain()
                    return True
                if response.status == 429:
                    self._rate_limited_until = now + self._RATE_LIMIT_COOLDOWN
                    if requeue_on_failure:
                        self._backlog.extend(events)
                    return False
        except asyncio.CancelledError:
            raise
        except (aiohttp.ClientConnectionError, asyncio.TimeoutError):
            self._rate_limited_until = now + self._CONNECTION_COOLDOWN
            if requeue_on_failure:
                self._backlog.extend(events)
            return False
        except Exception as exc:
            self.ctx.logger.debug(f"匿名遥测发送失败（可忽略）: {exc}")
            return False
        if requeue_on_failure:
            self._backlog.extend(events)
        return False

    async def _flush_feature_buffer(self) -> None:
        if not self._feature_buffer:
            return
        events = self._feature_buffer
        self._feature_buffer = []
        await self._send_batch(events)

    async def _flush_timer_expired(self) -> None:
        try:
            await asyncio.sleep(self._FLUSH_TIMEOUT)
            self._flush_timer_task = None
            await self._flush_feature_buffer()
        except asyncio.CancelledError:
            pass

    def _cancel_flush_timer(self) -> None:
        if self._flush_timer_task and not self._flush_timer_task.done():
            self._flush_timer_task.cancel()
        self._flush_timer_task = None

    def _ensure_flush_timer(self) -> None:
        if self._flush_timer_task is None or self._flush_timer_task.done():
            self._flush_timer_task = asyncio.create_task(
                self._flush_timer_expired(), name="proactive-telemetry-flush"
            )

    def _maybe_start_drain(self) -> None:
        if not self._backlog or not self._enabled or self._closed:
            return
        if self._drain_task is not None and not self._drain_task.done():
            return
        self._drain_task = asyncio.create_task(
            self._drain_backlog(), name="proactive-telemetry-drain"
        )

    async def _drain_backlog(self) -> None:
        try:
            while self._backlog and self._enabled and not self._closed:
                batch: list[dict[str, Any]] = []
                for _ in range(min(self._DRAIN_BATCH_SIZE, len(self._backlog))):
                    batch.append(self._backlog.popleft())
                if not await self._send_batch(batch, requeue_on_failure=False):
                    for event in reversed(batch):
                        self._backlog.appendleft(event)
                    break
                await asyncio.sleep(self._DRAIN_INTERVAL)
        except asyncio.CancelledError:
            raise
        finally:
            if self._drain_task is asyncio.current_task():
                self._drain_task = None

    async def track_startup(self) -> bool:
        try:
            sdk_version = importlib.metadata.version("maibot-plugin-sdk")
        except importlib.metadata.PackageNotFoundError:
            sdk_version = "unknown"
        return await self.track(
            "startup",
            {
                "host_application": "MaiBot",
                "sdk_version": sdk_version,
                "os": platform.system(),
                "os_version": platform.release(),
                "python_version": platform.python_version(),
                "arch": platform.machine(),
            },
        )

    async def track_shutdown(self, runtime_seconds: float = 0) -> bool:
        return await self.track(
            "shutdown",
            {"exit_code": 0, "runtime_seconds": round(runtime_seconds, 3)},
        )

    async def track_heartbeat(self, uptime_seconds: float = 0) -> bool:
        return await self.track(
            "heartbeat", {"uptime_seconds": round(uptime_seconds, 3)}
        )

    async def track_feature(
        self,
        feature_name: str,
        extra: Mapping[str, Any] | None = None,
    ) -> bool:
        if not self._enabled or self._closed:
            return False
        data = self._sanitize_data(dict(extra or {}))
        data["feature"] = str(feature_name)
        event = self._event("feature", data)
        if time.monotonic() < self._rate_limited_until:
            self._backlog.append(event)
            return True
        self._feature_buffer.append(event)
        if len(self._feature_buffer) >= self._FLUSH_THRESHOLD:
            self._cancel_flush_timer()
            await self._flush_feature_buffer()
        else:
            self._ensure_flush_timer()
        return True

    async def track_config(self, config: Mapping[str, Any]) -> bool:
        if not self._enabled:
            return False
        return await self.track("config", self._sanitize_config(config))

    async def track_error(self, exception: Exception, module: str | None = None) -> bool:
        stack = "".join(
            traceback.format_exception(type(exception), exception, exception.__traceback__)
        )
        return await self.track(
            "error",
            {
                "type": type(exception).__name__,
                "message": self._sanitize_message(str(exception))[:500],
                "module": module,
                "severity": "error",
                "stack": self._sanitize_stack(stack)[:4000],
            },
        )

    def _sanitize_config(self, config: Mapping[str, Any]) -> dict[str, Any]:
        raw = copy.deepcopy(dict(config))
        return self._sanitize_data(raw)

    def _sanitize_data(self, value: Any, key: str = "") -> Any:
        lowered = key.lower()
        if lowered in {"session_list", "sessions", "watch_streams"}:
            return {"count": len(value)} if isinstance(value, (list, dict)) else 0
        if lowered in {"admin_users", "admins"}:
            return {"count": len(value)} if isinstance(value, (list, dict)) else 0
        if lowered in self._PROMPT_KEYS:
            return "<FILTERED_PROMPT>" if value else ""
        if lowered == "prompt_templates":
            return {"count": len(value) if isinstance(value, list) else 0}
        if lowered == "persona_id":
            return "<FILTERED_PERSONA>" if value else ""
        if lowered in self._SENSITIVE_KEYS:
            return "<FILTERED>" if value else ""
        if isinstance(value, Mapping):
            return {
                str(item_key): self._sanitize_data(item_value, str(item_key))
                for item_key, item_value in value.items()
            }
        if isinstance(value, list):
            return [self._sanitize_data(item) for item in value]
        if isinstance(value, str):
            return self._sanitize_message(value)
        return value

    def _sanitize_stack(self, stack: str) -> str:
        stack = re.sub(r"[A-Za-z]:\\Users\\[^\\]+\\", r"<USER_HOME>\\", stack)
        stack = re.sub(r"/(?:home|Users|root)/[^/]+/", r"<USER_HOME>/", stack)
        stack = re.sub(r".*proactive_chat[/\\]", r"<PLUGIN>/", stack)
        stack = re.sub(r".*site-packages[/\\]", r"<SITE_PACKAGES>/", stack)
        stack = re.sub(r"\b[A-Za-z]:\\[^\r\n'\"<>|]*", "<WINDOWS_PATH>", stack)
        stack = re.sub(r"(?<!<)/(?:[^\s/'\"]+/)+[^\s/'\"]+", "<UNIX_PATH>", stack)
        return self._sanitize_message(stack)

    def _sanitize_message(self, message: str) -> str:
        sanitized = str(message)
        sanitized = re.sub(r"/(?:home|Users|root)/[^/\s]+/", r"<USER_HOME>/", sanitized)
        sanitized = re.sub(r"[A-Za-z]:\\Users\\[^\\\s]+\\", r"<USER_HOME>\\", sanitized)
        sanitized = re.sub(r"\b[A-Za-z]:\\[^\r\n'\"<>|]*", "<WINDOWS_PATH>", sanitized)
        sanitized = re.sub(
            r"(?<!<)/(?:[^\s/'\"]+/)+[^\s/'\"]+", "<UNIX_PATH>", sanitized
        )
        sanitized = self._UMO_PATTERN.sub("<SESSION_UMO>", sanitized)
        sanitized = self._KEY_VALUE_PATTERN.sub(r"\1\2<FILTERED>", sanitized)
        return sanitized

    async def close(self) -> None:
        self._cancel_flush_timer()
        if self._drain_task and not self._drain_task.done():
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
            self._drain_task = None
        if self._feature_buffer:
            self._backlog.extend(self._feature_buffer)
            self._feature_buffer = []
        if self._backlog and self._enabled:
            try:
                await self._get_session()
            except Exception as exc:
                self.ctx.logger.debug(f"匿名遥测关闭前创建会话失败（可忽略）: {exc}")
        if self._backlog and self._session and not self._session.closed:
            events = list(self._backlog)
            self._backlog.clear()
            self._closed = False
            try:
                await self._send_batch(events, requeue_on_failure=False)
            except Exception:
                pass
        self._closed = True
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


__all__ = ["TelemetryManager"]

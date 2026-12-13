"""主动消息插件运行时装配与跨 Hook 状态管理。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from maibot_sdk.context import PluginContext

from ..settings import PluginConfig

from .commands import CommandService
from .context import ContextService
from .engine import ProactiveEngine
from .llm import LLMService
from .notifications import NotificationCenter
from .prompt import PromptBuilder
from .scheduler import ProactiveScheduler
from .sender import SenderService
from .sessions import SessionManager
from .storage import OverrideStore, RuntimeToggleStore, SessionDataStore
from .streams import StreamResolver
from .telemetry import TelemetryManager
from .time_utils import format_timestamp, load_timezone
from .tts import TTSService
from .web_admin import WebAdminServer


class PluginRuntime:
    """持有一个插件实例的全部运行态；配置更新时整体销毁后重建。"""

    def __init__(
        self,
        ctx: PluginContext,
        config: PluginConfig,
        *,
        plugin_version: str,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.ctx = ctx
        self.config = config
        self.settings = config.to_legacy_dict()
        self.data_dir = Path(ctx.paths.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.plugin_version = plugin_version
        self.timezone = load_timezone(timezone_name)
        self.started_at = time.time()
        self._terminating = False
        self._stopped = False
        self._reload_requested = False
        self.sending_streams: set[str] = set()
        self._telemetry_task: asyncio.Task[None] | None = None
        self._session_refresh_task: asyncio.Task[None] | None = None

        self.data = SessionDataStore(self.data_dir / "session_data.json")
        self.overrides = OverrideStore(self.data_dir / "session_overrides.json")
        self.toggles = RuntimeToggleStore(self.data_dir / "runtime_toggles.json")
        self.streams = StreamResolver(ctx)
        self.sessions = SessionManager(
            ctx,
            config,
            self.streams,
            self.overrides,
            self.toggles,
        )
        self.context = ContextService(ctx, timezone_name=timezone_name)
        self.prompt = PromptBuilder(ctx, timezone_name=timezone_name)
        self.llm = LLMService(ctx)
        self.tts = TTSService(ctx)
        self.sender = SenderService(ctx, self.tts)
        self.scheduler = ProactiveScheduler(
            self.sessions,
            self.data,
            on_trigger=self._trigger,
            notify=self._notify,
            timezone_name=timezone_name,
        )
        self.engine = ProactiveEngine(
            ctx,
            self.sessions,
            self.data,
            self.context,
            self.prompt,
            self.llm,
            self.sender,
            self.scheduler,
            is_terminating=self.is_terminating,
            sending_callback=self._sending_callback,
            notify=self._notify,
        )
        self.commands = CommandService(
            ctx,
            self.sessions,
            self.engine,
            self.toggles,
            is_terminating=self.is_terminating,
            notify=self._notify,
            request_reload=self.request_reload,
            timezone_name=timezone_name,
        )
        self.notifications = NotificationCenter(
            ctx,
            self.data_dir,
            self.settings.get("notification_settings", {}),
            plugin_version=plugin_version,
            on_change=self._notification_changed,
        )
        self.telemetry = TelemetryManager(
            ctx,
            self.data_dir,
            self.settings,
            plugin_version=plugin_version,
        )
        self.web_admin = WebAdminServer(
            ctx,
            self,
            self.settings.get("web_admin", {}),
        )

    def is_terminating(self) -> bool:
        return self._terminating

    def _sending_callback(self, stream_id: str, sending: bool) -> None:
        if sending:
            self.sending_streams.add(stream_id)
        else:
            self.sending_streams.discard(stream_id)

    async def _notify(self, reason: str) -> None:
        # 业务通知只用于管理端观察；通知中心和遥测故障绝不能影响主流程。
        self.ctx.logger.debug(f"主动消息状态变化: {reason}")

    async def _trigger(self, stream_id: str, source: str) -> None:
        try:
            config = await self.sessions.get_session_config(stream_id)
            session_type = str((config or {}).get("_session_type") or "unknown")
            ok = await self.engine.run(stream_id, source)
            await self.telemetry.track_feature(
                "proactive_trigger",
                {"source": source, "session_type": session_type, "success": ok},
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.error(f"主动消息执行异常: {exc}")
            await self.telemetry.track_error(exc, module="runtime.trigger")

    async def _notification_changed(self) -> None:
        self.ctx.logger.debug("远端通知内容已更新")

    def request_reload(self) -> bool:
        """延迟一秒请求宿主重载本插件，不重启 MaiBot 进程。"""

        if self._reload_requested or self._stopped:
            return False
        self._reload_requested = True

        async def _reload_later() -> None:
            try:
                await asyncio.sleep(1.0)
                reloaded = await self.ctx.component.reload_plugin(self.ctx.plugin_id)
                if reloaded is False:
                    self.ctx.logger.error("MaiBot 拒绝重载主动消息插件。")
                    self._reload_requested = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._reload_requested = False
                self.ctx.logger.error(f"主动消息插件重载失败: {exc}")

        asyncio.create_task(_reload_later(), name="proactive-plugin-reload")
        return True

    async def start(self) -> None:
        """加载持久化状态、补建初始任务并启动辅助服务。"""

        await asyncio.gather(
            self.data.load(),
            self.overrides.load(),
            self.toggles.load(),
        )
        await self.scheduler.start()
        await self.web_admin.start()
        await self.notifications.start()
        self._session_refresh_task = asyncio.create_task(
            self._session_refresh_loop(),
            name="proactive-session-refresh",
        )
        if self.telemetry.enabled:
            self._telemetry_task = asyncio.create_task(
                self._telemetry_loop(), name="proactive-telemetry-loop"
            )
        self.ctx.logger.info(
            f"主动消息插件运行时就绪，已发现 {len(await self.sessions.known_stream_ids())} 个配置会话。"
        )

    async def refresh_configured_sessions(self) -> int:
        """重新发现聊天流，并为新出现的配置会话补建调度任务。"""

        return await self.scheduler.ensure_configured_sessions()

    async def _session_refresh_loop(self) -> None:
        """等待宿主适配器完成聊天流注册，并持续补建遗漏的调度任务。"""

        try:
            await asyncio.sleep(5.0)
            while not self._terminating:
                try:
                    scheduled = await self.refresh_configured_sessions()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.ctx.logger.debug(f"定时刷新配置会话失败（可稍后重试）: {exc}")
                else:
                    if scheduled:
                        self.ctx.logger.info(
                            f"自动发现聊天流后补建了 {scheduled} 个主动消息调度任务。"
                        )
                await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            raise

    async def _telemetry_loop(self) -> None:
        try:
            await self.telemetry.track_startup()
            await self.telemetry.track_config(self.settings)
            while not self._terminating:
                await asyncio.sleep(12 * 60 * 60)
                await self.telemetry.track_heartbeat(time.time() - self.started_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.debug(f"匿名遥测后台任务异常（可忽略）: {exc}")

    async def stop(self) -> None:
        """幂等停止所有任务、HTTP 会话和监听端口。"""

        if self._stopped:
            return
        self._stopped = True
        self._terminating = True
        if self._session_refresh_task is not None:
            self._session_refresh_task.cancel()
            await asyncio.gather(self._session_refresh_task, return_exceptions=True)
            self._session_refresh_task = None
        await self.scheduler.shutdown()
        if self._telemetry_task is not None:
            self._telemetry_task.cancel()
            await asyncio.gather(self._telemetry_task, return_exceptions=True)
            self._telemetry_task = None
        await self.notifications.stop()
        await self.web_admin.stop()
        try:
            await self.telemetry.track_shutdown(time.time() - self.started_at)
        finally:
            await self.telemetry.close()
        self.sending_streams.clear()

    async def handle_incoming(self, message: dict[str, Any]) -> None:
        stream = self.streams.remember_stream(message)
        if not stream:
            return
        stream_id = str(stream.get("stream_id") or "")
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            return
        message_info = message.get("message_info")
        message_info = message_info if isinstance(message_info, dict) else {}
        user_info = message_info.get("user_info")
        user_info = user_info if isinstance(user_info, dict) else {}
        sender_id = str(user_info.get("user_id") or "")
        sender_name = str(
            user_info.get("user_cardname")
            or user_info.get("user_nickname")
            or sender_id
        )
        await self.scheduler.on_incoming_message(
            stream_id,
            sender_id=sender_id,
            sender_name=sender_name,
            self_id=str(message.get("account_id") or ""),
        )
        await self.telemetry.track_feature(
            "incoming_message",
            {
                "session_type": config.get("_session_type"),
                "enabled": bool(config.get("enable", False)),
            },
        )

    async def handle_after_send(self, message: dict[str, Any]) -> None:
        stream_id = str(message.get("session_id") or "").strip()
        if not stream_id or stream_id in self.sending_streams:
            return
        stream = self.streams.normalize_stream(message)
        is_group = bool(stream and stream.get("is_group_session"))
        if not is_group:
            is_group = (await self.sessions.get_session_type(stream_id)) == "group"
        if not is_group:
            return
        await self.scheduler.on_bot_activity(stream_id)

    async def enriched_job_snapshot(self) -> list[dict[str, Any]]:
        """返回带有可读会话名称和中文时间文本的任务列表。"""
        jobs = self.scheduler.job_snapshot()
        name_cache: dict[str, str] = {}
        enriched: list[dict[str, Any]] = []
        for job in jobs:
            item = dict(job)
            stream_id = str(item.get("stream_id") or "")
            if stream_id:
                if stream_id not in name_cache:
                    name_cache[stream_id] = await self.sessions.get_display_name(stream_id)
                item["session_name"] = name_cache[stream_id]
            enriched.append(item)
        return enriched

    async def session_summaries(self) -> list[dict[str, Any]]:
        jobs = self.scheduler.job_snapshot()
        next_due: dict[str, float] = {}
        for job in jobs:
            stream_id = str(job.get("stream_id") or "")
            due = float(job.get("due_at", 0.0) or 0.0)
            if stream_id and (stream_id not in next_due or due < next_due[stream_id]):
                next_due[stream_id] = due

        rows: list[dict[str, Any]] = []
        for stream_id in await self.sessions.known_stream_ids():
            config = await self.sessions.get_session_config(stream_id)
            if not config:
                continue
            stream = await self.sessions.stream_metadata(stream_id) or {}
            data = await self.data.get(stream_id)
            rows.append(
                {
                    "stream_id": stream_id,
                    "name": await self.sessions.get_display_name(
                        stream_id, config, stream=stream
                    ),
                    "session_type": config.get("_session_type"),
                    "configured": bool(config.get("enable", False)),
                    "runtime_enabled": await self.sessions.toggles.is_enabled(stream_id),
                    "effective_enabled": bool(
                        config.get("enable", False)
                        and await self.sessions.toggles.is_enabled(stream_id)
                    ),
                    "has_override": bool(config.get("_has_override", False)),
                    "override_keys": list(config.get("_override_keys", []) or []),
                    "unanswered_count": int(data.get("unanswered_count", 0) or 0),
                    "next_due": next_due.get(stream_id),
                    "next_due_text": format_timestamp(
                        next_due.get(stream_id) or data.get("next_trigger_time"),
                        self.timezone,
                    )
                    or "未安排",
                    "next_trigger_time": data.get("next_trigger_time"),
                    "next_trigger_time_text": format_timestamp(
                        data.get("next_trigger_time"),
                        self.timezone,
                    )
                    or "未安排",
                    "last_message_time": data.get("last_message_time"),
                    "last_bot_message_time": data.get("last_bot_message_time"),
                    "last_sent_source": data.get("last_sent_source"),
                    "group_idle_minutes": config.get("group_idle_trigger_minutes")
                    if config.get("_session_type") == "group"
                    else None,
                    "platform": stream.get("platform"),
                }
            )
        rows.sort(key=lambda row: (str(row.get("session_type")), str(row.get("name"))))
        return rows

    async def _session_layers(
        self,
        identifier: str,
    ) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
        """读取会话的 canonical ID、基础配置、覆写与最终生效配置。"""

        original = str(identifier or "").strip()
        if not original:
            raise ValueError("缺少聊天流 ID")
        stream_id = await self.sessions.resolve_stream_id(original)
        stream = await self.sessions.stream_metadata(stream_id)
        base = await self.sessions.get_base_config(stream_id, stream=stream)
        if base is None and original != stream_id:
            # 极少数宿主在刷新聊天流前只能按旧 UMO 匹配配置，保留兼容路径。
            base = await self.sessions.get_base_config(original)
        if base is None:
            raise ValueError("该会话未命中私聊或群聊主动消息配置")
        override = await self.overrides.get(stream_id)
        effective = await self.sessions.get_session_config(stream_id)
        if effective is None and original != stream_id:
            effective = await self.sessions.get_session_config(original)
        if effective is None:
            raise ValueError("无法读取该会话的生效配置")
        return stream_id, base, override, effective

    async def session_config_detail(self, identifier: str) -> dict[str, Any]:
        """返回单个会话的 base/override/effective 三层配置。"""

        stream_id, base, override, effective = await self._session_layers(identifier)
        stream = await self.sessions.stream_metadata(stream_id) or {}
        data = await self.data.get(stream_id)
        jobs = [
            job
            for job in await self.enriched_job_snapshot()
            if str(job.get("stream_id") or "") == stream_id
        ]
        return {
            "session": stream_id,
            "session_name": await self.sessions.get_display_name(
                stream_id,
                effective,
                stream=stream,
            ),
            "session_type": effective.get("_session_type"),
            "stream": stream,
            "base": base,
            "override": override,
            "effective": effective,
            "runtime_enabled": await self.sessions.toggles.is_enabled(stream_id),
            "unanswered_count": int(data.get("unanswered_count", 0) or 0),
            "jobs": jobs,
        }

    async def _reschedule_after_config_change(self, stream_id: str) -> None:
        """配置改变后取消旧任务，并按新配置重建任务。"""

        self.scheduler.cancel_stream(stream_id)
        config = await self.sessions.get_session_config(stream_id)
        if not config or not config.get("enable", False):
            await self.data.remove_fields(stream_id, "next_trigger_time")
            return
        if not await self.sessions.toggles.is_enabled(stream_id):
            return
        if config.get("_session_type") == "group":
            await self.scheduler.schedule_group_silence(stream_id, fresh=True)
            return
        await self.scheduler.schedule_next(stream_id, source="session_config")
        await self.scheduler.schedule_auto_trigger(stream_id, reset_baseline=True)

    async def save_session_config(
        self,
        identifier: str,
        override: dict[str, Any],
    ) -> dict[str, Any]:
        """保存会话级覆写；传入空对象等同于恢复全局配置。"""

        if not isinstance(override, dict):
            raise ValueError("会话覆写必须是 JSON 对象")
        stream_id, _base, _old_override, _effective = await self._session_layers(identifier)
        unknown = sorted(set(override) - self.overrides.ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"不支持覆盖这些配置项：{', '.join(unknown)}")
        await self.overrides.set(stream_id, override)
        if not self.overrides.store.last_write_ok:
            raise RuntimeError("会话覆写已应用到内存，但写入磁盘失败")
        await self._reschedule_after_config_change(stream_id)
        return await self.session_config_detail(stream_id)

    async def reset_session_config(self, identifier: str) -> dict[str, Any]:
        """删除会话级覆写并恢复全局配置。"""

        stream_id, _base, _override, _effective = await self._session_layers(identifier)
        await self.overrides.delete(stream_id)
        if not self.overrides.store.last_write_ok:
            raise RuntimeError("会话覆写已从内存移除，但写入磁盘失败")
        await self._reschedule_after_config_change(stream_id)
        return await self.session_config_detail(stream_id)

    async def reschedule_session(self, identifier: str) -> dict[str, Any]:
        """按当前有效配置重新开始该会话的计时器。"""

        stream_id, _base, _override, _effective = await self._session_layers(identifier)
        await self._reschedule_after_config_change(stream_id)
        return {
            "ok": True,
            "session": stream_id,
            "jobs": [
                job
                for job in await self.enriched_job_snapshot()
                if str(job.get("stream_id") or "") == stream_id
            ],
            "message": "已按当前配置重新开始计时",
        }

    async def cancel_session_job(self, identifier: str) -> dict[str, Any]:
        """取消会话的等待任务，并清除持久化的下次触发时间。"""

        stream_id = await self.sessions.resolve_stream_id(identifier)
        if not stream_id:
            raise ValueError("缺少聊天流 ID")
        removed = self.scheduler.has_job(stream_id, "proactive") or self.scheduler.has_job(
            stream_id, "group"
        ) or self.scheduler.has_job(stream_id, "auto")
        self.scheduler.cancel_stream(stream_id)
        await self.data.remove_fields(stream_id, "next_trigger_time")
        return {"ok": True, "session": stream_id, "removed": removed}

    async def overview(self) -> dict[str, Any]:
        sessions = await self.session_summaries()
        jobs = self.scheduler.job_snapshot()
        notices = await self.notifications.get_payload()
        meta = notices.get("meta", {})
        toggles = await self.toggles.snapshot()
        host = str(self.settings.get("web_admin", {}).get("host") or "127.0.0.1")
        admin_endpoint = (
            f"http://{host}:{self.web_admin.port}" if self.web_admin.is_running else "未启用"
        )
        return {
            "running": not self.is_terminating(),
            "global_enabled": bool(toggles.get("global", True)),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "session_count": len(sessions),
            "job_count": len(jobs),
            "unread_notifications": int(meta.get("unread", 0) or 0),
            "telemetry_enabled": self.telemetry.enabled,
            "notifications_enabled": self.notifications.is_enabled(),
            "admin_endpoint": admin_endpoint,
            "next_due": jobs[0].get("due_at") if jobs else None,
            "next_due_text": jobs[0].get("due_at_text") if jobs else "暂无",
            "current_time": datetime.now(self.timezone).strftime("%Y-%m-%d %H:%M:%S"),
        }

    async def set_session_switch(self, stream_id: str, enabled: bool) -> None:
        await self.toggles.set_session(stream_id, enabled)
        if not enabled:
            self.scheduler.cancel_stream(stream_id)
            return
        config = await self.sessions.get_session_config(stream_id)
        if not config or not config.get("enable", False):
            return
        if config.get("_session_type") == "group":
            await self.scheduler.schedule_group_silence(stream_id, fresh=True)
        else:
            await self.scheduler.schedule_next(stream_id, source="manual_toggle")
            await self.scheduler.schedule_auto_trigger(stream_id, reset_baseline=True)

    async def set_global_switch(self, enabled: bool) -> None:
        await self.toggles.set_global(enabled)
        if enabled:
            await self.scheduler.ensure_configured_sessions()
        else:
            self.scheduler.cancel_waiting()


__all__ = ["PluginRuntime"]

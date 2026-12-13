"""用户指令的中文交互层。"""

from __future__ import annotations

import asyncio
from typing import Any

from maibot_sdk.context import PluginContext

from .engine import ProactiveEngine
from .sessions import SessionManager
from .storage import RuntimeToggleStore
from .time_utils import format_timestamp, load_timezone


class CommandService:
    """实现 /主动消息 系列管理指令。"""

    def __init__(
        self,
        ctx: PluginContext,
        sessions: SessionManager,
        engine: ProactiveEngine,
        toggles: RuntimeToggleStore,
        *,
        is_terminating,
        notify=None,
        request_reload=None,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.ctx = ctx
        self.sessions = sessions
        self.engine = engine
        self.toggles = toggles
        self.is_terminating = is_terminating
        self.notify = notify
        self.request_reload = request_reload
        self.timezone = load_timezone(timezone_name)

    def is_admin(self, kwargs: dict[str, Any]) -> bool:
        if bool(kwargs.get("is_local_operator")):
            return True
        user_id = str(kwargs.get("user_id") or "")
        try:
            admins = [str(item).strip() for item in self.sessions.settings.管理员设置.插件管理员]
        except Exception:
            admins = []
        return bool(user_id and user_id in admins)

    async def _reply(
        self,
        kwargs: dict[str, Any],
        text: str,
    ) -> tuple[bool, None, bool]:
        stream_id = str(kwargs.get("stream_id") or "")
        if stream_id:
            try:
                await self.ctx.send.text(text, stream_id)
            except Exception:
                pass
        # 已经主动发送，返回空文本，避免宿主把同一内容再回复一次。
        return True, None, True

    async def _resolve_scope(self, kwargs: dict[str, Any], scope: str) -> tuple[str, list[str]]:
        stream_id = str(kwargs.get("stream_id") or "")
        value = str(scope or "").strip()
        if not value or value in {"当前会话", "当前", "本会话", "current"}:
            return "current", [stream_id] if stream_id else []
        if value in {"全局", "全部", "all"}:
            return "global", await self.sessions.known_stream_ids()
        stream = await self.sessions.streams.resolve(value, create_missing=False)
        if stream:
            return "stream", [str(stream.get("stream_id"))]
        # 兼容直接传入真实 stream_id 但当前未进入缓存的情况。
        if value in (await self.sessions.known_stream_ids()):
            return "stream", [value]
        return "unknown", []

    async def _format_status(self, stream_id: str) -> str:
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            return f"会话 {stream_id} 未命中主动消息配置。"
        data = await self.engine.data.get(stream_id)
        name = await self.sessions.get_display_name(stream_id, config)
        category = self.sessions.config_category(config)
        enabled = await self.sessions.toggles.is_enabled(stream_id)
        next_time = data.get("next_trigger_time")
        active_jobs = [
            job
            for job in self.engine.scheduler.job_snapshot()
            if str(job.get("stream_id") or "") == stream_id
        ]
        if active_jobs:
            earliest = active_jobs[0]
            next_text = (
                f"{earliest.get('due_at_text') or format_timestamp(earliest.get('due_at'), self.timezone)}"
                f"（{earliest.get('kind_label') or earliest.get('kind')}）"
            )
        elif isinstance(next_time, (int, float)) and next_time > 0:
            next_text = format_timestamp(next_time, self.timezone) or "未安排"
        else:
            next_text = "未安排"
        category_label = "群聊" if category == "group" else ("私聊" if category == "private" else category)
        return (
            f"【{name}】{category_label}，运行时{'开启' if enabled else '关闭'}\n"
            f"主动消息配置：{'启用' if config.get('enable') else '停用'}\n"
            f"未回复次数：{int(data.get('unanswered_count', 0) or 0)}\n"
            f"下次计划：{next_text}"
        )

    async def handle_help(self, **kwargs: Any) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限使用主动消息管理指令。")
        text = (
            "主动消息插件指令：\n"
            "/主动消息状态 [当前会话|全局|会话ID] — 查看状态\n"
            "/主动消息发送 [当前会话|全局|会话ID] — 立即生成一条主动消息\n"
            "/主动消息开关 [当前会话|全局|会话ID] [开|关] — 修改运行时开关\n"
            "/主动消息重载 — 重载本插件\n"
            "/主动消息重启 — 等同于重载本插件（不会重启 MaiBot 进程）"
        )
        return await self._reply(kwargs, text)

    async def handle_status(self, scope: str = "", **kwargs: Any) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限查看主动消息状态。")
        kind, streams = await self._resolve_scope(kwargs, scope)
        if kind == "unknown" or not streams:
            return await self._reply(kwargs, "没有找到目标会话，请检查聊天流 ID 或配置列表。")
        if kind == "global":
            toggle_state = await self.toggles.snapshot()
            global_on = bool(toggle_state.get("global", True))
            parts = [f"主动消息运行状态（全局开关：{'开启' if global_on else '关闭'}，共 {len(streams)} 个会话）："]
            for stream_id in streams[:30]:
                config = await self.sessions.get_session_config(stream_id)
                if not config:
                    continue
                data = await self.engine.data.get(stream_id)
                enabled = await self.sessions.toggles.is_enabled(stream_id)
                name = await self.sessions.get_display_name(stream_id, config)
                parts.append(
                    f"- {name}: {'开启' if enabled else '关闭'}，"
                    f"未回复 {int(data.get('unanswered_count', 0) or 0)} 次"
                )
            if len(streams) > 30:
                parts.append(f"... 其余 {len(streams) - 30} 个会话请在管理端查看。")
            if len(parts) == 1:
                parts.append("当前没有可用于主动消息的会话。")
            return await self._reply(kwargs, "\n".join(parts))
        text = "\n\n".join([await self._format_status(stream_id) for stream_id in streams])
        return await self._reply(kwargs, text)

    async def handle_send(self, scope: str = "", **kwargs: Any) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限发送主动消息。")
        kind, streams = await self._resolve_scope(kwargs, scope)
        if kind == "unknown" or not streams:
            return await self._reply(kwargs, "没有找到目标会话。")
        results: list[str] = []
        for stream_id in streams:
            config = await self.sessions.get_session_config(stream_id)
            if not config:
                results.append(f"{stream_id}: 未配置")
                continue
            ok, reason = await self.engine.manual_trigger_detail(stream_id)
            name = await self.sessions.get_display_name(stream_id, config)
            results.append(f"{name}: {'已发送' if ok else reason}")
        return await self._reply(kwargs, "\n".join(results))

    async def handle_toggle(
        self,
        scope: str = "",
        switch: str = "",
        **kwargs: Any,
    ) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限修改主动消息开关。")
        kind, streams = await self._resolve_scope(kwargs, scope)
        value = str(switch or "").strip().lower()
        desired: bool | None = None
        if value in {"开", "开启", "on", "1", "true", "启用"}:
            desired = True
        elif value in {"关", "关闭", "off", "0", "false", "停用"}:
            desired = False
        if kind == "global":
            if desired is None:
                return await self._reply(kwargs, "请使用：/主动消息开关 全局 开 或 关")
            await self.toggles.set_global(desired)
            if not desired:
                self.engine.scheduler.cancel_waiting()
            else:
                await self.engine.scheduler.ensure_configured_sessions()
            return await self._reply(kwargs, f"全局主动消息已{'开启' if desired else '关闭'}。")
        if kind == "unknown" or not streams:
            return await self._reply(kwargs, "没有找到目标会话。")
        results: list[str] = []
        for stream_id in streams:
            current = await self.toggles.is_enabled(stream_id)
            target = (not current) if desired is None else desired
            await self.toggles.set_session(stream_id, target)
            name = await self.sessions.get_display_name(stream_id)
            if target:
                config = await self.sessions.get_session_config(stream_id)
                if config:
                    if config.get("_session_type") == "group":
                        await self.engine.scheduler.schedule_group_silence(stream_id, fresh=True)
                    else:
                        await self.engine.scheduler.schedule_next(stream_id, source="manual_toggle")
                        await self.engine.scheduler.schedule_auto_trigger(stream_id, reset_baseline=True)
            else:
                self.engine.scheduler.cancel_stream(stream_id)
            results.append(f"{name}: {'开启' if target else '关闭'}")
        return await self._reply(kwargs, "\n".join(results))

    async def handle_reload(self, **kwargs: Any) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限重载主动消息插件。")
        if self.request_reload is not None:
            requested = bool(self.request_reload())
            text = "主动消息插件正在重载。" if requested else "主动消息插件已在重载中。"
            await self._reply(kwargs, text)
            return True, None, True

        text = "主动消息插件正在重载。"
        await self._reply(kwargs, text)

        async def _reload_later() -> None:
            await asyncio.sleep(1.0)
            try:
                await self.ctx.component.reload_plugin(self.ctx.plugin_id)
            except Exception as exc:
                self.ctx.logger.error(f"主动消息插件重载失败: {exc}")

        asyncio.create_task(_reload_later())
        return True, None, True

    async def handle_restart_alias(self, **kwargs: Any) -> tuple[bool, str, bool]:
        if not self.is_admin(kwargs):
            return await self._reply(kwargs, "你没有权限执行此指令。")
        return await self.handle_reload(**kwargs)


__all__ = ["CommandService"]

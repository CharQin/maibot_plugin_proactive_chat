"""主动消息完整生成流程与门禁复核。"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from maibot_sdk.context import PluginContext

from .context import ContextService
from .llm import LLMService
from .prompt import PromptBuilder
from .scheduler import ProactiveScheduler
from .sender import SenderService
from .sessions import SessionManager
from .storage import SessionDataStore


class ProactiveEngine:
    """执行一次从上下文读取到发送完成的主动消息任务。"""

    def __init__(
        self,
        ctx: PluginContext,
        sessions: SessionManager,
        data: SessionDataStore,
        context: ContextService,
        prompt: PromptBuilder,
        llm: LLMService,
        sender: SenderService,
        scheduler: ProactiveScheduler,
        *,
        is_terminating: Callable[[], bool],
        sending_callback: Callable[[str, bool], None],
        notify: Callable[[str], Any] | None = None,
    ) -> None:
        self.ctx = ctx
        self.sessions = sessions
        self.data = data
        self.context = context
        self.prompt = prompt
        self.llm = llm
        self.sender = sender
        self.scheduler = scheduler
        self.is_terminating = is_terminating
        self.sending_callback = sending_callback
        self.notify = notify
        self._locks: dict[str, asyncio.Lock] = {}
        self.last_reasons: dict[str, str] = {}

    def _lock(self, stream_id: str) -> asyncio.Lock:
        return self._locks.setdefault(stream_id, asyncio.Lock())

    async def _notify(self, reason: str) -> None:
        if self.notify:
            try:
                result = self.notify(reason)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                pass

    async def _reschedule_after_block(
        self,
        stream_id: str,
        config: dict[str, Any],
        source: str,
    ) -> None:
        """按会话类型重新安排：群聊继续等待沉默，私聊恢复随机计划。"""

        if config.get("_session_type") == "group":
            await self.scheduler.schedule_group_silence(stream_id, fresh=True)
        else:
            await self.scheduler.schedule_next(stream_id, source=source)

    async def _resolve_delivery_stream_id(self, stream_id: str) -> str:
        """若传入的是手工目标表达式（如 qq:10001:private），先向宿主解析或打开真实聊天流 ID。"""
        parsed = self.sessions.streams.parse_identifier(stream_id)
        if parsed is None:
            return stream_id
        stream = await self.sessions.streams.resolve(stream_id, create_missing=True)
        if stream and stream.get("stream_id"):
            return str(stream["stream_id"])
        return stream_id

    async def run(
        self,
        stream_id: str,
        source: str = "schedule",
        *,
        bypass_gate: bool = False,
    ) -> bool:
        if self.is_terminating():
            self.last_reasons[stream_id] = "插件正在停止"
            return False
        target_stream_id = await self._resolve_delivery_stream_id(stream_id)
        config = await self.sessions.get_session_config(target_stream_id)
        if not config and target_stream_id != stream_id:
            config = await self.sessions.get_session_config(stream_id)
        if not config:
            self.ctx.logger.debug(f"跳过未命中配置的聊天流: {stream_id}")
            self.last_reasons[stream_id] = "该会话未命中主动消息配置"
            return False
        session_data = await self.data.get(target_stream_id)
        config["_self_id"] = str(session_data.get("self_id") or "")

        if not bypass_gate:
            allowed, reason = await self.scheduler.gate(target_stream_id, config)
            if not allowed:
                self.ctx.logger.info(f"主动消息被门禁拦截（{target_stream_id}）：{reason}")
                self.last_reasons[stream_id] = reason
                self.last_reasons[target_stream_id] = reason
                if "免打扰" in reason:
                    await self.scheduler.schedule_after_quiet_hours(target_stream_id, config)
                await self._notify("gate_blocked")
                return False

        async with self._lock(target_stream_id):
            session_data = await self.data.get(target_stream_id)
            start_message_time = float(session_data.get("last_message_time", 0.0) or 0.0)
            start_unanswered = int(session_data.get("unanswered_count", 0) or 0)
            bot_name, bot_aliases = await self.prompt.resolve_bot_identity()
            bot_names = [name for name in (bot_name, *bot_aliases) if name]
            peer_name = await self.sessions.get_display_name(target_stream_id, config)

            context = await self.context.build_context(
                target_stream_id,
                config,
                unanswered_count=start_unanswered,
                bot_names=bot_names,
            )
            built = await self.prompt.build(
                config,
                context,
                unanswered_count=start_unanswered,
                peer_name=peer_name,
            )
            self.ctx.logger.info(
                f"开始生成主动消息（{target_stream_id}，来源：{source}，上下文模式：{context.get('mode')}）"
            )
            text = await self.llm.generate_text(built["messages"])

            current = await self.data.get(target_stream_id)
            current_message_time = float(current.get("last_message_time", 0.0) or 0.0)
            current_unanswered = int(current.get("unanswered_count", 0) or 0)
            if (
                not bypass_gate
                and (current_message_time > start_message_time or current_unanswered < start_unanswered)
            ):
                self.ctx.logger.info("检测到生成期间收到新消息，丢弃本次主动消息并等待重新排期。")
                self.last_reasons[target_stream_id] = "生成期间收到新消息，已取消本次发送"
                await self._notify("review_discarded")
                return False
            if self.is_terminating():
                self.last_reasons[target_stream_id] = "插件正在停止"
                await self._notify("terminating_discarded")
                return False
            if not text:
                self.ctx.logger.warning("主动消息正文为空，重新安排下一次任务。")
                self.last_reasons[stream_id] = "模型未生成有效文本（请检查 MaiBot 模型配置与日志）"
                self.last_reasons[target_stream_id] = self.last_reasons[stream_id]
                await self._reschedule_after_block(target_stream_id, config, "empty_response")
                await self._notify("empty_response")
                return False

            self.sending_callback(target_stream_id, True)
            try:
                sent, segment_count = await self.sender.send(
                    target_stream_id,
                    text,
                    config,
                    terminating=self.is_terminating,
                )
            finally:
                self.sending_callback(target_stream_id, False)
            if not sent:
                self.ctx.logger.warning("主动消息发送失败，重新安排下一次任务。")
                self.last_reasons[stream_id] = "消息投递失败（请检查适配器连接与日志）"
                self.last_reasons[target_stream_id] = self.last_reasons[stream_id]
                await self._reschedule_after_block(target_stream_id, config, "send_failed")
                await self._notify("send_failed")
                return False

            now = time.time()
            new_count = start_unanswered + 1
            baseline = float(session_data.get("auto_trigger_baseline", 0.0) or 0.0)
            # 主动发送成功后取消同一静默窗口内残留的自动触发任务，避免短时间内连发两条。
            self.scheduler.cancel_kind(target_stream_id, "auto")
            await self.data.patch(
                target_stream_id,
                unanswered_count=new_count,
                last_bot_message_time=now,
                last_sent_source=source,
                last_sent_segment_count=segment_count,
                next_trigger_time=None,
                auto_trigger_completed_baseline=max(baseline, now),
            )
            self.last_reasons[stream_id] = ""
            self.last_reasons[target_stream_id] = ""
            self.ctx.logger.info(f"主动消息发送成功（{target_stream_id}，共 {segment_count} 段）。")
            if config.get("_session_type") == "group":
                await self.scheduler.on_bot_activity(target_stream_id)
            else:
                updated_data = await self.data.get(target_stream_id)
                if self.scheduler._is_paused_by_unanswered_limit(config, updated_data):
                    self.scheduler.cancel_stream(target_stream_id)
                else:
                    await self.scheduler.schedule_next(target_stream_id, source="after_send")
            await self._notify("sent")
            return True

    async def manual_trigger_detail(self, stream_id: str) -> tuple[bool, str]:
        """管理员手动触发：绕过免打扰与连续未回复限制，并返回清晰结果说明。"""
        target_stream_id = await self._resolve_delivery_stream_id(stream_id)
        config = await self.sessions.get_session_config(target_stream_id)
        if not config and target_stream_id != stream_id:
            config = await self.sessions.get_session_config(stream_id)
        if not config:
            reason = "该会话未命中私聊或群聊主动消息配置"
            self.last_reasons[stream_id] = reason
            return False, reason
        self.scheduler.cancel_stream(target_stream_id)
        ok = await self.run(target_stream_id, source="manual", bypass_gate=True)
        if ok:
            return True, "主动消息已发送"
        reason = self.last_reasons.get(target_stream_id) or self.last_reasons.get(stream_id) or "发送失败"
        return False, reason

    async def manual_trigger(self, stream_id: str) -> bool:
        ok, _reason = await self.manual_trigger_detail(stream_id)
        return ok

    async def status(self, stream_id: str) -> dict[str, Any]:
        config = await self.sessions.get_session_config(stream_id)
        data = await self.data.get(stream_id)
        stream = await self.sessions.stream_metadata(stream_id)
        return {
            "stream_id": stream_id,
            "stream": stream or {},
            "config": config or {},
            "data": data,
            "enabled": bool(config and config.get("enable", False)),
        }


__all__ = ["ProactiveEngine"]

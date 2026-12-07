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

    async def run(self, stream_id: str, source: str = "schedule") -> bool:
        if self.is_terminating():
            return False
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            self.ctx.logger.debug(f"跳过未命中配置的聊天流: {stream_id}")
            return False
        session_data = await self.data.get(stream_id)
        config["_self_id"] = str(session_data.get("self_id") or "")
        allowed, reason = await self.scheduler.gate(stream_id, config)
        if not allowed:
            self.ctx.logger.info(f"主动消息被门禁拦截（{stream_id}）：{reason}")
            if "免打扰" in reason:
                await self._reschedule_after_block(stream_id, config, "quiet_reschedule")
            await self._notify("gate_blocked")
            return False

        async with self._lock(stream_id):
            session_data = await self.data.get(stream_id)
            start_message_time = float(session_data.get("last_message_time", 0.0) or 0.0)
            start_unanswered = int(session_data.get("unanswered_count", 0) or 0)
            context = await self.context.build_context(
                stream_id,
                config,
                unanswered_count=start_unanswered,
            )
            built = await self.prompt.build(
                config,
                context,
                unanswered_count=start_unanswered,
            )
            self.ctx.logger.info(
                f"开始生成主动消息（{stream_id}，来源：{source}，上下文模式：{context.get('mode')}）"
            )
            text = await self.llm.generate_text(built["messages"])

            current = await self.data.get(stream_id)
            current_message_time = float(current.get("last_message_time", 0.0) or 0.0)
            current_unanswered = int(current.get("unanswered_count", 0) or 0)
            if current_message_time > start_message_time or current_unanswered < start_unanswered:
                self.ctx.logger.info("检测到生成期间收到新消息，丢弃本次主动消息并等待重新排期。")
                await self._notify("review_discarded")
                return False
            if self.is_terminating():
                await self._notify("terminating_discarded")
                return False
            if not text:
                self.ctx.logger.warning("主动消息正文为空，重新安排下一次任务。")
                await self._reschedule_after_block(stream_id, config, "empty_response")
                await self._notify("empty_response")
                return False

            self.sending_callback(stream_id, True)
            try:
                sent, segment_count = await self.sender.send(
                    stream_id,
                    text,
                    config,
                    terminating=self.is_terminating,
                )
            finally:
                self.sending_callback(stream_id, False)
            if not sent:
                self.ctx.logger.warning("主动消息发送失败，重新安排下一次任务。")
                await self._reschedule_after_block(stream_id, config, "send_failed")
                await self._notify("send_failed")
                return False

            new_count = start_unanswered + 1
            await self.data.patch(
                stream_id,
                unanswered_count=new_count,
                last_bot_message_time=time.time(),
                last_sent_source=source,
                last_sent_segment_count=segment_count,
                next_trigger_time=None,
            )
            self.ctx.logger.info(f"主动消息发送成功（{stream_id}，共 {segment_count} 段）。")
            if config.get("_session_type") == "group":
                await self.scheduler.on_bot_activity(stream_id)
            else:
                await self.scheduler.schedule_next(stream_id, source="after_send")
            await self._notify("sent")
            return True

    async def manual_trigger(self, stream_id: str) -> bool:
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            return False
        self.scheduler.cancel_stream(stream_id)
        return await self.run(stream_id, source="manual")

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

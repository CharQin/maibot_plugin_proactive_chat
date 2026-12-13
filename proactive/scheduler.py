"""主动消息调度器。

使用 asyncio 任务替代 AstrBot 的 APScheduler 依赖；所有持久化时间字段
仍使用 Unix 时间戳，因此重启后可以直接恢复下一次任务。
"""

from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime
from typing import Any, Awaitable, Callable

from .sessions import SessionManager
from .storage import SessionDataStore
from .time_utils import (
    format_timestamp,
    is_quiet_time,
    load_timezone,
    seconds_until_quiet_ends,
)

_JOB_KIND_LABELS = {
    "proactive": "随机主动消息",
    "group": "群聊沉默破冰",
    "auto": "自动触发",
}


class ProactiveScheduler:
    """管理每个聊天流的主动消息、群沉默与自动触发任务。"""

    def __init__(
        self,
        sessions: SessionManager,
        data_store: SessionDataStore,
        *,
        on_trigger: Callable[[str, str], Awaitable[None]],
        notify: Callable[[str], Awaitable[None]] | None = None,
        timezone_name: str = "Asia/Shanghai",
    ) -> None:
        self.sessions = sessions
        self.data = data_store
        self.on_trigger = on_trigger
        self.notify = notify
        self.timezone = load_timezone(timezone_name)
        self._jobs: dict[str, asyncio.Task[Any]] = {}
        self._group_jobs: dict[str, asyncio.Task[Any]] = {}
        self._auto_jobs: dict[str, asyncio.Task[Any]] = {}
        self._generations: dict[str, int] = {}
        self._job_meta: dict[tuple[str, str], dict[str, Any]] = {}
        self._running: set[str] = set()
        self._closed = False

    async def _notify(self, reason: str) -> None:
        if self.notify:
            try:
                await self.notify(reason)
            except Exception:
                pass

    def _next_generation(self, key: str) -> int:
        value = self._generations.get(key, 0) + 1
        self._generations[key] = value
        return value

    def _cancel_task(self, tasks: dict[str, asyncio.Task[Any]], stream_id: str) -> None:
        task = tasks.pop(str(stream_id), None)
        if task and not task.done():
            task.cancel()

    def cancel_kind(self, stream_id: str, kind: str) -> None:
        key = str(stream_id)
        mapping = {
            "proactive": self._jobs,
            "group": self._group_jobs,
            "auto": self._auto_jobs,
        }.get(kind)
        if mapping is not None:
            self._cancel_task(mapping, key)
        self._job_meta.pop((kind, key), None)

    def cancel_stream(self, stream_id: str) -> None:
        key = str(stream_id)
        self._cancel_task(self._jobs, key)
        self._cancel_task(self._group_jobs, key)
        self._cancel_task(self._auto_jobs, key)
        for kind in ("proactive", "group", "auto"):
            self._job_meta.pop((kind, key), None)

    def cancel_waiting(self) -> None:
        """取消全部等待任务，但保持调度器可继续接收新任务。"""

        for mapping in (self._jobs, self._group_jobs, self._auto_jobs):
            for task in list(mapping.values()):
                if not task.done():
                    task.cancel()
            mapping.clear()
        self._job_meta.clear()

    def cancel_all(self) -> None:
        self._closed = True
        self.cancel_waiting()

    async def shutdown(self) -> None:
        """取消并等待所有调度任务退出。"""

        tasks = [
            task
            for mapping in (self._jobs, self._group_jobs, self._auto_jobs)
            for task in mapping.values()
            if task and not task.done()
        ]
        self.cancel_all()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _is_paused_by_unanswered_limit(
        config: dict[str, Any],
        data: dict[str, Any],
    ) -> bool:
        schedule = config.get("schedule_settings", {})
        if not isinstance(schedule, dict):
            schedule = {}
        try:
            max_unanswered = int(schedule.get("max_unanswered_times", 4))
        except (TypeError, ValueError):
            max_unanswered = 4
        if max_unanswered <= 0:
            return False
        unanswered = int(data.get("unanswered_count", 0) or 0)
        return unanswered >= max_unanswered

    async def _sleep_then(
        self,
        stream_id: str,
        delay: float,
        kind: str,
        generation: int,
    ) -> None:
        try:
            await asyncio.sleep(max(0.0, delay))
        except asyncio.CancelledError:
            return
        if self._closed or self._generations.get(f"{kind}:{stream_id}") != generation:
            return
        mapping = {"proactive": self._jobs, "group": self._group_jobs, "auto": self._auto_jobs}[kind]
        if mapping.get(stream_id) is not asyncio.current_task():
            return
        mapping.pop(stream_id, None)
        self._job_meta.pop((kind, stream_id), None)
        if kind == "auto":
            await self._run_auto_trigger(stream_id, generation)
        elif kind == "group":
            await self._run_group_silence(stream_id, generation)
        else:
            await self._run_proactive(stream_id)

    def _spawn(self, stream_id: str, delay: float, kind: str) -> None:
        mapping = {"proactive": self._jobs, "group": self._group_jobs, "auto": self._auto_jobs}[kind]
        self._cancel_task(mapping, stream_id)
        self._job_meta.pop((kind, stream_id), None)
        generation = self._next_generation(f"{kind}:{stream_id}")
        scheduled_at = time.time()
        due_at = scheduled_at + max(0.0, delay)
        self._job_meta[(kind, stream_id)] = {
            "stream_id": stream_id,
            "kind": kind,
            "kind_label": _JOB_KIND_LABELS.get(kind, kind),
            "scheduled_at": scheduled_at,
            "scheduled_at_text": format_timestamp(scheduled_at, self.timezone),
            "due_at": due_at,
            "due_at_text": format_timestamp(due_at, self.timezone),
            "delay_seconds": max(0.0, delay),
        }
        mapping[stream_id] = asyncio.create_task(self._sleep_then(stream_id, delay, kind, generation))

    async def _invoke_trigger(self, stream_id: str, source: str) -> None:
        if self._closed or stream_id in self._running:
            return
        self._running.add(stream_id)
        try:
            await self.on_trigger(stream_id, source)
        except Exception as exc:
            self.sessions.ctx.logger.error(f"主动消息触发任务异常（{source}）: {exc}")
            await self._notify("trigger_error")
        finally:
            self._running.discard(stream_id)

    async def _run_proactive(self, stream_id: str, source: str = "schedule") -> None:
        await self._invoke_trigger(stream_id, source)

    async def _run_group_silence(self, stream_id: str, generation: int) -> None:
        if self._generations.get(f"group:{stream_id}") != generation:
            return
        config = await self.sessions.get_session_config(stream_id)
        if not config or not config.get("enable", False) or not await self.sessions.toggles.is_enabled(stream_id):
            return
        await self._invoke_trigger(stream_id, "group_silence")
        await self._notify("group_silence_finished")

    async def _run_auto_trigger(self, stream_id: str, generation: int) -> None:
        if self._generations.get(f"auto:{stream_id}") != generation:
            return
        config = await self.sessions.get_session_config(stream_id)
        if not config or not config.get("enable", False) or not await self.sessions.toggles.is_enabled(stream_id):
            return
        auto = config.get("auto_trigger_settings", {})
        if not isinstance(auto, dict) or not auto.get("enable_auto_trigger", False):
            return
        data = await self.data.get(stream_id)
        baseline = float(data.get("auto_trigger_baseline", 0.0) or 0.0)
        completed_baseline = float(data.get("auto_trigger_completed_baseline", 0.0) or 0.0)
        last = float(data.get("last_message_time", 0.0) or 0.0)
        if last > baseline or (baseline > 0 and completed_baseline >= baseline):
            return
        # 先标记当前静默窗口的自动触发已执行，避免失败/拦截后在定时刷新里以 delay=0 死循环重放。
        await self.data.patch(
            stream_id,
            auto_trigger_completed_baseline=max(baseline, time.time()),
        )
        await self._run_proactive(stream_id, "auto_trigger")
        await self._notify("auto_trigger_finished")

    def compute_next_trigger(self, config: dict[str, Any]) -> dict[str, Any]:
        settings = config.get("schedule_settings", {})
        if not isinstance(settings, dict):
            settings = {}
        try:
            min_minutes = max(1, int(settings.get("min_interval_minutes", 30)))
        except (TypeError, ValueError):
            min_minutes = 30
        try:
            max_minutes = max(min_minutes, int(settings.get("max_interval_minutes", 600)))
        except (TypeError, ValueError):
            max_minutes = max(min_minutes, 600)
        low = min_minutes * 60
        high = max_minutes * 60
        random_interval = random.randint(low, high)
        scheduled_at = time.time()
        next_trigger_time = scheduled_at + random_interval
        return {
            "run_at": datetime.fromtimestamp(next_trigger_time, tz=self.timezone),
            "scheduled_at": scheduled_at,
            "min_interval": low,
            "max_interval": high,
            "random_interval": random_interval,
            "next_trigger_time": next_trigger_time,
        }

    async def schedule_next(
        self,
        stream_id: str,
        *,
        reset_counter: bool = False,
        source: str = "schedule",
        force_delay: float | None = None,
    ) -> dict[str, Any] | None:
        if self._closed:
            return None
        config = await self.sessions.get_session_config(stream_id)
        if not config or not config.get("enable", False) or not await self.sessions.toggles.is_enabled(stream_id):
            return None
        if reset_counter:
            await self.data.patch(stream_id, unanswered_count=0)
        timing = self.compute_next_trigger(config)
        delay = float(force_delay) if force_delay is not None else float(timing["random_interval"])
        delay = max(1.0, delay)
        next_trigger_time = time.time() + delay
        await self.data.patch(
            stream_id,
            next_trigger_time=next_trigger_time,
            last_scheduled_at=timing["scheduled_at"],
            last_schedule_min_interval_seconds=timing["min_interval"],
            last_schedule_max_interval_seconds=timing["max_interval"],
            last_schedule_random_interval_seconds=delay,
            schedule_source=source,
        )
        self._spawn(stream_id, delay, "proactive")
        await self._notify("scheduled")
        return {**timing, "next_trigger_time": next_trigger_time, "random_interval": delay}

    async def schedule_after_quiet_hours(
        self,
        stream_id: str,
        config: dict[str, Any],
    ) -> bool:
        """在免打扰时段结束之后顺延触发；全天免打扰时回退常规间隔。"""
        schedule = config.get("schedule_settings", {})
        quiet_hours = str(schedule.get("quiet_hours") or "") if isinstance(schedule, dict) else ""
        wait_seconds = seconds_until_quiet_ends(quiet_hours, self.timezone)
        if wait_seconds is None:
            if config.get("_session_type") == "group":
                return await self.schedule_group_silence(stream_id, fresh=True)
            return await self.schedule_next(stream_id, source="quiet_reschedule") is not None

        # 在免打扰结束后增加 1-10 分钟随机抖动，避免所有会话在整点同时齐发。
        jitter = random.randint(60, 600)
        delay = wait_seconds + jitter
        if config.get("_session_type") == "group":
            await self.data.patch(
                stream_id,
                next_trigger_time=time.time() + delay,
                schedule_source="quiet_reschedule",
            )
            self._spawn(stream_id, delay, "group")
            await self._notify("scheduled")
            return True
        return (
            await self.schedule_next(
                stream_id,
                source="quiet_reschedule",
                force_delay=delay,
            )
            is not None
        )

    async def schedule_auto_trigger(self, stream_id: str, *, reset_baseline: bool = True) -> bool:
        if self._closed:
            return False
        config = await self.sessions.get_session_config(stream_id)
        if (
            not config
            or not config.get("enable", False)
            or not await self.sessions.toggles.is_enabled(stream_id)
        ):
            return False
        auto = config.get("auto_trigger_settings", {})
        if not isinstance(auto, dict) or not auto.get("enable_auto_trigger", False):
            return False
        data = await self.data.get(stream_id)
        if self._is_paused_by_unanswered_limit(config, data):
            return False
        try:
            minutes = max(1, int(auto.get("auto_trigger_after_minutes", 5)))
        except (TypeError, ValueError):
            minutes = 5
        now = time.time()
        if reset_baseline:
            baseline = now
            await self.data.patch(
                stream_id,
                auto_trigger_baseline=baseline,
                auto_trigger_completed_baseline=0.0,
            )
        else:
            baseline = float(data.get("auto_trigger_baseline", 0.0) or 0.0)
            if baseline <= 0:
                baseline = now
                await self.data.patch(
                    stream_id,
                    auto_trigger_baseline=baseline,
                    auto_trigger_completed_baseline=0.0,
                )
            else:
                completed_baseline = float(data.get("auto_trigger_completed_baseline", 0.0) or 0.0)
                last_bot = float(data.get("last_bot_message_time", 0.0) or 0.0)
                last_msg = float(data.get("last_message_time", 0.0) or 0.0)
                # 当前静默窗口已经触发过自动消息或已经发过主动消息，不再重复补建。
                if completed_baseline >= baseline or (last_bot >= baseline and last_bot >= last_msg):
                    return False
        delay = max(0.0, baseline + minutes * 60 - now)
        self._spawn(stream_id, delay, "auto")
        return True

    async def schedule_group_silence(
        self,
        stream_id: str,
        *,
        fresh: bool = False,
        use_existing_baseline: bool = True,
    ) -> bool:
        if self._closed:
            return False
        config = await self.sessions.get_session_config(stream_id)
        if not config or config.get("_session_type") != "group":
            return False
        if not config.get("enable", False) or not await self.sessions.toggles.is_enabled(stream_id):
            return False
        data = await self.data.get(stream_id)
        if not fresh and self._is_paused_by_unanswered_limit(config, data):
            return False
        try:
            minutes = max(1, int(config.get("group_idle_trigger_minutes", 30)))
        except (TypeError, ValueError):
            minutes = 30
        now = time.time()
        if fresh:
            baseline = now
            await self.data.patch(stream_id, group_silence_baseline=baseline)
        elif use_existing_baseline:
            baseline = float(data.get("group_silence_baseline", 0.0) or 0.0)
            if baseline <= 0:
                baseline = float(
                    max(
                        data.get("last_message_time", 0.0) or 0.0,
                        data.get("last_bot_message_time", 0.0) or 0.0,
                    )
                    or 0.0
                )
            if baseline <= 0:
                baseline = now
                await self.data.patch(stream_id, group_silence_baseline=baseline)
        else:
            baseline = now
            await self.data.patch(stream_id, group_silence_baseline=baseline)
        delay = max(0.0, baseline + minutes * 60 - now)
        self._spawn(stream_id, delay, "group")
        return True

    async def on_incoming_message(
        self,
        stream_id: str,
        *,
        sender_id: str = "",
        sender_name: str = "",
        self_id: str = "",
    ) -> None:
        if self._closed:
            return
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            return
        now = time.time()
        self.cancel_stream(stream_id)
        await self.data.patch(
            stream_id,
            last_message_time=now,
            last_sender_id=sender_id,
            last_sender_name=sender_name,
            self_id=self_id,
            unanswered_count=0,
            next_trigger_time=None,
            auto_trigger_completed_baseline=0.0,
        )
        if config.get("_session_type") == "group":
            await self.schedule_group_silence(stream_id, fresh=True)
        else:
            await self.schedule_next(stream_id, reset_counter=False, source="user_message")
            await self.schedule_auto_trigger(stream_id, reset_baseline=True)
        await self._notify("incoming")

    async def on_bot_activity(self, stream_id: str) -> None:
        if self._closed:
            return
        config = await self.sessions.get_session_config(stream_id)
        if not config:
            return
        self.cancel_stream(stream_id)
        if config.get("_session_type") == "group":
            await self.data.patch(stream_id, last_bot_message_time=time.time())
            await self.data.remove_fields(stream_id, "next_trigger_time")
            data = await self.data.get(stream_id)
            if not self._is_paused_by_unanswered_limit(config, data):
                await self.schedule_group_silence(stream_id, fresh=True)
        await self._notify("bot_activity")

    async def gate(self, stream_id: str, config: dict[str, Any]) -> tuple[bool, str]:
        if not config.get("enable", False):
            return False, "会话配置已关闭"
        if not await self.sessions.toggles.is_enabled(stream_id):
            return False, "运行时开关已关闭"
        schedule = config.get("schedule_settings", {})
        if not isinstance(schedule, dict):
            schedule = {}
        if schedule.get("enable_quiet_hours", True):
            quiet_hours = str(schedule.get("quiet_hours") or "")
            if quiet_hours and is_quiet_time(quiet_hours, self.timezone):
                return False, "当前处于免打扰时段"
        try:
            max_unanswered = int(schedule.get("max_unanswered_times", 4))
        except (TypeError, ValueError):
            max_unanswered = 4
        data = await self.data.get(stream_id)
        unanswered = int(data.get("unanswered_count", 0) or 0)
        if max_unanswered > 0 and unanswered >= max_unanswered:
            return False, f"已达到连续未回复上限（{max_unanswered} 次）"
        return True, ""

    def has_job(self, stream_id: str, kind: str) -> bool:
        """判断某聊天流的指定任务是否仍在等待执行。"""

        mapping = {
            "proactive": self._jobs,
            "group": self._group_jobs,
            "auto": self._auto_jobs,
        }.get(str(kind))
        if not mapping:
            return False
        task = mapping.get(str(stream_id))
        return bool(task and not task.done())

    def job_snapshot(self) -> list[dict[str, Any]]:
        """返回供管理端展示的当前等待中任务。"""

        snapshots: list[dict[str, Any]] = []
        for (kind, stream_id), meta in list(self._job_meta.items()):
            mapping = {
                "proactive": self._jobs,
                "group": self._group_jobs,
                "auto": self._auto_jobs,
            }.get(kind)
            task = mapping.get(stream_id) if mapping else None
            if not task or task.done():
                continue
            snapshots.append(dict(meta))
        return sorted(snapshots, key=lambda item: float(item.get("due_at", 0.0)))

    async def restore(self) -> int:
        restored = 0
        now = time.time()
        for stream_id, payload in (await self.data.all()).items():
            config = await self.sessions.get_session_config(stream_id)
            if not config or not config.get("enable", False):
                continue
            if not await self.sessions.toggles.is_enabled(stream_id):
                continue
            if self._is_paused_by_unanswered_limit(config, payload):
                continue
            if config.get("_session_type") == "group":
                if await self.schedule_group_silence(stream_id):
                    restored += 1
                continue
            next_trigger = payload.get("next_trigger_time")
            if isinstance(next_trigger, (int, float)) and next_trigger > now:
                self._spawn(stream_id, float(next_trigger - now), "proactive")
                restored += 1
            elif await self.schedule_next(stream_id, source="restore") is not None:
                restored += 1
            auto = config.get("auto_trigger_settings", {})
            if isinstance(auto, dict) and auto.get("enable_auto_trigger"):
                if await self.schedule_auto_trigger(stream_id, reset_baseline=False):
                    restored += 1
        await self._notify("restored")
        return restored

    async def ensure_configured_sessions(self) -> int:
        """为配置中新加入、但尚无持久化状态的会话补建任务。"""

        scheduled = 0
        for stream_id in await self.sessions.known_stream_ids():
            config = await self.sessions.get_session_config(stream_id)
            if not config or not config.get("enable", False):
                continue
            if not await self.sessions.toggles.is_enabled(stream_id):
                continue
            data = await self.data.get(stream_id)
            if self._is_paused_by_unanswered_limit(config, data):
                continue
            if config.get("_session_type") == "group":
                if not self.has_job(stream_id, "group"):
                    if await self.schedule_group_silence(stream_id):
                        scheduled += 1
                continue

            next_trigger = data.get("next_trigger_time")
            if not self.has_job(stream_id, "proactive"):
                if isinstance(next_trigger, (int, float)) and next_trigger > time.time():
                    self._spawn(stream_id, float(next_trigger - time.time()), "proactive")
                else:
                    await self.schedule_next(stream_id, source="initial")
                scheduled += 1
            auto = config.get("auto_trigger_settings", {})
            if (
                isinstance(auto, dict)
                and auto.get("enable_auto_trigger")
                and not self.has_job(stream_id, "auto")
            ):
                if await self.schedule_auto_trigger(stream_id, reset_baseline=False):
                    scheduled += 1
        return scheduled

    async def start(self) -> int:
        self._closed = False
        restored = await self.restore()
        initialized = await self.ensure_configured_sessions()
        return restored + initialized


__all__ = ["ProactiveScheduler"]

"""MaiBot 主动消息插件入口。

本文件只负责 MaiBot 生命周期、Hook、中文指令和 Native WebUI API 的薄适配；
调度、上下文、发送和持久化等业务逻辑位于 ``proactive`` 包中。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from maibot_sdk import API, Command, HookHandler, MaiBotPlugin
from maibot_sdk.types import HookMode

from .proactive.runtime import PluginRuntime
from .settings import PluginConfig


PLUGIN_ID = "local.maibot-proactive-chat"
PLUGIN_VERSION = "1.3.4"

COMMAND_PATTERN = r"^\s*/?主动消息(?:\s*(?:状态|发送|开关|重载|重启))?(?:\s+.*)?$"
_COMMAND_RE = re.compile(COMMAND_PATTERN)
_COMMAND_BODY_RE = re.compile(
    r"^主动消息(?:\s*(?P<verb>状态|发送|开关|重载|重启))?(?:\s+(?P<tail>.*))?$"
)
_SWITCHES = {
    "开",
    "开启",
    "启用",
    "on",
    "1",
    "true",
    "关",
    "关闭",
    "停用",
    "off",
    "0",
    "false",
}


class ProactiveChatPlugin(MaiBotPlugin):
    """把 AstrBot 主动消息插件完整接入 MaiBot 生命周期。"""

    config_model = PluginConfig

    @classmethod
    def build_config_schema(cls, **kwargs: Any) -> dict[str, Any]:
        """生成纯中文键名配置页，并彻底移除字段备注。"""

        schema = super().build_config_schema(**kwargs)
        for section in schema.get("sections", {}).values():
            section["description"] = ""
            for field in section.get("fields", {}).values():
                field_name = str(field.get("name") or "")
                field["label"] = (
                    "配置版本"
                    if field_name == "config_version"
                    else field_name or str(field.get("label") or "")
                )
                field["description"] = ""
                field["hint"] = None
        return schema

    def __init__(self) -> None:
        super().__init__()
        self.lifecycle_lock = asyncio.Lock()
        self.runtime: PluginRuntime | None = None

    async def _load_locked(self) -> None:
        if self.runtime is not None:
            return
        config = self.config
        if not bool(config.plugin.enabled):
            self.ctx.logger.info("主动消息插件已在配置中关闭，不启动调度与发送服务。")
            return
        runtime = PluginRuntime(
            self.ctx,
            config,
            plugin_version=PLUGIN_VERSION,
        )
        try:
            await runtime.start()
        except BaseException:
            await runtime.stop()
            raise
        self.runtime = runtime

    async def _unload_locked(self) -> None:
        runtime = self.runtime
        self.runtime = None
        if runtime is not None:
            await runtime.stop()

    async def on_load(self) -> None:
        async with self.lifecycle_lock:
            await self._load_locked()

    async def on_unload(self) -> None:
        async with self.lifecycle_lock:
            await self._unload_locked()

    async def on_config_update(
        self,
        scope: str,
        config_data: dict[str, Any],
        version: str,
    ) -> None:
        """插件自身配置变更时整体重建运行态，避免旧会话与旧端口残留。"""

        del config_data, version
        if scope != "self":
            return
        async with self.lifecycle_lock:
            await self._unload_locked()
            await self._load_locked()

    def _runtime_or_error(self) -> PluginRuntime:
        runtime = self.runtime
        if runtime is None:
            raise ValueError("主动消息插件当前未启用或尚未完成加载。")
        return runtime

    @staticmethod
    def _clean_command_text(text: Any) -> str:
        value = str(text or "").strip()
        if value.startswith("/"):
            value = value[1:].lstrip()
        return re.sub(r"[\s\u3000]+", " ", value).strip()

    @classmethod
    def _parse_command(cls, text: Any) -> tuple[str, str, str]:
        """解析中文指令，返回 (动作, 作用域, 开关值)。"""

        cleaned = cls._clean_command_text(text)
        if not cleaned or not _COMMAND_RE.match(cleaned):
            return "help", "", ""
        match = _COMMAND_BODY_RE.match(cleaned)
        if match is None:
            return "help", "", ""
        verb = match.group("verb") or ""
        tail = str(match.group("tail") or "").strip()
        if verb in {"状态", "发送"}:
            return verb, tail, ""
        if verb in {"重载", "重启"}:
            return verb, "", ""
        if verb != "开关":
            return "help", "", ""

        tokens = tail.split()
        switch = ""
        scope = ""
        if tokens and tokens[0].lower() in _SWITCHES:
            switch = tokens.pop(0)
        elif tokens and tokens[-1].lower() in _SWITCHES:
            switch = tokens.pop()
        if tokens:
            scope = " ".join(tokens)
        return "开关", scope, switch

    async def _reply_disabled(
        self,
        stream_id: str,
        text: str = "主动消息插件未启用，请先在 MaiBot 配置页启用并保存配置。",
    ) -> tuple[bool, None, bool]:
        if stream_id:
            try:
                await self.ctx.send.text(text, stream_id)
            except Exception as exc:
                self.ctx.logger.warning("发送主动消息未启用提示失败: %s", exc)
        return True, None, True

    @HookHandler(
        "chat.receive.after_process",
        name="proactive_incoming",
        mode=HookMode.OBSERVE,
        description="记录用户消息，刷新聊天流并重置主动消息调度",
    )
    async def incoming(self, message=None, **kwargs: Any):
        del kwargs
        msg = message if isinstance(message, dict) else {}
        runtime = self.runtime
        session_id = str(msg.get("session_id") or "").strip()
        message_info = msg.get("message_info")
        message_info = message_info if isinstance(message_info, dict) else {}
        user_info = message_info.get("user_info")
        user_info = user_info if isinstance(user_info, dict) else {}
        user_id = str(user_info.get("user_id") or "").strip()
        account_id = str(msg.get("account_id") or "").strip()
        plain_text = str(msg.get("processed_plain_text") or msg.get("plain_text") or "").strip()
        if (
            runtime is None
            or bool(msg.get("is_notify"))
            or bool(msg.get("is_command"))
            or not session_id
            or (user_id and user_id == account_id)
            or (plain_text and _COMMAND_RE.match(plain_text))
        ):
            return {"action": "continue"}
        try:
            await runtime.handle_incoming(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning("处理入站消息并刷新主动消息调度失败: %s", exc)
            await runtime.telemetry.track_error(exc, module="plugin.incoming")
        return {"action": "continue"}

    @HookHandler(
        "send_service.after_send",
        name="proactive_after_send",
        mode=HookMode.OBSERVE,
        description="群聊机器人成功发言后刷新群沉默计时",
    )
    async def after_send(self, message=None, sent=False, **kwargs: Any):
        del kwargs
        runtime = self.runtime
        if runtime is None or not sent or not isinstance(message, dict):
            return {"action": "continue"}
        try:
            await runtime.handle_after_send(message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning("刷新群聊机器人发言时间失败: %s", exc)
            await runtime.telemetry.track_error(exc, module="plugin.after_send")
        return {"action": "continue"}

    @Command(
        "proactive_chat",
        description="查看和管理主动消息；发送 /主动消息 获取帮助",
        pattern=COMMAND_PATTERN,
        intercept_message_level=1,
        timeout_ms=180000,
    )
    async def command(
        self,
        stream_id: str = "",
        user_id: str = "",
        message: dict[str, Any] | None = None,
        is_local_operator: bool = False,
        **kwargs: Any,
    ):
        msg = message if isinstance(message, dict) else {}
        text = msg.get("processed_plain_text") or msg.get("plain_text") or ""
        if not _COMMAND_RE.match(str(text or "").strip()):
            return False, None, False

        runtime = self.runtime
        if runtime is None:
            return await self._reply_disabled(str(stream_id or ""))

        verb, scope, switch = self._parse_command(text)
        command_kwargs: dict[str, Any] = {
            **kwargs,
            "stream_id": str(stream_id or ""),
            "user_id": str(user_id or ""),
            "is_local_operator": bool(is_local_operator),
        }
        try:
            if verb == "状态":
                return await runtime.commands.handle_status(scope=scope, **command_kwargs)
            if verb == "发送":
                return await runtime.commands.handle_send(scope=scope, **command_kwargs)
            if verb == "开关":
                return await runtime.commands.handle_toggle(
                    scope=scope,
                    switch=switch,
                    **command_kwargs,
                )
            if verb == "重载":
                return await runtime.commands.handle_reload(**command_kwargs)
            if verb == "重启":
                return await runtime.commands.handle_restart_alias(**command_kwargs)
            return await runtime.commands.handle_help(**command_kwargs)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.error("主动消息管理指令执行失败: %s", exc)
            await runtime.telemetry.track_error(exc, module="plugin.command")
            try:
                await self.ctx.send.text("主动消息指令执行失败，请查看 MaiBot 日志。", stream_id)
            except Exception:
                pass
            return True, None, True

    @API("webui_overview", description="查看主动消息运行概览和任务快照", version="1")
    async def webui_overview(self) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        return {
            "overview": await runtime.overview(),
            "jobs": await runtime.enriched_job_snapshot(),
        }

    @API("webui_reload", description="请求 MaiBot 重载主动消息插件", version="1")
    async def webui_reload(self) -> dict[str, Any]:
        """延迟重载插件，确保 Native WebUI 能先收到本次响应。"""

        runtime = self._runtime_or_error()
        requested = runtime.request_reload()
        return {
            "ok": requested,
            "message": "主动消息插件正在重载" if requested else "主动消息插件已在重载中",
        }

    @API("webui_sessions", description="查看并管理主动消息会话与运行状态", version="1")
    async def webui_sessions(
        self,
        action: str = "",
        stream_id: str = "",
        override: dict[str, Any] | None = None,
        override_json: str = "",
    ) -> dict[str, Any]:
        """读取会话列表，或执行详情、保存、重置、重新排期和取消操作。

        单独的 Native WebUI API 数量保持精简；动作通过可选的 ``action``
        参数复用同一入口，便于声明式页面和第三方调用器统一使用。
        """

        runtime = self._runtime_or_error()
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in {"", "detail", "save", "reset", "reschedule", "cancel"}:
            raise ValueError("不支持的会话操作")
        if normalized_action in {"detail", "save", "reset", "reschedule", "cancel"}:
            target = str(stream_id or "").strip()
            if not target:
                raise ValueError("缺少聊天流 ID")
            if normalized_action == "detail":
                return {"sessions": await runtime.session_summaries(), "detail": await runtime.session_config_detail(target)}
            if normalized_action == "save":
                payload: Any = override
                if payload is None:
                    raw_json = str(override_json or "").strip()
                    try:
                        payload = json.loads(raw_json) if raw_json else {}
                    except json.JSONDecodeError as exc:
                        raise ValueError("会话覆写不是合法 JSON") from exc
                if not isinstance(payload, dict):
                    raise ValueError("会话覆写必须是 JSON 对象")
                detail = await runtime.save_session_config(target, payload)
                return {"sessions": await runtime.session_summaries(), "detail": detail, "message": "会话配置已保存"}
            if normalized_action == "reset":
                detail = await runtime.reset_session_config(target)
                return {"sessions": await runtime.session_summaries(), "detail": detail, "message": "会话配置已恢复全局设置"}
            if normalized_action == "reschedule":
                result = await runtime.reschedule_session(target)
                return {"sessions": await runtime.session_summaries(), **result}
            result = await runtime.cancel_session_job(target)
            return {"sessions": await runtime.session_summaries(), **result}
        return {"sessions": await runtime.session_summaries()}

    @API("webui_jobs", description="查看当前排期任务", version="1")
    async def webui_jobs(self) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        return {"jobs": await runtime.enriched_job_snapshot()}

    @API("webui_notifications", description="查看通知中心缓存", version="1")
    async def webui_notifications(self) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        return await runtime.notifications.get_payload()

    @API("webui_trigger", description="立即为指定会话生成一条主动消息", version="1")
    async def webui_trigger(self, stream_id: str) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        value = str(stream_id or "").strip()
        if not value:
            raise ValueError("缺少聊天流 ID")
        ok, message = await runtime.engine.manual_trigger_detail(value)
        return {
            "ok": ok,
            "message": message,
        }

    @API("webui_toggle", description="修改指定会话或全局主动消息开关", version="1")
    async def webui_toggle(self, stream_id: str, enabled: bool) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        value = str(stream_id or "").strip()
        if not value:
            raise ValueError("缺少聊天流 ID")
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是布尔值")
        if value == "__global__":
            await runtime.set_global_switch(enabled)
        else:
            await runtime.set_session_switch(value, enabled)
        return {"ok": True, "enabled": enabled}

    @API("webui_cancel", description="取消指定会话当前等待中的主动消息任务", version="1")
    async def webui_cancel(self, stream_id: str) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        value = str(stream_id or "").strip()
        if not value:
            raise ValueError("缺少聊天流 ID")
        runtime.scheduler.cancel_stream(value)
        return {"ok": True}

    @API("webui_refresh_notifications", description="立即同步远端通知", version="1")
    async def webui_refresh_notifications(self) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        changed = await runtime.notifications.refresh()
        return {
            "ok": True,
            "changed": changed,
            "message": "通知已更新" if changed else "通知已同步（没有变化或暂时无法连接）",
        }

    @API("webui_mark_read", description="把指定通知标记为已读", version="1")
    async def webui_mark_read(self, notification_id: int) -> dict[str, Any]:
        runtime = self._runtime_or_error()
        try:
            value = int(notification_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("通知 ID 不合法") from exc
        return await runtime.notifications.mark_as_read(value)


def create_plugin():
    """MaiBot 插件工厂。"""

    return ProactiveChatPlugin()

"""入口组件、配置页、WebUI 和生命周期集成测试。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

import aiohttp

from .support import (
    ROOT,
    free_tcp_port,
    friend_stream,
    incoming_message,
    isolated_config,
    load_package,
    make_plugin,
)


SDK_REF = Path(os.environ.get("MAIBOT_SDK_REF", ROOT.parent / "maibot-plugin-sdk"))


class PluginDiscoveryTests(unittest.TestCase):
    def test_components_and_chinese_config_schema(self) -> None:
        package = load_package()
        plugin = package.create_plugin()
        components = plugin.get_components()
        by_type: dict[str, list[dict]] = {}
        for component in components:
            by_type.setdefault(str(component["type"]), []).append(component)

        self.assertEqual(2, len(by_type.get("HOOK_HANDLER", [])))
        self.assertEqual(1, len(by_type.get("COMMAND", [])))
        self.assertEqual(10, len(by_type.get("API", [])))
        hooks = {
            item["metadata"]["hook"]
            for item in by_type["HOOK_HANDLER"]
        }
        self.assertEqual(
            {"chat.receive.after_process", "send_service.after_send"},
            hooks,
        )
        api_names = {item["name"] for item in by_type["API"]}
        self.assertEqual(
            {
                "webui_overview",
                "webui_reload",
                "webui_sessions",
                "webui_jobs",
                "webui_notifications",
                "webui_trigger",
                "webui_toggle",
                "webui_cancel",
                "webui_refresh_notifications",
                "webui_mark_read",
            },
            api_names,
        )

        default_config = package.ProactiveChatPlugin.build_default_config()
        schema = package.ProactiveChatPlugin.build_config_schema(
            plugin_id="local.maibot-proactive-chat",
            plugin_name="主动消息",
            plugin_version="1.3.2",
        )
        self.assertEqual("3.0.0", default_config["plugin"]["config_version"])
        self.assertTrue(default_config["plugin"]["启用主动消息插件"])
        self.assertFalse(default_config["私聊设置"]["全选聊天"])
        self.assertFalse(default_config["群聊设置"]["全选聊天"])
        self.assertEqual(
            {
                "plugin",
                "管理员设置",
                "私聊设置",
                "群聊设置",
                "独立管理端",
                "通知中心",
                "匿名遥测",
            },
            set(schema["sections"]),
        )

        def is_chinese_key(value: str) -> bool:
            return bool(re.fullmatch(r"[一-鿿]+", value))

        for section_name, section in schema["sections"].items():
            if section_name != "plugin":
                self.assertTrue(is_chinese_key(section_name), section_name)
            self.assertRegex(section.get("title", ""), r"[一-鿿]", section_name)
            self.assertEqual("", section.get("description", ""))
            for field_name, field in section.get("fields", {}).items():
                if not (section_name == "plugin" and field_name == "config_version"):
                    self.assertTrue(
                        is_chinese_key(field_name),
                        f"{section_name}.{field_name} 仍含英文键名",
                    )
                self.assertEqual(field_name, field.get("name"))
                if section_name == "plugin" and field_name == "config_version":
                    self.assertEqual("配置版本", field.get("label"))
                else:
                    self.assertEqual(field_name, field.get("label"))
                self.assertEqual("", field.get("description", ""))
                self.assertIsNone(field.get("hint"))
                default_value = field.get("default")
                if isinstance(default_value, dict):
                    self.assertTrue(default_value)
                    for nested_key in default_value:
                        self.assertTrue(
                            is_chinese_key(str(nested_key)),
                            f"{section_name}.{field_name}.{nested_key} 仍含英文键名",
                        )

        friend_fields = schema["sections"]["私聊设置"]["fields"]
        self.assertEqual("switch", friend_fields["全选聊天"]["ui_type"])
        self.assertEqual("全选聊天", friend_fields["全选聊天"]["label"])
        prompt_field = friend_fields["主动消息提示词"]
        self.assertEqual("textarea", prompt_field["ui_type"])
        self.assertGreaterEqual(prompt_field["rows"], 28)

        nested_models = {
            "自动触发设置": package.settings.AutoTriggerSettings,
            "上下文设置": package.settings.ContextSettings,
            "调度与免打扰": package.settings.ScheduleSettings,
            "语音合成设置": package.settings.TTSSettings,
            "分段回复设置": package.settings.SegmentedReplySettings,
        }
        for field_name, model_class in nested_models.items():
            default_keys = set(friend_fields[field_name]["default"])
            self.assertEqual(set(model_class.model_fields), default_keys)
            self.assertTrue(all(is_chinese_key(key) for key in default_keys))

        for model_class in (
            package.settings.PromptTemplate,
            package.settings.AdminSettings,
            package.settings.WebAdminSettings,
            package.settings.NotificationSettings,
            package.settings.TelemetrySettings,
        ):
            self.assertTrue(
                all(is_chinese_key(key) for key in model_class.model_fields),
                model_class.__name__,
            )

    def test_old_config_values_are_migrated(self) -> None:
        package = load_package()
        config = isolated_config(
            {
                "admin_users": ["10001"],
                "friend_settings": {
                    "context_settings": {"source_mode": "conversation_history"},
                    "segmented_reply_settings": {
                        "split_mode": "words",
                        "interval_method": "log",
                    },
                },
                "group_settings": {
                    "context_settings": {"source_mode": "platform_message_history"},
                    "segmented_reply_settings": {
                        "split_mode": "regex",
                        "interval_method": "random",
                    },
                },
            }
        )
        model = package.ProactiveChatPlugin.config_model.model_validate(config)
        self.assertEqual("对话历史", model.friend_settings.context_settings.source_mode)
        self.assertEqual("分段词", model.friend_settings.segmented_reply_settings.split_mode)
        self.assertEqual("对数计算", model.friend_settings.segmented_reply_settings.interval_method)
        self.assertEqual("平台聊天流水", model.group_settings.context_settings.source_mode)
        self.assertEqual("正则表达式", model.group_settings.segmented_reply_settings.split_mode)
        self.assertEqual("随机", model.group_settings.segmented_reply_settings.interval_method)
        dumped = model.model_dump()
        self.assertIn("私聊设置", dumped)
        self.assertNotIn("friend_settings", dumped)
        self.assertEqual(
            "对话历史",
            dumped["私聊设置"]["上下文设置"]["上下文来源"],
        )
        self.assertEqual(
            "分段词",
            dumped["私聊设置"]["分段回复设置"]["分段模式"],
        )
        self.assertEqual(["10001"], dumped["管理员设置"]["插件管理员"])
        self.assertEqual(["10001"], model.to_legacy_dict()["admin_users"])

    def test_auto_trigger_accepts_600_minutes(self) -> None:
        package = load_package()
        settings = package.settings.AutoTriggerSettings(
            自动触发等待时间分钟=600,
            启用自动主动消息=True,
        )
        self.assertEqual(600, settings.自动触发等待时间分钟)
        self.assertEqual(600, settings.auto_trigger_after_minutes)
        metadata = package.settings.AutoTriggerSettings.model_fields[
            "自动触发等待时间分钟"
        ].metadata
        upper_bound = next(
            int(item.le) for item in metadata if hasattr(item, "le")
        )
        self.assertEqual(20160, upper_bound)

    def test_proactive_intervals_accept_one_to_two_days(self) -> None:
        package = load_package()
        schedule = package.settings.ScheduleSettings(
            最小间隔分钟=1440,
            最大间隔分钟=2880,
        )
        self.assertEqual(1440, schedule.最小间隔分钟)
        self.assertEqual(2880, schedule.最大间隔分钟)

        expected_bounds = {
            "最小间隔分钟": 43200,
            "最大间隔分钟": 43200,
        }
        for field_name, expected in expected_bounds.items():
            metadata = package.settings.ScheduleSettings.model_fields[
                field_name
            ].metadata
            upper_bound = next(
                int(item.le) for item in metadata if hasattr(item, "le")
            )
            self.assertEqual(expected, upper_bound, field_name)

        group = package.settings.GroupSettings(群聊沉默触发时间分钟=2880)
        self.assertEqual(2880, group.群聊沉默触发时间分钟)
        metadata = package.settings.GroupSettings.model_fields[
            "群聊沉默触发时间分钟"
        ].metadata
        upper_bound = next(
            int(item.le) for item in metadata if hasattr(item, "le")
        )
        self.assertEqual(20160, upper_bound)

        async def ignore_trigger(stream_id: str, source: str) -> None:
            del stream_id, source

        scheduler = package.proactive.scheduler.ProactiveScheduler(
            None,
            None,
            on_trigger=ignore_trigger,
        )
        timing = scheduler.compute_next_trigger(
            {
                "schedule_settings": {
                    "min_interval_minutes": 1440,
                    "max_interval_minutes": 2880,
                }
            }
        )
        self.assertEqual(86400, timing["min_interval"])
        self.assertEqual(172800, timing["max_interval"])
        self.assertGreaterEqual(timing["random_interval"], 86400)
        self.assertLessEqual(timing["random_interval"], 172800)

    def test_full_config_accepts_600_minute_auto_trigger(self) -> None:
        package = load_package()
        config = isolated_config()
        auto_settings = config["私聊设置"]["自动触发设置"]
        auto_settings["启用自动主动消息"] = True
        auto_settings["自动触发等待时间分钟"] = 600
        model = package.ProactiveChatPlugin.config_model.model_validate(config)
        self.assertEqual(
            600,
            model.私聊设置.自动触发设置.自动触发等待时间分钟,
        )

    def test_webui_declaration_is_valid_and_uses_declared_apis(self) -> None:
        if not SDK_REF.is_dir():
            self.skipTest("MaiBot SDK 参考源码不存在")
        if str(SDK_REF) not in sys.path:
            sys.path.insert(0, str(SDK_REF))
        from src.plugin_runtime.webui_schema import load_webui_extension

        extension = load_webui_extension(str(ROOT))
        self.assertIsNotNone(extension)
        assert extension is not None
        self.assertEqual(
            {"overview", "sessions", "notifications"},
            {page.id for page in extension.pages},
        )
        declared_apis = {
            item["name"]
            for item in load_package().create_plugin().get_components()
            if item["type"] == "API"
        }
        for page in extension.pages:
            for binding in page.queries.values():
                self.assertIn(binding.api, declared_apis)
            for binding in page.actions.values():
                self.assertIn(binding.api, declared_apis)


class PluginLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_incoming_config_update_and_unload(self) -> None:
        stream = friend_stream("10001")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10001:private"],
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "min_interval_minutes": 30,
                        "max_interval_minutes": 30,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, _context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
            )
            await plugin.on_load()
            first_runtime = plugin.runtime
            self.assertIsNotNone(first_runtime)
            assert first_runtime is not None
            self.assertEqual(1, len(await first_runtime.session_summaries()))

            result = await plugin.incoming(message=incoming_message(stream))
            self.assertEqual({"action": "continue"}, result)
            session_data = await first_runtime.data.get(stream["stream_id"])
            self.assertGreater(float(session_data.get("last_message_time", 0)), 0)
            self.assertEqual(0, session_data.get("unanswered_count"))
            self.assertTrue(first_runtime.scheduler.has_job(stream["stream_id"], "proactive"))

            await plugin.on_config_update("self", {}, "2")
            second_runtime = plugin.runtime
            self.assertIsNotNone(second_runtime)
            self.assertIsNot(first_runtime, second_runtime)
            self.assertTrue(first_runtime._stopped)
            self.assertEqual([], first_runtime.scheduler.job_snapshot())

            await plugin.on_config_update("bot", {}, "3")
            self.assertIs(plugin.runtime, second_runtime)

            await plugin.on_unload()
            self.assertIsNone(plugin.runtime)
            self.assertTrue(second_runtime._stopped)
            self.assertEqual([], second_runtime.scheduler.job_snapshot())

    async def test_session_override_reschedule_and_cancel(self) -> None:
        stream = friend_stream("10003")
        stream_id = stream["stream_id"]
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10003:private"],
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "min_interval_minutes": 30,
                        "max_interval_minutes": 30,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, _context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None

            detail = await runtime.session_config_detail("qq:10003:private")
            self.assertEqual(stream_id, detail["session"])
            self.assertEqual({}, detail["override"])
            self.assertTrue(detail["base"]["enable"])
            self.assertTrue(detail["effective"]["enable"])

            saved = await runtime.save_session_config(
                stream_id,
                {
                    "session_name": "覆写会话",
                    "enable": True,
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "min_interval_minutes": 5,
                        "max_interval_minutes": 5,
                    },
                },
            )
            self.assertEqual("覆写会话", saved["override"]["session_name"])
            self.assertEqual(5, saved["effective"]["schedule_settings"]["min_interval_minutes"])
            self.assertTrue(saved["jobs"])
            summaries = await runtime.session_summaries()
            self.assertTrue(summaries[0]["has_override"])
            self.assertIn("session_name", summaries[0]["override_keys"])

            rescheduled = await runtime.reschedule_session(stream_id)
            self.assertTrue(rescheduled["ok"])
            self.assertTrue(rescheduled["jobs"])
            self.assertTrue(runtime.scheduler.has_job(stream_id, "proactive"))

            disabled = await runtime.save_session_config(stream_id, {"enable": False})
            self.assertFalse(disabled["effective"]["enable"])
            self.assertFalse(runtime.scheduler.has_job(stream_id, "proactive"))

            reset = await runtime.reset_session_config(stream_id)
            self.assertEqual({}, reset["override"])
            self.assertTrue(reset["effective"]["enable"])
            self.assertTrue(runtime.scheduler.has_job(stream_id, "proactive"))

            cancelled = await runtime.cancel_session_job(stream_id)
            self.assertTrue(cancelled["ok"])
            self.assertFalse(runtime.scheduler.has_job(stream_id, "proactive"))
            session_data = await runtime.data.get(stream_id)
            self.assertIsNone(session_data.get("next_trigger_time"))
            await plugin.on_unload()


    async def test_late_discovered_streams_are_scheduled_on_refresh(self) -> None:
        config = isolated_config(
            {
                "私聊设置": {
                    "启用这一类聊天": True,
                    "全选聊天": True,
                    "自动触发设置": {"启用自动主动消息": False},
                    "调度与免打扰": {"启用免打扰时段": False},
                },
                "群聊设置": {"启用这一类聊天": False},
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[],
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None
            self.assertEqual([], runtime.scheduler.job_snapshot())

            stream = friend_stream("10009")
            context.streams.append(stream)
            scheduled = await runtime.refresh_configured_sessions()
            self.assertGreaterEqual(scheduled, 1)
            self.assertTrue(
                runtime.scheduler.has_job(stream["stream_id"], "proactive")
            )
            await plugin.on_unload()

class WebAdminTests(unittest.IsolatedAsyncioTestCase):
    async def test_auth_write_header_and_port_rebind(self) -> None:
        port = free_tcp_port()
        stream = friend_stream("10002")
        config_dict = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10002:private"],
                    "schedule_settings": {"enable_quiet_hours": False},
                },
                "web_admin": {
                    "enabled": True,
                    "host": "127.0.0.1",
                    "port": port,
                    "password": "test-secret",
                },
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config_dict,
                streams=[stream],
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None
            self.assertTrue(runtime.web_admin.is_running)

            base_url = f"http://127.0.0.1:{port}"
            auth = aiohttp.BasicAuth("admin", "test-secret")
            async with aiohttp.ClientSession() as session:
                async with session.get(base_url + "/") as response:
                    self.assertEqual(401, response.status)
                async with session.get(base_url + "/", auth=auth) as response:
                    self.assertEqual(200, response.status)
                    self.assertIn("主动消息管理端", await response.text())
                async with session.get(base_url + "/api/overview", auth=auth) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertIn("overview", payload)
                async with session.get(
                    base_url + "/api/session-config",
                    auth=auth,
                    params={"stream_id": stream["stream_id"]},
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertEqual(stream["stream_id"], payload["session"])
                async with session.post(
                    base_url + "/api/session-config",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                    json={
                        "stream_id": stream["stream_id"],
                        "override": {"session_name": "管理端覆写"},
                    },
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertEqual(
                        "管理端覆写",
                        payload["detail"]["override"]["session_name"],
                    )
                async with session.post(
                    base_url + "/api/reschedule",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                    json={"stream_id": stream["stream_id"]},
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertTrue(payload["ok"])
                    self.assertTrue(payload["jobs"])
                async with session.post(
                    base_url + "/api/cancel",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                    json={"stream_id": stream["stream_id"]},
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertTrue(payload["ok"])
                async with session.post(
                    base_url + "/api/session-config/reset",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                    json={"stream_id": stream["stream_id"]},
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertEqual({}, payload["detail"]["override"])
                async with session.post(
                    base_url + "/api/notifications/read-all",
                    auth=auth,
                ) as response:
                    self.assertEqual(403, response.status)
                async with session.post(
                    base_url + "/api/notifications/read-all",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                ) as response:
                    self.assertEqual(200, response.status)
                async with session.post(
                    base_url + "/api/reload",
                    auth=auth,
                    headers={"X-Requested-With": "MaiBotProactiveChat"},
                    json={},
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertTrue(payload["ok"])

            await asyncio.sleep(1.1)
            self.assertIn(context.plugin_id, context.component.reloaded)

            await plugin.on_unload()
            self.assertFalse(runtime.web_admin.is_running)

            plugin2, _context2 = make_plugin(
                Path(raw_dir),
                config=config_dict,
                streams=[stream],
            )
            await plugin2.on_load()
            runtime2 = plugin2.runtime
            self.assertIsNotNone(runtime2)
            assert runtime2 is not None
            self.assertTrue(runtime2.web_admin.is_running)
            self.assertEqual(port, runtime2.web_admin.port)
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    base_url + "/api/sessions",
                    auth=auth,
                ) as response:
                    self.assertEqual(200, response.status)
                    payload = await response.json()
                    self.assertEqual(1, len(payload["sessions"]))
            await plugin2.on_unload()


class CommandParserTests(unittest.TestCase):
    def test_command_forms(self) -> None:
        package = load_package()
        parser = package.ProactiveChatPlugin._parse_command
        self.assertEqual(("help", "", ""), parser("/主动消息"))
        self.assertEqual(("状态", "全局", ""), parser("/主动消息状态 全局"))
        self.assertEqual(("发送", "qq:1:private", ""), parser("主动消息发送 qq:1:private"))
        self.assertEqual(("开关", "全局", "关"), parser("/主动消息开关 全局 关"))
        self.assertEqual(("开关", "", "开"), parser("/主动消息开关 开"))
        self.assertEqual(("重载", "", ""), parser("/主动消息重载"))
        self.assertEqual(("重启", "", ""), parser("/主动消息重启"))


if __name__ == "__main__":
    unittest.main()

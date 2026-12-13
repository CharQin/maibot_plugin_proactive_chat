"""聊天流兼容、通知中心和匿名遥测测试。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

import aiohttp

from .support import FakeContext, friend_stream, group_stream, isolated_config, load_package


class FakeHTTPResponse:
    def __init__(self, status: int, payload: Any = None) -> None:
        self.status = int(status)
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self, **kwargs: Any) -> Any:
        del kwargs
        return self.payload

    async def text(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False)

    async def read(self) -> bytes:
        if isinstance(self.payload, bytes):
            return self.payload
        return json.dumps(self.payload, ensure_ascii=False).encode()


class FakeHTTPSession:
    def __init__(
        self,
        *,
        status: int = 200,
        payload: Any = None,
        error: Exception | None = None,
    ) -> None:
        self.status = status
        self.payload = payload
        self.error = error
        self.posts: list[dict[str, Any]] = []
        self.closed = False

    def _request(self) -> FakeHTTPResponse:
        if self.error is not None:
            raise self.error
        return FakeHTTPResponse(self.status, self.payload)

    def get(self, *args: Any, **kwargs: Any) -> FakeHTTPResponse:
        del args, kwargs
        return self._request()

    def post(self, *args: Any, **kwargs: Any) -> FakeHTTPResponse:
        self.posts.append({"args": args, "kwargs": kwargs})
        return self._request()

    async def close(self) -> None:
        self.closed = True


class StreamCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_umo_matches_real_stream_and_group_remember(self) -> None:
        package = load_package()
        stream = friend_stream("12345", stream_id="real-private-stream")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:FriendMessage:12345"],
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            context = FakeContext(Path(raw_dir), streams=[stream])
            model = package.ProactiveChatPlugin.config_model.model_validate(config)
            resolver = package.proactive.streams.StreamResolver(context)
            sessions = package.proactive.sessions.SessionManager(
                context,
                model,
                resolver,
                package.proactive.storage.OverrideStore(Path(raw_dir) / "overrides.json"),
                package.proactive.storage.RuntimeToggleStore(Path(raw_dir) / "toggles.json"),
            )
            effective = await sessions.get_session_config("real-private-stream")
            self.assertIsNotNone(effective)
            assert effective is not None
            self.assertEqual("private", effective["_session_type"])
            self.assertEqual("real-private-stream", effective["_stream_id"])

            group_message = {
                "session_id": "real-group-stream",
                "platform": "qq",
                "account_id": "bot",
                "scope": "group",
                "message_info": {
                    "user_info": {
                        "user_id": "90001",
                        "user_nickname": "群友",
                    },
                    "group_info": {
                        "group_id": "77777",
                        "group_name": "测试群",
                    },
                },
            }
            remembered = resolver.remember_stream(group_message)
            self.assertIsNotNone(remembered)
            assert remembered is not None
            self.assertTrue(remembered["is_group_session"])
            self.assertEqual("77777", remembered["group_id"])
            self.assertEqual("测试群", remembered["group_name"])

            parsed = resolver.parse_identifier("qq:GroupMessage:77777")
            self.assertEqual(
                {"platform": "qq", "target_id": "77777", "chat_type": "group"},
                parsed,
            )


    async def test_select_all_sessions_matches_all_streams_of_enabled_type(self) -> None:
        package = load_package()
        private_one = friend_stream("10001")
        private_two = friend_stream("10002")
        group_one = group_stream("20001")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "select_all_sessions": True,
                    "session_list": [],
                },
                "group_settings": {
                    "enable": False,
                    "select_all_sessions": False,
                    "session_list": [],
                },
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            context = FakeContext(
                Path(raw_dir),
                streams=[private_one, private_two, group_one],
            )
            model = package.ProactiveChatPlugin.config_model.model_validate(config)
            resolver = package.proactive.streams.StreamResolver(context)
            sessions = package.proactive.sessions.SessionManager(
                context,
                model,
                resolver,
                package.proactive.storage.OverrideStore(Path(raw_dir) / "overrides.json"),
                package.proactive.storage.RuntimeToggleStore(Path(raw_dir) / "toggles.json"),
            )

            known = await sessions.known_stream_ids()
            self.assertEqual(
                {private_one["stream_id"], private_two["stream_id"]},
                set(known),
            )
            effective = await sessions.get_session_config(private_two["stream_id"])
            self.assertIsNotNone(effective)
            assert effective is not None
            self.assertTrue(effective["select_all_sessions"])
            self.assertEqual("private", effective["_session_type"])
            self.assertIsNone(await sessions.get_session_config(group_one["stream_id"]))


class ContextCompatibilityTests(unittest.TestCase):
    def test_components_text_accepts_real_maibot_list_payload(self) -> None:
        package = load_package()
        raw_message = [
            {"type": "reply", "data": {"target_message_id": "1"}},
            {"type": "at", "data": {"target_user_nickname": "麦麦"}},
            {"type": "text", "data": " 你好"},
            {"type": "image", "data": "https://example.invalid/a.png"},
            {"type": "emoji", "data": "表情"},
            {"type": "voice", "data": "语音"},
            {"type": "file", "data": {"name": "记录.txt"}},
            {"type": "forward", "data": []},
        ]
        self.assertEqual(
            "[回复] @麦麦  你好 [图片] [表情] [语音] [文件] [合并转发]",
            package.proactive.context.ContextService._components_text(raw_message),
        )

    def test_components_text_keeps_legacy_components_wrapper(self) -> None:
        package = load_package()
        raw_message = {
            "components": [
                {"type": "text", "data": "旧格式"},
                {"type": "at", "data": "10001"},
            ]
        }
        self.assertEqual(
            "旧格式 @10001",
            package.proactive.context.ContextService._components_text(raw_message),
        )

    def test_quiet_hours_seconds_until_end(self) -> None:
        from datetime import datetime

        package = load_package()
        tz = package.proactive.time_utils.load_timezone("Asia/Shanghai")
        # 02:30 处于 1-8 免打扰内，距离 08:00 为 5.5 小时 = 19800 秒
        now = datetime(2026, 12, 13, 2, 30, 0, tzinfo=tz)
        wait = package.proactive.time_utils.seconds_until_quiet_ends("1-8", tz, now=now)
        self.assertEqual(19800.0, wait)
        # 10:00 不在免打扰内
        day = datetime(2026, 12, 13, 10, 0, 0, tzinfo=tz)
        self.assertIsNone(package.proactive.time_utils.seconds_until_quiet_ends("1-8", tz, now=day))
        # 全天免打扰返回 None 交由上层回退
        self.assertIsNone(package.proactive.time_utils.seconds_until_quiet_ends("0-24", tz, now=now))

    def test_persona_temporary_reply_style_selection(self) -> None:
        package = load_package()
        profile = {
            "name": "艾拉",
            "personality": "温柔安静",
            "reply_style": "默认风格",
            "multiple_reply_style": ["备选俏皮风格"],
            "multiple_probability": 1.0,
            "private_chat_prompts": "私聊提示",
            "group_chat_prompt": "群聊提示",
        }
        sys_text, style = package.proactive.prompt.PromptBuilder._render_persona_blocks(
            profile,
            session_type="private",
            bot_name="艾拉",
            bot_aliases=["小艾拉"],
        )
        self.assertIn("你的名字是艾拉，也有人叫你小艾拉。", sys_text)
        self.assertIn("私聊提示", sys_text)
        self.assertNotIn("群聊提示", sys_text)
        self.assertEqual("备选俏皮风格", style)


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_filter_sort_cache_read_and_network_failure(self) -> None:
        package = load_package()
        remote_payload = [
            {
                "id": 1,
                "title": "旧通知",
                "content": "旧内容",
                "type": "notice",
                "created_at": "2026-01-01T08:00:00Z",
                "is_active": True,
                "content_format": "markdown",
            },
            {
                "id": 2,
                "title": "新通知",
                "content": "新内容",
                "type": "update",
                "created_at": "2026-02-01T08:00:00Z",
                "is_active": True,
                "content_format": "html",
            },
            {
                "id": 3,
                "title": "停用通知",
                "content": "不应出现",
                "type": "notice",
                "created_at": "2026-03-01T08:00:00Z",
                "is_active": False,
            },
            {
                "id": 4,
                "title": "缺正文",
                "type": "notice",
                "created_at": "2026-04-01T08:00:00Z",
                "is_active": True,
            },
        ]
        with tempfile.TemporaryDirectory() as raw_dir:
            data_dir = Path(raw_dir)
            context = FakeContext(data_dir)
            center = package.proactive.notifications.NotificationCenter(
                context,
                data_dir,
                {"enabled": True, "poll_interval_seconds": 30},
                plugin_version="1.3.3",
            )
            center._session = FakeHTTPSession(status=200, payload=remote_payload)
            self.assertTrue(await center.refresh())
            payload = await center.get_payload()
            self.assertEqual([2, 1], [item["id"] for item in payload["items"]])
            self.assertEqual("text", payload["items"][0]["content_format"])
            self.assertEqual(2, payload["meta"]["total"])
            self.assertEqual(2, payload["meta"]["unread"])

            marked = await center.mark_as_read(2)
            self.assertTrue(marked["ok"])
            payload = await center.get_payload()
            self.assertEqual("已读", payload["items"][0]["read_status"])
            self.assertEqual(1, payload["meta"]["unread"])

            center._session = FakeHTTPSession(status=500, payload={"error": "bad"})
            self.assertFalse(await center.refresh())
            self.assertEqual("RuntimeError", center.last_error)
            payload = await center.get_payload()
            self.assertEqual(2, len(payload["items"]))
            self.assertEqual(1, payload["meta"]["unread"])
            await center.stop()

            reloaded = package.proactive.notifications.NotificationCenter(
                context,
                data_dir,
                {"enabled": True},
                plugin_version="1.3.3",
            )
            await reloaded.load_cache()
            payload = await reloaded.get_payload()
            self.assertEqual("已读", payload["items"][0]["read_status"])
            await reloaded.stop()


class TelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_sanitization_rate_limit_connection_cooldown_and_close_flush(self) -> None:
        package = load_package()
        with tempfile.TemporaryDirectory() as raw_dir:
            data_dir = Path(raw_dir)
            context = FakeContext(data_dir)
            manager = package.proactive.telemetry.TelemetryManager(
                context,
                data_dir,
                {"telemetry_config": {"enabled": True}},
                plugin_version="1.3.3",
            )
            sanitized = manager._sanitize_data(
                {
                    "api_key": "secret",
                    "session_list": ["qq:FriendMessage:12345"],
                    "admin_users": ["10001"],
                    "proactive_prompt": "不要上传",
                    "persona_id": "麦麦",
                    "nested": {
                        "token": "token-value",
                        "path": r"C:\Users\alice\private.txt",
                    },
                }
            )
            self.assertEqual("<FILTERED>", sanitized["api_key"])
            self.assertEqual({"count": 1}, sanitized["session_list"])
            self.assertEqual({"count": 1}, sanitized["admin_users"])
            self.assertEqual("<FILTERED_PROMPT>", sanitized["proactive_prompt"])
            self.assertEqual("<FILTERED_PERSONA>", sanitized["persona_id"])
            self.assertEqual("<FILTERED>", sanitized["nested"]["token"])
            self.assertTrue(sanitized["nested"]["path"].startswith("<USER_HOME>"))
            self.assertNotIn("alice", sanitized["nested"]["path"])
            self.assertNotIn("12345", json.dumps(sanitized, ensure_ascii=False))

            rate_limited = FakeHTTPSession(status=429, payload={})
            manager._session = rate_limited
            self.assertFalse(await manager.track("startup", {}))
            self.assertGreater(manager._rate_limited_until, time.monotonic())
            self.assertEqual(1, len(manager._backlog))

            manager._rate_limited_until = 0
            connection_failed = FakeHTTPSession(
                error=aiohttp.ClientConnectionError("offline")
            )
            manager._session = connection_failed
            self.assertFalse(await manager.track("heartbeat", {}))
            self.assertGreater(manager._rate_limited_until, time.monotonic())
            self.assertEqual(2, len(manager._backlog))

            manager._rate_limited_until = 0
            manager._backlog.clear()
            manager._feature_buffer = [manager._event("feature", {"feature": "test"})]
            flushed = FakeHTTPSession(status=200, payload={})
            manager._session = flushed
            await manager.close()
            self.assertEqual(1, len(flushed.posts))
            batch = flushed.posts[0]["kwargs"]["json"]["batch"]
            self.assertEqual(["feature"], [event["event"] for event in batch])
            self.assertTrue(flushed.closed)
            self.assertTrue(manager._closed)


if __name__ == "__main__":
    unittest.main()

"""调度门禁、生成期间打断、群沉默和发送降级测试。"""

from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path

from .support import (
    friend_stream,
    group_stream,
    incoming_message,
    isolated_config,
    make_plugin,
)


class SchedulerBehaviourTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_silence_expiry_triggers_once(self) -> None:
        stream = group_stream("20001")
        config = isolated_config(
            {
                "group_settings": {
                    "enable": True,
                    "session_list": ["qq:20001:group"],
                    "group_idle_trigger_minutes": 1,
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "max_unanswered_times": 0,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "群里有人吗？"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None
            await runtime.data.patch(
                stream["stream_id"],
                group_silence_baseline=time.time() - 120,
            )
            await runtime.scheduler.schedule_group_silence(stream["stream_id"])

            for _ in range(50):
                if context.send.texts:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual([("群里有人吗？", stream["stream_id"])], context.send.texts)
            for _ in range(50):
                if runtime.scheduler.has_job(stream["stream_id"], "group"):
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(runtime.scheduler.has_job(stream["stream_id"], "group"))
            await asyncio.sleep(0.05)
            self.assertEqual(1, len(context.send.texts))
            await plugin.on_unload()

    async def test_message_during_generation_discards_result(self) -> None:
        stream = friend_stream("10001")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10001:private"],
                    "schedule_settings": {"enable_quiet_hours": False},
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "你最近怎么样？"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None

            async def receive_during_generation() -> None:
                await runtime.handle_incoming(incoming_message(stream, text="我突然来了"))

            context.llm.before_generate = receive_during_generation
            sent = await runtime.engine.run(stream["stream_id"], source="test_discard")
            self.assertFalse(sent)
            self.assertEqual([], context.send.texts)
            self.assertTrue(runtime.scheduler.has_job(stream["stream_id"], "proactive"))
            await plugin.on_unload()

    async def test_unanswered_limit_blocks_send(self) -> None:
        stream = friend_stream("10003")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10003:private"],
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "max_unanswered_times": 2,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "不应发送"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None
            await runtime.data.patch(stream["stream_id"], unanswered_count=2)
            sent = await runtime.engine.run(stream["stream_id"], source="limit_test")
            self.assertFalse(sent)
            self.assertEqual([], context.send.texts)
            allowed, reason = await runtime.scheduler.gate(
                stream["stream_id"],
                await runtime.sessions.get_session_config(stream["stream_id"]) or {},
            )
            self.assertFalse(allowed)
            self.assertIn("未回复上限", reason)
            await plugin.on_unload()

    async def test_quiet_hours_reschedules_instead_of_sending(self) -> None:
        stream = friend_stream("10004")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10004:private"],
                    "schedule_settings": {
                        "enable_quiet_hours": True,
                        "quiet_hours": "0-24",
                        "min_interval_minutes": 30,
                        "max_interval_minutes": 30,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "不应在免打扰时段发送"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            self.assertIsNotNone(runtime)
            assert runtime is not None
            sent = await runtime.engine.run(stream["stream_id"], source="quiet_test")
            self.assertFalse(sent)
            self.assertEqual([], context.send.texts)
            self.assertTrue(runtime.scheduler.has_job(stream["stream_id"], "proactive"))
            await plugin.on_unload()


class SenderBehaviourTests(unittest.IsolatedAsyncioTestCase):
    async def test_segmented_send_and_tts_text_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(Path(raw_dir))
            await plugin.on_load()
            self.assertIsNotNone(plugin.runtime)
            runtime = plugin.runtime
            assert runtime is not None
            session_config = {
                "segmented_reply_settings": {
                    "enable": True,
                    "words_count_threshold": 200,
                    "split_mode": "分段词",
                    "split_words": ["。", "！"],
                    "interval_method": "随机",
                    "interval": "0,0",
                },
                "tts_settings": {
                    "enable_tts": True,
                    "provider_mode": "OpenAI 兼容接口",
                    "tts_base_url": "",
                    "always_send_text": True,
                },
            }
            sent, count = await runtime.sender.send(
                "qq:10001:private",
                "第一句。第二句！",
                session_config,
            )
            self.assertTrue(sent)
            self.assertEqual(2, count)
            self.assertEqual(
                [
                    ("第一句。", "qq:10001:private"),
                    ("第二句！", "qq:10001:private"),
                ],
                context.send.texts,
            )
            self.assertEqual([], context.send.customs)
            await plugin.on_unload()


if __name__ == "__main__":
    unittest.main()

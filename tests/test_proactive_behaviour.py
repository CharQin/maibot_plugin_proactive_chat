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
            self.assertEqual(2, len(context.send.text_kwargs))
            self.assertTrue(context.send.text_kwargs[0].get("sync_to_maisaka_history"))
            self.assertEqual("proactive_chat", context.send.text_kwargs[0].get("maisaka_source_kind"))

            # threshold=0 表示不设上限，仍应分段发送。
            context.send.texts.clear()
            zero_threshold_cfg = {
                "segmented_reply_settings": {
                    "enable": True,
                    "words_count_threshold": 0,
                    "split_mode": "分段词",
                    "split_words": ["。"],
                    "interval_method": "随机",
                    "interval": "0，0",
                },
                "tts_settings": {"enable_tts": False},
            }
            sent_zero, count_zero = await runtime.sender.send(
                "qq:10001:private",
                "第一段。第二段。",
                zero_threshold_cfg,
            )
            self.assertTrue(sent_zero)
            self.assertEqual(2, count_zero)
            await plugin.on_unload()


class PersonaPromptAndBugfixTests(unittest.IsolatedAsyncioTestCase):
    async def test_persona_matches_maibot_replyer_and_respects_scene(self) -> None:
        private_stream = friend_stream("10011")
        group = group_stream("20011")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10011:private"],
                    "context_settings": {"source_mode": "对话历史"},
                    "schedule_settings": {"enable_quiet_hours": False},
                },
                "group_settings": {
                    "enable": True,
                    "session_list": ["qq:20011:group"],
                    "context_settings": {"source_mode": "平台聊天流水"},
                    "schedule_settings": {"enable_quiet_hours": False},
                },
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[private_stream, group],
                llm_response={"content": "今天天气不错呀"},
            )
            context.config.values["bot.nickname"] = "艾拉"
            context.config.values["bot.alias_names"] = ["小艾拉", "艾拉酱"]
            await plugin.on_load()
            runtime = plugin.runtime
            assert runtime is not None

            sent_priv = await runtime.engine.run(private_stream["stream_id"], source="test_priv")
            self.assertTrue(sent_priv)
            self.assertEqual("replyer", context.llm.calls[0].get("task_name"))
            priv_sys = context.llm.prompts[0][0]["content"]
            priv_user = context.llm.prompts[0][1]["content"]
            self.assertIn("你的名字是艾拉，也有人叫你小艾拉,艾拉酱。", priv_sys)
            self.assertIn("友善、自然", priv_sys)
            self.assertIn("平时说话轻松自然", priv_sys)
            self.assertIn("这是私聊专属提示词", priv_sys)
            self.assertNotIn("这是群聊专属提示词", priv_sys)
            self.assertIn("简短口语化", priv_sys)
            # 对话历史模式使用编辑后的主动消息提示词，不再重复塞入平台流水系统任务。
            self.assertIn("回复不必是问句", priv_user)
            self.assertNotIn("[系统任务：私聊主动对话]", priv_user)

            sent_grp = await runtime.engine.run(group["stream_id"], source="test_grp")
            self.assertTrue(sent_grp)
            grp_sys = context.llm.prompts[1][0]["content"]
            self.assertIn("这是群聊专属提示词", grp_sys)
            self.assertNotIn("这是私聊专属提示词", grp_sys)
            await plugin.on_unload()

    async def test_llm_fallbacks_when_replyer_missing(self) -> None:
        stream = friend_stream("10012")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10012:private"],
                    "schedule_settings": {"enable_quiet_hours": False},
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(Path(raw_dir), config=config, streams=[stream])
            context.llm.available_models = {}

            def responder(kwargs: dict) -> dict:
                if kwargs.get("task_name") == "replyer":
                    return {"success": False, "error": "未找到名为 `replyer` 的模型配置"}
                return {"success": True, "response": "<think>内部思考</think>回退成功啦"}

            context.llm.responder = responder
            await plugin.on_load()
            runtime = plugin.runtime
            assert runtime is not None

            sent = await runtime.engine.run(stream["stream_id"], source="test_fallback")
            self.assertTrue(sent)
            self.assertEqual([("回退成功啦", stream["stream_id"])], context.send.texts)
            await plugin.on_unload()

    async def test_auto_trigger_does_not_loop_and_unanswered_limit_pauses_refresh(self) -> None:
        stream = friend_stream("10013")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10013:private"],
                    "auto_trigger_settings": {
                        "enable_auto_trigger": True,
                        "auto_trigger_after_minutes": 1,
                    },
                    "schedule_settings": {
                        "enable_quiet_hours": False,
                        "max_unanswered_times": 1,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "发一条自动消息"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            assert runtime is not None

            await runtime.data.patch(
                stream["stream_id"],
                auto_trigger_baseline=time.time() - 120,
                auto_trigger_completed_baseline=0.0,
            )
            await runtime.scheduler.schedule_auto_trigger(stream["stream_id"], reset_baseline=False)
            for _ in range(50):
                if context.send.texts:
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(1, len(context.send.texts))

            # 达到未回复上限且本轮自动触发已完成后，定时刷新不应补建任何任务。
            scheduled = await runtime.refresh_configured_sessions()
            self.assertEqual(0, scheduled)
            self.assertFalse(runtime.scheduler.has_job(stream["stream_id"], "auto"))
            self.assertFalse(runtime.scheduler.has_job(stream["stream_id"], "proactive"))
            await plugin.on_unload()

    async def test_after_send_detects_serialized_group_message_and_resets_silence(self) -> None:
        stream = group_stream("20014")
        config = isolated_config(
            {
                "group_settings": {
                    "enable": True,
                    "session_list": ["qq:20014:group"],
                    "group_idle_trigger_minutes": 10,
                    "schedule_settings": {"enable_quiet_hours": False},
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, _context = make_plugin(Path(raw_dir), config=config, streams=[stream])
            await plugin.on_load()
            runtime = plugin.runtime
            assert runtime is not None
            old_baseline = time.time() - 500
            await runtime.data.patch(stream["stream_id"], group_silence_baseline=old_baseline)

            # 模拟真实 MaiBot send_service.after_send 序列化的 SessionMessage（不含 is_group_session）。
            serialized_group_msg = {
                "session_id": stream["stream_id"],
                "platform": "qq",
                "account_id": "bot-account",
                "scope": "group",
                "message_info": {
                    "user_info": {"user_id": "bot-account", "user_nickname": "麦麦"},
                    "group_info": {"group_id": "20014", "group_name": "测试群20014"},
                },
            }
            await plugin.after_send(message=serialized_group_msg, sent=True)
            data = await runtime.data.get(stream["stream_id"])
            self.assertGreater(float(data.get("group_silence_baseline", 0.0)), old_baseline)
            self.assertTrue(runtime.scheduler.has_job(stream["stream_id"], "group"))
            await plugin.on_unload()

    async def test_manual_trigger_bypasses_quiet_hours_and_command_does_not_reset_unanswered(self) -> None:
        stream = friend_stream("10015")
        config = isolated_config(
            {
                "friend_settings": {
                    "enable": True,
                    "session_list": ["qq:10015:private"],
                    "schedule_settings": {
                        "enable_quiet_hours": True,
                        "quiet_hours": "0-24",
                        "max_unanswered_times": 1,
                    },
                }
            }
        )
        with tempfile.TemporaryDirectory() as raw_dir:
            plugin, context = make_plugin(
                Path(raw_dir),
                config=config,
                streams=[stream],
                llm_response={"content": "手动测试消息"},
            )
            await plugin.on_load()
            runtime = plugin.runtime
            assert runtime is not None
            await runtime.data.patch(stream["stream_id"], unanswered_count=1)

            # 管理员在会话内发送 /主动消息状态 不应重置 unanswered_count。
            await plugin.incoming(message=incoming_message(stream, text="/主动消息状态"))
            data = await runtime.data.get(stream["stream_id"])
            self.assertEqual(1, data.get("unanswered_count"))

            # 手动触发应绕过免打扰和未回复上限并成功发送。
            ok, msg = await runtime.engine.manual_trigger_detail(stream["stream_id"])
            self.assertTrue(ok)
            self.assertEqual("主动消息已发送", msg)
            self.assertEqual([("手动测试消息", stream["stream_id"])], context.send.texts)
            await plugin.on_unload()


if __name__ == "__main__":
    unittest.main()

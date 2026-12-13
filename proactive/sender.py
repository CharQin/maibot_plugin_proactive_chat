"""主动消息发送、分段与语音降级。"""

from __future__ import annotations

import asyncio
import math
import random
import re
from typing import Any, Callable

from maibot_sdk.context import PluginContext

from .tts import TTSService


class SenderService:
    """把生成文本安全地发送到 MaiBot 聊天流，并同步到 Maisaka 对话上下文。"""

    def __init__(self, ctx: PluginContext, tts: TTSService) -> None:
        self.ctx = ctx
        self.tts = tts

    @staticmethod
    def _split_mode(settings: dict[str, Any]) -> str:
        mode = str(settings.get("split_mode") or "正则表达式")
        return "words" if mode == "分段词" else "regex"

    @staticmethod
    def _cleanup_pattern(settings: dict[str, Any]) -> re.Pattern[str] | None:
        if not settings.get("enable_content_cleanup"):
            return None
        rule = str(settings.get("content_cleanup_rule") or "")
        if not rule:
            return None
        try:
            return re.compile(rule)
        except re.error:
            return None

    def split_text(self, text: str, settings: dict[str, Any]) -> list[str]:
        text = str(text or "").strip()
        if not text:
            return []
        cleanup = self._cleanup_pattern(settings)
        mode = self._split_mode(settings)
        if mode == "words":
            split_words = settings.get("split_words") or ["。", "？", "！", "~", "…"]
            words = [str(word) for word in split_words if str(word)]
            if not words:
                segments = [text]
            else:
                pattern = re.compile(
                    r".*?(?:" + "|".join(re.escape(word) for word in sorted(words, key=len, reverse=True)) + r")|.+$",
                    re.DOTALL,
                )
                segments = pattern.findall(text)
        else:
            raw_pattern = str(settings.get("regex") or r".*?[。？！~…\n]+|.+$")
            try:
                segments = re.findall(raw_pattern, text, re.DOTALL | re.MULTILINE)
            except re.error:
                segments = re.findall(r".*?[。？！~…\n]+|.+$", text, re.DOTALL | re.MULTILINE)
        result: list[str] = []
        for segment in segments:
            value = str(segment)
            if cleanup:
                value = cleanup.sub("", value)
            value = value.strip()
            if value:
                result.append(value)
        if result:
            return result
        fallback = cleanup.sub("", text).strip() if cleanup else text
        return [fallback or text]

    async def interval(self, text: str, settings: dict[str, Any]) -> float:
        method = str(settings.get("interval_method") or "对数计算")
        if method == "随机":
            raw = str(settings.get("interval") or "1.5, 3.5").replace("，", ",").replace(" ", "")
            try:
                values = [float(item) for item in raw.split(",")]
                if len(values) != 2:
                    values = [1.5, 3.5]
            except (TypeError, ValueError):
                values = [1.5, 3.5]
            low, high = sorted(values)
            return random.uniform(max(0.0, low), max(0.0, high))
        try:
            base = float(settings.get("log_base") or 1.8)
        except (TypeError, ValueError):
            base = 1.8
        if base <= 1:
            base = 1.8
        word_count = len(text.split()) if all(ord(ch) < 128 for ch in text) else sum(ch.isalnum() for ch in text)
        value = math.log(max(1, word_count) + 1, base)
        return random.uniform(value, value + 0.5)

    def _segments(self, text: str, config: dict[str, Any]) -> list[str]:
        settings = config.get("segmented_reply_settings", {})
        if not isinstance(settings, dict) or not settings.get("enable"):
            return [text]
        try:
            threshold = int(settings.get("words_count_threshold", 80))
        except (TypeError, ValueError):
            threshold = 80
        # threshold == 0 表示不设上限，始终按规则分段；> 0 时超过该字数保持整条发送。
        if threshold > 0 and len(text) > threshold:
            return [text]
        return self.split_text(text, settings)

    async def send(
        self,
        stream_id: str,
        text: str,
        config: dict[str, Any],
        *,
        terminating: Callable[[], bool] | None = None,
        on_sending: Callable[[bool], None] | None = None,
    ) -> tuple[bool, int]:
        """发送一条主动消息，返回 (是否至少成功一条, 成功分段数)。"""

        text = str(text or "").strip()
        if not text:
            return False, 0
        if terminating and terminating():
            return False, 0
        segments = self._segments(text, config)
        tts_settings = config.get("tts_settings", {})
        if not isinstance(tts_settings, dict):
            tts_settings = {}
        send_text = bool(tts_settings.get("always_send_text", True))
        success_count = 0
        for index, segment in enumerate(segments):
            if terminating and terminating():
                break
            if index > 0:
                seg_settings = config.get("segmented_reply_settings", {})
                if isinstance(seg_settings, dict):
                    await asyncio.sleep(await self.interval(segment, seg_settings))
            if terminating and terminating():
                break
            if on_sending:
                on_sending(True)
            voice_sent = False
            try:
                voice = await self.tts.synthesize(segment, tts_settings)
                if voice:
                    try:
                        voice_sent = bool(
                            await self.ctx.send.custom(
                                "voice",
                                voice,
                                stream_id,
                                processed_plain_text=segment,
                                sync_to_maisaka_history=not send_text,
                                maisaka_source_kind="proactive_chat",
                            )
                        )
                    except Exception as exc:
                        self.ctx.logger.warning(f"发送语音失败，降级为文本: {exc}")
                if not voice_sent or send_text:
                    sent = bool(
                        await self.ctx.send.text(
                            segment,
                            stream_id,
                            sync_to_maisaka_history=True,
                            maisaka_source_kind="proactive_chat",
                        )
                    )
                    if sent:
                        success_count += 1
                elif voice_sent:
                    success_count += 1
            except Exception as exc:
                self.ctx.logger.error(f"发送主动消息分段失败: {exc}")
            finally:
                if on_sending:
                    on_sending(False)
        return success_count > 0, success_count


__all__ = ["SenderService"]

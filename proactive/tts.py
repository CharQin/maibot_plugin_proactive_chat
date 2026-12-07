"""外部 OpenAI 兼容 TTS 调用。"""

from __future__ import annotations

import base64
from typing import Any

from maibot_sdk.context import PluginContext


class TTSService:
    """生成语音 Base64；任何失败都返回 None，由发送层降级文本。"""

    def __init__(self, ctx: PluginContext) -> None:
        self.ctx = ctx

    @staticmethod
    def _is_enabled(settings: dict[str, Any]) -> bool:
        return bool(settings.get("enable_tts")) and str(settings.get("provider_mode") or "") == "OpenAI 兼容接口"

    async def synthesize(self, text: str, settings: dict[str, Any]) -> str | None:
        if not text.strip() or not self._is_enabled(settings):
            return None
        base_url = str(settings.get("tts_base_url") or "").strip().rstrip("/")
        if not base_url:
            self.ctx.logger.info("语音合成已开启但未配置接口地址，自动降级为文本。")
            return None
        endpoint = base_url if base_url.endswith("/audio/speech") else f"{base_url}/audio/speech"
        payload = {
            "model": str(settings.get("tts_model") or "tts-1"),
            "input": text,
            "voice": str(settings.get("tts_voice") or "alloy"),
            "response_format": str(settings.get("tts_response_format") or "wav"),
            "speed": float(settings.get("tts_speed") or 1.0),
        }
        headers = {"Content-Type": "application/json"}
        api_key = str(settings.get("tts_api_key") or "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            import aiohttp
        except ImportError:
            self.ctx.logger.warning("未安装 aiohttp，语音合成不可用，已降级为文本。")
            return None
        timeout = max(5, int(settings.get("tts_timeout_seconds") or 60))
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
                async with session.post(endpoint, json=payload, headers=headers) as response:
                    if response.status >= 400:
                        body = await response.text()
                        self.ctx.logger.warning(
                            f"语音合成接口返回 {response.status}: {body[:300]}"
                        )
                        return None
                    audio = await response.read()
                    if not audio:
                        self.ctx.logger.warning("语音合成接口返回空音频，已降级为文本。")
                        return None
                    return base64.b64encode(audio).decode("ascii")
        except Exception as exc:
            self.ctx.logger.warning(f"语音合成失败，已降级为文本: {exc}")
            return None


__all__ = ["TTSService"]

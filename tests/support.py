"""测试用 MaiBot 上下文和配置工厂。"""

from __future__ import annotations

import copy
import importlib.util
import socket
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "maibot_proactive_chat_test"


def load_package():
    """把带连字符的插件目录加载为可相对导入的测试包。"""

    if PACKAGE_NAME in sys.modules:
        return sys.modules[PACKAGE_NAME]
    spec = importlib.util.spec_from_file_location(
        PACKAGE_NAME,
        ROOT / "__init__.py",
        submodule_search_locations=[str(ROOT)],
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载主动消息插件包")
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE_NAME] = module
    spec.loader.exec_module(module)
    return module


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def isolated_config(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    package = load_package()
    config = package.ProactiveChatPlugin.build_default_config()
    config = deep_merge(
        config,
        {
            "web_admin": {"enabled": False},
            "notification_settings": {"enabled": False},
            "telemetry_config": {"enabled": False},
        },
    )
    if overrides:
        config = deep_merge(config, overrides)
    return config


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def friend_stream(
    user_id: str = "10001",
    *,
    stream_id: str | None = None,
    platform: str = "qq",
) -> dict[str, Any]:
    return {
        "stream_id": stream_id or f"{platform}:{user_id}:private",
        "platform": platform,
        "chat_type": "private",
        "is_group_session": False,
        "user_id": user_id,
        "user_nickname": f"用户{user_id}",
    }


def group_stream(
    group_id: str = "20001",
    *,
    stream_id: str | None = None,
    platform: str = "qq",
) -> dict[str, Any]:
    return {
        "stream_id": stream_id or f"{platform}:{group_id}:group",
        "platform": platform,
        "chat_type": "group",
        "is_group_session": True,
        "group_id": group_id,
        "group_name": f"测试群{group_id}",
    }


class FakeLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _record(self, level: str, message: Any, *args: Any, **kwargs: Any) -> None:
        del kwargs
        try:
            text = str(message) % args if args else str(message)
        except Exception:
            text = str(message)
        self.records.append((level, text))

    def debug(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._record("debug", message, *args, **kwargs)

    def info(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._record("info", message, *args, **kwargs)

    def warning(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._record("warning", message, *args, **kwargs)

    def error(self, message: Any, *args: Any, **kwargs: Any) -> None:
        self._record("error", message, *args, **kwargs)


class FakeSend:
    def __init__(self) -> None:
        self.texts: list[tuple[str, str]] = []
        self.text_kwargs: list[dict[str, Any]] = []
        self.customs: list[tuple[str, Any, str]] = []
        self.custom_kwargs: list[dict[str, Any]] = []
        self.text_result = True
        self.custom_result = True

    async def text(self, text: str, stream_id: str, **kwargs: Any) -> bool:
        self.texts.append((str(text), str(stream_id)))
        self.text_kwargs.append(copy.deepcopy(kwargs))
        return bool(self.text_result)

    async def custom(
        self,
        custom_type: str,
        data: Any,
        stream_id: str,
        **kwargs: Any,
    ) -> bool:
        self.customs.append((custom_type, data, stream_id))
        self.custom_kwargs.append(copy.deepcopy(kwargs))
        return bool(self.custom_result)


class FakeChat:
    def __init__(self, context: "FakeContext") -> None:
        self.context = context

    async def open_session(self, **kwargs: Any) -> dict[str, Any]:
        platform = str(kwargs.get("platform") or "qq")
        if kwargs.get("chat_type") == "group":
            stream = group_stream(str(kwargs.get("group_id") or ""), platform=platform)
        else:
            stream = friend_stream(str(kwargs.get("user_id") or ""), platform=platform)
        self.context.streams.append(stream)
        return {"success": True, "stream": stream}


class FakeLLM:
    def __init__(self, response: Any = None) -> None:
        self.response = response if response is not None else {"content": "你好呀"}
        self.prompts: list[Any] = []
        self.calls: list[dict[str, Any]] = []
        self.available_models: dict[str, Any] = {
            "replyer": {"model_list": ["test-reply-model"]},
            "utils": {"model_list": ["test-utils-model"]},
        }
        self.before_generate = None
        self.responder = None

    async def get_available_models(self) -> dict[str, Any]:
        return copy.deepcopy(self.available_models)

    async def generate(self, **kwargs: Any) -> Any:
        self.prompts.append(copy.deepcopy(kwargs.get("prompt")))
        self.calls.append(copy.deepcopy(kwargs))
        if self.before_generate is not None:
            result = self.before_generate()
            if hasattr(result, "__await__"):
                await result
        if self.responder is not None:
            return copy.deepcopy(self.responder(kwargs))
        return copy.deepcopy(self.response)


class FakeConfig:
    def __init__(self) -> None:
        self.values: dict[str, Any] = {
            "bot.nickname": "麦麦",
            "bot.alias_names": ["小麦", "麦宝"],
        }

    async def get(self, key: str, default: Any = None) -> Any:
        return copy.deepcopy(self.values.get(key, default))


class FakePersonality:
    def __init__(self) -> None:
        self.profiles = [
            {
                "name": "麦麦",
                "personality": "友善、自然",
                "behavior_style": "平时说话轻松自然",
                "reply_style": "简短口语化",
                "multiple_reply_style": [],
                "multiple_probability": 0.0,
                "group_chat_prompt": "这是群聊专属提示词",
                "private_chat_prompts": "这是私聊专属提示词",
            }
        ]

    async def list(self) -> dict[str, Any]:
        return {"profiles": copy.deepcopy(self.profiles)}

    async def get_current(self) -> dict[str, Any]:
        return copy.deepcopy(self.profiles[0])


class FakeComponent:
    def __init__(self) -> None:
        self.reloaded: list[str] = []

    async def reload_plugin(self, plugin_id: str) -> bool:
        self.reloaded.append(str(plugin_id))
        return True


class FakeContext:
    def __init__(
        self,
        data_dir: Path,
        *,
        streams: list[dict[str, Any]] | None = None,
        messages: list[dict[str, Any]] | None = None,
        llm_response: Any = None,
    ) -> None:
        self.paths = SimpleNamespace(data_dir=data_dir, runtime_dir=data_dir / "runtime")
        self.paths.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.logger = FakeLogger()
        self.plugin_id = "local.maibot-proactive-chat"
        self.streams = [copy.deepcopy(item) for item in (streams or [])]
        self.messages = [copy.deepcopy(item) for item in (messages or [])]
        self.send = FakeSend()
        self.chat = FakeChat(self)
        self.llm = FakeLLM(llm_response)
        self.config = FakeConfig()
        self.personality = FakePersonality()
        self.component = FakeComponent()
        self.capability_calls: list[tuple[str, dict[str, Any]]] = []

    async def call_capability(self, name: str, **kwargs: Any) -> Any:
        self.capability_calls.append((name, copy.deepcopy(kwargs)))
        if name == "config.get":
            key = str(kwargs.get("key") or "")
            default = kwargs.get("default")
            return {"success": True, "value": await self.config.get(key, default)}
        if name == "llm.get_available_models":
            return {"success": True, "models": await self.llm.get_available_models()}
        if name == "chat.get_all_streams":
            return {"streams": copy.deepcopy(self.streams)}
        if name == "chat.get_group_streams":
            return {
                "streams": [
                    copy.deepcopy(item)
                    for item in self.streams
                    if item.get("is_group_session")
                ]
            }
        if name == "chat.get_private_streams":
            return {
                "streams": [
                    copy.deepcopy(item)
                    for item in self.streams
                    if not item.get("is_group_session")
                ]
            }
        if name == "message.get_recent":
            return {"messages": copy.deepcopy(self.messages)}
        raise ValueError(f"测试上下文未实现能力: {name}")


def make_plugin(
    data_dir: Path,
    *,
    config: dict[str, Any] | None = None,
    streams: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
    llm_response: Any = None,
):
    package = load_package()
    context = FakeContext(
        data_dir,
        streams=streams,
        messages=messages,
        llm_response=llm_response,
    )
    plugin = package.ProactiveChatPlugin()
    plugin._set_context(context)
    plugin.set_plugin_config(config or isolated_config())
    return plugin, context


def incoming_message(
    stream: dict[str, Any],
    *,
    text: str = "你好",
    user_id: str | None = None,
) -> dict[str, Any]:
    is_group = bool(stream.get("is_group_session"))
    user_id = user_id or str(stream.get("user_id") or "90001")
    info: dict[str, Any] = {
        "user_info": {
            "user_id": user_id,
            "user_nickname": "测试用户",
            "user_cardname": "测试用户",
        },
        "group_info": {
            "group_id": str(stream.get("group_id") or ""),
            "group_name": str(stream.get("group_name") or ""),
        }
        if is_group
        else None,
    }
    return {
        "session_id": stream["stream_id"],
        "platform": stream.get("platform"),
        "account_id": "bot-account",
        "scope": "group" if is_group else "private",
        "processed_plain_text": text,
        "message_info": info,
    }

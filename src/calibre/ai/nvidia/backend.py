#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

# NVIDIA account management and API keys: https://build.nvidia.com
# Free API keys are rate limited, to about 40 requests per minute.

# Docs:
# Chat API (OpenAI compatible): https://docs.api.nvidia.com/nim/reference/llm-apis
# Structured generation: https://docs.nvidia.com/nim/large-language-models/latest/structured-generation.html
# Models list API: https://integrate.api.nvidia.com/v1/models (needs no API key)

import json
import os
import re
from functools import lru_cache
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.error import HTTPError
from urllib.request import Request

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from calibre.ai.nvidia.config import ConfigWidget
else:
    ConfigWidget = object

from calibre.ai import ChatMessage, ChatMessageType, ChatResponse, NoAPIKey, ResultBlocked, ResultBlockReason, StructuredOutputResult
from calibre.ai.nvidia import NvidiaAI
from calibre.ai.prefs import decode_secret, pref_for_provider
from calibre.ai.structured import (
    OnText,
    develop_structured_output,
    strict_json_schema,
    structured_output_from_chat,
    structured_output_with_error_handler,
    system_prompt_for_schema,
)
from calibre.ai.utils import chat_with_error_handler, develop_text_chat, get_cached_resource, read_streaming_response
from calibre.constants import cache_dir

module_version = 1  # needed for live updates
API_BASE_URL = 'https://integrate.api.nvidia.com/v1'
MODELS_URL = f'{API_BASE_URL}/models'
CHAT_URL = f'{API_BASE_URL}/chat/completions'

# The models list API returns only model ids, so models that cannot be used
# for chat, such as embedding, safety classification and detection models,
# have to be recognized by their names.
NON_CHAT_MODEL_MARKERS = (
    'embed',
    'retriever',
    'rerank',
    'safety',
    'guard',
    'topic-control',
    'detector',
    'pii',
    'clip',
    'reward',
    'translate',
    'starcoder',
    'decider',
    'calibration',
    'parse',
    'ocr',
)
# The maximum size, in billions of parameters, of the models used for the
# medium and low model choice strategies.
MAX_SIZE_FOR_STRATEGY = {'medium': 150, 'low': 40}


def pref(key: str, defval: Any = None) -> Any:  # ruff: ignore[any-type]
    return pref_for_provider(NvidiaAI.name, key, defval)


def api_key() -> str:
    return pref('api_key')


def is_ready_for_use() -> bool:
    return bool(api_key())


def decoded_api_key() -> str:
    ans = api_key()
    if not ans:
        raise NoAPIKey('API key required for NVIDIA')
    return decode_secret(ans)


@lru_cache(2)
def headers() -> tuple[tuple[str, str], ...]:
    return (
        ('Authorization', f'Bearer {decoded_api_key()}'),
        ('Content-Type', 'application/json'),
        ('Accept', 'text/event-stream'),
    )


def parse_size(token: str) -> float:
    # The size in billions of parameters from an id component such as 30b,
    # 1t or e4b, or zero if it is not a size. Components such as a3b, the
    # number of active parameters in mixture of experts models, are ignored.
    if m := re.fullmatch(r'e?(\d+(?:\.\d+)?)([mbt])', token):
        return float(m.group(1)) * {'m': 0.001, 'b': 1, 't': 1000}[m.group(2)]
    return 0


class Model(NamedTuple):
    id: str
    owner: str
    name: str  # the id without the owner prefix
    size: float  # billions of parameters, zero if unknown
    version: float  # version of the model family, zero if unknown

    @classmethod
    def from_dict(cls, x: dict[str, Any]) -> Model:
        mid = x['id']
        name = mid.partition('/')[2] or mid
        parts = name.split('-')
        size = max((parse_size(p) for p in parts), default=0)
        version = 0.0
        for p in parts[1:]:
            if re.fullmatch(r'\d+(?:\.\d+)?', p):
                version = float(p)
                break
        return cls(id=mid, owner=x.get('owned_by') or mid.partition('/')[0], name=name, size=size, version=version)

    @property
    def is_nemotron(self) -> bool:
        return self.name.startswith('nemotron-')


def is_text_model(model: Model) -> bool:
    return not any(x in model.name for x in NON_CHAT_MODEL_MARKERS)


def parse_models_list(data: dict[str, Any]) -> dict[str, Model]:
    ans = {}
    for entry in data.get('data') or ():
        if entry.get('id'):
            m = Model.from_dict(entry)
            ans[m.id] = m
    return ans


@lru_cache(2)
def get_available_models() -> dict[str, Model]:
    cache_loc = os.path.join(cache_dir(), 'ai', f'{NvidiaAI.name}-models-v1.json')
    return parse_models_list(json.loads(get_cached_resource(cache_loc, MODELS_URL)))


def choose_models_by_strategy(models: Iterable[Model]) -> dict[str, Model]:
    # NVIDIA's own Nemotron models are preferred as they are the most likely
    # to remain available, then other models whose size is known, as the
    # models list has no information about cost or capability.
    text_models = tuple(m for m in models if is_text_model(m))
    if not text_models:
        raise ValueError('No NVIDIA models found for automatic model choice')
    candidates = [m for m in text_models if m.is_nemotron and m.size] or [m for m in text_models if m.size]
    if not candidates:
        m = min(text_models, key=lambda m: m.id)
        return {'high': m, 'medium': m, 'low': m}
    candidates.sort(key=lambda m: (m.size, m.version), reverse=True)
    high = candidates[0]
    ans = {'high': high}
    for strategy, max_size in MAX_SIZE_FOR_STRATEGY.items():
        ans[strategy] = next((m for m in candidates if m.size <= max_size), candidates[-1])
    return ans


@lru_cache(2)
def models_by_strategy() -> dict[str, Model]:
    return choose_models_by_strategy(get_available_models().values())


def config_widget() -> ConfigWidget:
    from calibre.ai.nvidia.config import ConfigWidget

    return ConfigWidget()


def save_settings(config_widget: ConfigWidget) -> None:
    config_widget.save_settings()
    headers.cache_clear()


def human_readable_model_name(model_id: str) -> str:
    return model_id


def configured_model_name(for_image: bool = False) -> str:
    if for_image:
        return ''
    try:
        return model_choice_for_text().id
    except Exception:
        return ''


def model_choice_for_text() -> Model:
    if model_id := pref('text_model', ''):
        return get_available_models().get(model_id) or Model.from_dict({'id': model_id})
    m = models_by_strategy()
    return m.get(pref('model_choice_strategy', 'medium')) or m['medium']


def model_for_use_model(use_model: str) -> Model:
    if use_model:
        return get_available_models().get(use_model) or Model.from_dict({'id': use_model})
    return model_choice_for_text()


def chat_request(data: dict[str, Any]) -> Request:
    return Request(CHAT_URL, data=json.dumps(data).encode('utf-8'), headers=dict(headers()), method='POST')


def for_assistant(m: ChatMessage) -> dict[str, Any]:
    role = ChatMessageType.system if m.type is ChatMessageType.developer else m.type
    if role not in (ChatMessageType.assistant, ChatMessageType.system, ChatMessageType.user):
        raise ValueError(f'Unsupported message type: {m.type}')
    return {'role': role.value, 'content': m.query}


def chat_data(messages: Iterable[ChatMessage], model: Model) -> dict[str, Any]:
    return {
        'model': model.id,
        'messages': [for_assistant(m) for m in messages],
        'stream': True,
    }


def as_chat_responses(d: dict[str, Any], model: Model) -> Iterator[ChatResponse]:
    rid = d.get('id') or ''
    for choice in d.get('choices') or ():
        delta = choice.get('delta') or {}
        content = delta.get('content') or ''
        reasoning = delta.get('reasoning_content') or delta.get('reasoning') or ''
        if content or reasoning:
            yield ChatResponse(content=content, reasoning=reasoning, type=ChatMessageType.assistant, id=rid, model=model.id, plugin_name=NvidiaAI.name)
        match choice.get('finish_reason'):
            case 'content_filter':
                yield ChatResponse(exception=ResultBlocked(ResultBlockReason.safety), plugin_name=NvidiaAI.name)
                return
            case 'length':
                yield ChatResponse(exception=ResultBlocked(ResultBlockReason.max_tokens), plugin_name=NvidiaAI.name)
                return
    if d.get('usage'):
        # The model reported in responses can be an internal alias, such as
        # private/nvidia/nemotron-3.5-super-120b-a12b for
        # nvidia/nemotron-3.5-super-vl-120b-a12b, so report the requested
        # model, which is also used for subsequent queries in a conversation.
        yield metadata_response(model.id, rid)


def metadata_response(model_id: str, rid: str = '') -> ChatResponse:
    # NVIDIA does not charge for use of its hosted models
    return ChatResponse(id=rid, has_metadata=True, provider=NvidiaAI.name, model=model_id, plugin_name=NvidiaAI.name)


def stream_chat(data: dict[str, Any], model: Model) -> Iterator[ChatResponse]:
    rq = chat_request(data)
    seen_metadata = False
    for datum in read_streaming_response(rq, NvidiaAI.name):
        for res in as_chat_responses(datum, model):
            seen_metadata = seen_metadata or res.has_metadata
            yield res
            if res.exception:
                return
    if not seen_metadata:  # at least report the model used
        yield metadata_response(model.id)


def text_chat_implementation(messages: Iterable[ChatMessage], use_model: str = '') -> Iterator[ChatResponse]:
    model = model_for_use_model(use_model)
    yield from stream_chat(chat_data(messages, model), model)


def text_chat(messages: Iterable[ChatMessage], use_model: str = '') -> Iterator[ChatResponse]:
    yield from chat_with_error_handler(text_chat_implementation(messages, use_model))


def structured_output_data(prompt: str, schema: type, instructions: str, model: Model, use_guided_json: bool = True) -> dict[str, Any]:
    # The schema is described in the system prompt even when guided decoding
    # is used, as not all hosted models support guided decoding, and those
    # that do produce better output when they know what the fields mean.
    messages = (ChatMessage(type=ChatMessageType.system, query=system_prompt_for_schema(schema, instructions)), ChatMessage(prompt))
    data = chat_data(messages, model)
    if use_guided_json:
        # https://docs.nvidia.com/nim/large-language-models/latest/structured-generation.html
        data['guided_json'] = strict_json_schema(schema)
    return data


def generate_structured_output_implementation(
    prompt: str, schema: type, instructions: str = '', use_model: str = '', on_text: OnText | None = None
) -> StructuredOutputResult:
    model = model_for_use_model(use_model)

    def run(use_guided_json: bool) -> StructuredOutputResult:
        data = structured_output_data(prompt, schema, instructions, model, use_guided_json)
        return structured_output_from_chat(stream_chat(data, model), schema, NvidiaAI.name, on_text)

    try:
        return run(True)
    except HTTPError as e:
        # The request is rejected before any output is produced by models
        # that do not support guided decoding, retry without it.
        if e.code not in (400, 422):
            raise
    return run(False)


def generate_structured_output(prompt: str, schema: type, instructions: str = '', use_model: str = '', on_text: OnText | None = None) -> StructuredOutputResult:
    return structured_output_with_error_handler(lambda: generate_structured_output_implementation(prompt, schema, instructions, use_model, on_text))


def develop(use_model: str = '', msg: str = '') -> None:
    # calibre-debug -c 'from calibre.ai.nvidia.backend import develop; develop()'
    m = (ChatMessage(msg),) if msg else ()
    develop_text_chat(text_chat, use_model, messages=m)


def develop_structured(use_model: str = '', prompt: str = '') -> None:
    # calibre-debug -c 'from calibre.ai.nvidia.backend import develop_structured; develop_structured()'
    develop_structured_output(generate_structured_output, prompt, use_model=use_model)


if __name__ == '__main__':
    develop()

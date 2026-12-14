"""Load generator profiles and credentials from one local TOML file."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib

from wiki_topics import topic_key, topic_name


@dataclass(frozen=True)
class ModelConfig:
    backend: str = 'ollama'
    base_url: str = 'http://127.0.0.1:11434'
    name: str = 'qwen3.5:9b-q8_0'
    context: int = 16384
    timeout: int = 300
    temperature: float = 0.1
    max_output_tokens: int = 4100
    api_key: str = field(default='', repr=False)


@dataclass(frozen=True)
class TelegramConfig:
    source: str = 'auto'
    limit: int = 200
    timeout: int = 25
    session: Path | None = None
    api_id: int = 0
    api_hash: str = field(default='', repr=False)


@dataclass(frozen=True)
class PipelineConfig:
    chunk_chars: int = 22000
    update_chunk_chars: int = 11000
    cards_per_section: int = 15
    output_dir: Path | None = None
    cache_dir: Path | None = None


@dataclass(frozen=True)
class WikiConfig:
    title: str = 'Вики сообщества'
    language: str = 'русский'
    focus: str = ''
    topics: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    model: ModelConfig
    telegram: TelegramConfig
    pipeline: PipelineConfig
    wiki: WikiConfig


def _text(table: dict, key: str, default: str = '') -> str:
    value = table.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f'В config.toml параметр {key} должен быть строкой.')
    return value.strip()


def _number(table: dict, key: str, default: int, minimum: int, maximum: int | None = None) -> int:
    value = table.get(key, default)
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f'В config.toml задано недопустимое значение параметра {key}.')
    return value


def _path(config: Path, value: str) -> Path | None:
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else config.parent / path


def load_config(path: Path) -> Config:
    path = path.expanduser().resolve()
    with path.open('rb') as handle:
        raw = tomllib.load(handle)
    model_defaults = ModelConfig()
    telegram_defaults = TelegramConfig()
    pipeline_defaults = PipelineConfig()
    wiki_defaults = WikiConfig()

    # Profiles from before the TOML sections used a flat set of model parameters.
    sections = any(isinstance(raw.get(key), dict) for key in ('model', 'telegram', 'pipeline', 'wiki'))
    if sections:
        model, telegram, pipeline, wiki = (raw.get(key, {}) for key in ('model', 'telegram', 'pipeline', 'wiki'))
        if not all(isinstance(value, dict) for value in (model, telegram, pipeline, wiki)):
            raise ValueError('Ожидаются секции [model], [telegram], [pipeline] и [wiki].')
    else:
        model, telegram, pipeline, wiki = {**raw, 'name': raw.get('model', model_defaults.name)}, {}, raw, {}

    backend = _text(model, 'backend', model_defaults.backend)
    source = _text(telegram, 'source', telegram_defaults.source)
    if backend not in ('ollama', 'openai') or source not in ('auto', 'web', 'mtproto'):
        raise ValueError('Проверь model.backend и telegram.source в config.toml.')
    temperature = model.get('temperature', model_defaults.temperature)
    if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
        raise ValueError('В config.toml model.temperature должна быть от 0 до 2.')

    name = _text(model, 'name', model_defaults.name)
    language = _text(wiki, 'language', wiki_defaults.language)
    title = _text(wiki, 'title', wiki_defaults.title)
    if not name or not language or not title:
        raise ValueError('Заполни model.name, wiki.language и wiki.title в config.toml.')
    wiki_topics = wiki.get('topics', [])
    if not isinstance(wiki_topics, list):
        raise ValueError('В config.toml параметр wiki.topics должен быть массивом названий.')
    topics = tuple(topic_name(value) for value in wiki_topics)
    if len({topic_key(value) for value in topics}) != len(topics):
        raise ValueError('В config.toml параметр wiki.topics содержит повторяющиеся темы.')

    return Config(
        model=ModelConfig(
            backend=backend,
            base_url=_text(model, 'base_url', default_model_url(backend)),
            name=name,
            context=_number(model, 'context', model_defaults.context, 4096),
            timeout=_number(model, 'timeout', model_defaults.timeout, 1),
            temperature=float(temperature),
            max_output_tokens=_number(model, 'max_output_tokens', model_defaults.max_output_tokens, 256),
            api_key=_text(model, 'api_key') or os.environ.get('WIKI_API_KEY', ''),
        ),
        telegram=TelegramConfig(
            source=source,
            limit=_number(telegram, 'limit', telegram_defaults.limit, 0),
            timeout=_number(telegram, 'timeout', telegram_defaults.timeout, 1),
            session=_path(path, _text(telegram, 'session')),
            api_id=_number(telegram, 'api_id', telegram_defaults.api_id, 0) or _old_api_id(),
            api_hash=_text(telegram, 'api_hash') or os.environ.get('TELEGRAM_API_HASH', ''),
        ),
        pipeline=PipelineConfig(
            chunk_chars=_number(pipeline, 'chunk_chars', pipeline_defaults.chunk_chars, 1000),
            update_chunk_chars=_number(pipeline, 'update_chunk_chars', pipeline_defaults.update_chunk_chars, 1000),
            cards_per_section=_number(pipeline, 'cards_per_section', pipeline_defaults.cards_per_section, 1, 24),
            output_dir=_path(path, _text(pipeline, 'output_dir')),
            cache_dir=_path(path, _text(pipeline, 'cache_dir')),
        ),
        wiki=WikiConfig(title=title, language=language, focus=_text(wiki, 'focus'), topics=topics),
    )


def _old_api_id() -> int:
    value = os.environ.get('TELEGRAM_API_ID', '')
    return int(value) if value.isascii() and value.isdecimal() and len(value) <= 10 else 0


def default_model_url(backend: str) -> str:
    return 'http://127.0.0.1:11434' if backend == 'ollama' else 'http://127.0.0.1:1234/v1'

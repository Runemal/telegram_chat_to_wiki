#!/usr/bin/env python3
"""Build a static, source-linked wiki from a Telegram Desktop export."""

from __future__ import annotations

import argparse
from collections import defaultdict
from html import escape
import json
from pathlib import Path
import re
import sys

from telegram_export import Archive, Message, archive_from, metadata
from telegram_url import archive_from_url, is_telegram_input
from wiki_config import WikiConfig, load_config, default_model_url
from wiki_model import (
    EXTRACT, EXTRACT_SCHEMA, REVIEW, SELECT, SELECT_SCHEMA, SECTIONS, InvalidAnswer, Model, ModelOutputError,
    atomic_text, compact_json, extraction_validator, selection_validator,
)
from wiki_topics import assign_topics


PROJECT = Path(__file__).resolve().parent
SITE_FILES = ('index.html', 'style.css', 'app.js', 'data.js')
MARKER = 'telegram-wiki/1'


def _row(message: Message, text: str, part: int) -> dict:
    row = dict(id=message.id, part=part, date=message.date, author=message.author, text=text)
    if message.reply:
        row['reply_to'] = message.reply
    if message.media:
        row['attachment'] = True
    return row


def _pieces(text: str, limit: int):
    while len(text) > limit:
        cut = text.rfind(' ', limit // 2, limit)
        if cut < 0:
            cut = limit
        yield text[:cut]
        text = text[cut:].lstrip()
    if text:
        yield text


def chunks(archive: Archive, limit: int, selected_topic: int | None, message_ids: set[int] | None = None):
    by_topic = defaultdict(list)
    part_length = min(600, limit // 2)
    for message in archive.normal:
        if (message.text and (selected_topic is None or message.topic == selected_topic)
                and (message_ids is None or message.id in message_ids)):
            for number, part in enumerate(_pieces(message.text, part_length), 1):
                by_topic[message.topic].append(_row(message, part, number))

    def payload(topic, rows, previous):
        primary = {row['id'] for row in rows}
        context = {}
        for row in previous[-3:]:
            if row['id'] not in primary:
                context[row['id']] = row
        for row in rows:
            if len(context) >= 8:
                break
            parent_id = row.get('reply_to')
            if parent_id not in primary and parent_id not in context:
                parent = archive.messages.get(parent_id)
                if parent and not parent.service and parent.text:
                    context[parent.id] = _row(parent, next(_pieces(parent.text, part_length)), 1)
        return dict(group=archive.name, topic_id=topic, topic=archive.topics.get(topic, 'Общая история'),
                    messages=rows, context=list(context.values()))

    for topic, topic_rows in by_topic.items():
        window, previous, size = [], [], 0
        for row in topic_rows:
            length = len(compact_json(row)) + 1
            if window and size + length > limit:
                yield payload(topic, window, previous)
                previous, window, size = window, [], 0
            window.append(row)
            size += length
        if window:
            yield payload(topic, window, previous)


def extract(model: Model, work: list[dict]) -> list[dict]:
    def process(item, remaining_splits=2):
        rows = item['messages']
        try:
            return model.json_call(EXTRACT, item, EXTRACT_SCHEMA, extraction_validator(rows, item['context']))
        except ModelOutputError:
            if len(rows) < 2 or not remaining_splits:
                raise
            split = len(rows) // 2
            first, first_cached = process({**item, 'messages': rows[:split]}, remaining_splits - 1)
            second, second_cached = process({**item, 'messages': rows[split:]}, remaining_splits - 1)
            return first + second, first_cached and second_cached

    found = []
    for index, item in enumerate(work, start=1):
        try:
            cards, cached = process(item)
        except RuntimeError as error:
            raise RuntimeError(f'Порция {index}/{len(work)}, тема #{item["topic_id"]}. {error}') from error
        found.extend(cards)
        cache_label = ' · из кэша' if cached else ''
        print(f'{index}/{len(work)} · тема #{item["topic_id"]} · карточек {len(cards)}{cache_label}', flush=True)
    return found


def _signature(card: dict) -> str:
    return f'{card["category"]}-{card["sources"][0]["id"]}'


def curate(model: Model, found: list[dict], limit: int, archive: Archive) -> list[dict]:
    buckets = {key: {} for key in SECTIONS}
    for card in found:
        slug = _signature(card)
        bucket = buckets[card['category']]
        prior = bucket.get(slug)
        score = (len(card['sources']), len(card['fields']), bool(card['metric']))
        if not prior or score > (len(prior['sources']), len(prior['fields']), bool(prior['metric'])):
            bucket[slug] = dict(id=slug, **card)

    def choose(candidates, amount):
        compact = []
        for card in candidates:
            first = archive.messages[card['sources'][0]['id']]
            compact.append(dict(
                id=card['id'], title=card['title'], lead=card['lead'], status=card['status'],
                author=first.author, topic=archive.topics.get(first.topic, ''),
                tags=card['tags'], ids=[source['id'] for source in card['sources']],
            ))
        by_id = {card['id']: card for card in candidates}
        keep, _ = model.json_call(SELECT, dict(limit=amount, candidates=compact), SELECT_SCHEMA,
                                  selection_validator(set(by_id), amount))
        return [by_id[ident] for ident in keep]

    result = []
    for key, bucket in buckets.items():
        candidates = list(bucket.values())
        original_count = len(candidates)
        while len(candidates) > 24:
            next_round = []
            for start in range(0, len(candidates), 24):
                batch = candidates[start:start + 24]
                next_round.extend(choose(batch, 16) if len(batch) > 16 else batch)
            candidates = next_round
        if len(candidates) > limit:
            candidates = choose(candidates, limit)
        result.extend(candidates)
        print(f'{SECTIONS[key]} · {len(candidates)} из {original_count}', flush=True)
    return result


def review(model: Model, cards: list[dict], archive: Archive, chunk_limit: int) -> list[dict]:
    checked = []
    part_length = min(600, chunk_limit // 2)
    for index, card in enumerate(cards, start=1):
        cited = {(source['id'], source['part']) for source in card['sources']}
        order = {mid: i for i, mid in enumerate(dict.fromkeys(source['id'] for source in card['sources']))}
        rows = []
        for mid in order:
            message = archive.messages[mid]
            rows.extend(_row(message, text, part) for part, text in enumerate(_pieces(message.text, part_length), 1))
        rows.sort(key=lambda row: (row['id'], row['part']) not in cited)
        limited, size = [], 0
        for row in rows:
            length = len(compact_json(row))
            if size + length <= max(6000, chunk_limit):
                limited.append(row)
                size += length
        limited.sort(key=lambda row: (order[row['id']], row['part']))
        subject = dict(category=card['category'], source_id=card['sources'][0]['id'], title_hint=card['title'])
        validator = extraction_validator(limited, [])

        def verify(answer):
            result = validator(answer)
            if len(result) > 1 or (result and (
                result[0]['category'] != card['category']
                or result[0]['sources'][0]['id'] != card['sources'][0]['id']
            )):
                raise InvalidAnswer('Верни максимум одну карточку, сохрани её категорию и ID первого источника.')
            return result

        try:
            result, cached = model.json_call(REVIEW, dict(subject=subject, messages=limited), EXTRACT_SCHEMA, verify)
        except RuntimeError as error:
            raise RuntimeError(f'Сверка карточки {index}/{len(cards)}. {error}') from error
        checked.extend(dict(id=card['id'], **item) for item in result)
        state = 'подтверждена' if result else 'убрана'
        print(f'Сверка {index}/{len(cards)} · {state}' + (' · из кэша' if cached else ''), flush=True)
    return checked


def _site_card(card: dict, archive: Archive) -> dict:
    primary = archive.messages[card['sources'][0]['id']]
    sources = {}
    for source in card['sources']:
        message = archive.messages[source['id']]
        entry = sources.setdefault(source['id'], dict(id=source['id'], label=source['label'], date=message.date,
                                                      author=message.author, quotes=[]))
        entry['quotes'].append(source['quote'])
    related = list(dict.fromkeys(archive.messages[mid].topic for mid in sources))
    return {**card, 'sources': list(sources.values()), 'topics': related, 'topic': primary.topic,
            'author': primary.author, 'date': primary.date, 'links': []}


def _existing_output(output: Path) -> dict | None:
    occupied = [output / file for file in SITE_FILES if (output / file).exists()]
    if not occupied:
        return None
    try:
        site_data = (output / 'data.js').read_text(encoding='utf-8')
        current = json.loads(site_data.removeprefix('window.wikiData = ').strip().removesuffix(';'))
        if current.get('metadata', {}).get('generator') == MARKER:
            return current
    except (OSError, ValueError, AttributeError):
        pass
    raise ValueError(f'В {output} уже есть файлы сайта. Укажи отдельную папку --output.')


def build_site(output: Path, archive: Archive, cards: list[dict], job: dict, profile: WikiConfig | None = None,
               *, wiki_topics: list[str] | None = None) -> None:
    from wiki_update import snapshot

    _existing_output(output)
    updating = (output / 'data.js').exists()
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    stats, topics = metadata(archive)
    stats.update(job, generator=MARKER)
    payload = dict(metadata=stats, topics=topics, cards=[_site_card(card, archive) for card in cards])
    if wiki_topics is not None:
        payload['wikiTopics'] = wiki_topics
    if job['processedChunks'] == job['chunkCount'] and job['selectionTopic'] is None:
        payload['sync'] = snapshot(archive)
    template = (PROJECT / 'site' / 'index.html').read_text(encoding='utf-8')
    values = {
        'CHAT_URL': f'{archive.permalink}/{stats["guide"]}',
        'CHAT_TITLE': archive.name,
        'WIKI_TITLE': (profile or WikiConfig()).title,
    }
    page = re.sub(r'%%(CHAT_URL|CHAT_TITLE|WIKI_TITLE)%%', lambda match: escape(values[match[1]]), template)
    files = {'index.html': page, 'data.js': 'window.wikiData = ' + json.dumps(payload, ensure_ascii=False, indent=2) + ';\n'}
    for asset in ('style.css', 'app.js'):
        files[asset] = (PROJECT / 'site' / asset).read_text(encoding='utf-8')
    order = ('style.css', 'app.js', 'index.html', 'data.js') if updating else (
        'data.js', 'style.css', 'app.js', 'index.html',
    )
    for asset in order:
        atomic_text(output / asset, files[asset], public=True)


def arguments():
    profile_arg = argparse.ArgumentParser(add_help=False)
    local_profile = PROJECT / 'config.toml'
    default_profile = local_profile if local_profile.is_file() else PROJECT / 'config.example.toml'
    profile_arg.add_argument('--config', type=Path, default=default_profile, help='профиль генератора TOML')
    config = load_config(profile_arg.parse_known_args()[0].config)
    defaults = config.model
    pipeline = config.pipeline
    parser = argparse.ArgumentParser(parents=[profile_arg], description='База знаний из экспорта или ссылки Telegram.')
    parser.add_argument('export', help='папка экспорта, messages.html, result.json или ссылка t.me')
    parser.add_argument('--inspect', action='store_true', help='показать охват и число порций без обращения к модели')
    parser.add_argument('--chat-link', help='ссылка на сообщение внутри чата или публичный адрес группы')
    parser.add_argument('--chat', help='ID группы, если result.json содержит общий экспорт аккаунта')
    parser.add_argument('--output', type=Path, default=pipeline.output_dir, help='отдельная папка сайта')
    parser.add_argument('--cache', type=Path, default=pipeline.cache_dir, help='папка для повторного использования ответов модели')
    parser.add_argument('--backend', choices=('ollama', 'openai'), default=defaults.backend)
    parser.add_argument('--base-url', default=None, help='URL сервера; для OpenAI-совместимого обычно заканчивается на /v1')
    parser.add_argument('--model', default=defaults.name, help='имя модели на выбранном сервере')
    parser.add_argument('--context', type=int, default=defaults.context, help='размер окна Ollama')
    parser.add_argument('--chunk-chars', type=int, default=pipeline.chunk_chars, help='примерный размер порции в символах JSON')
    parser.add_argument('--cards-per-section', type=int, default=pipeline.cards_per_section,
                        help='лимит карточек каждого типа материала при начальном отборе')
    parser.add_argument('--timeout', type=int, default=defaults.timeout, help='таймаут одного запроса в секундах')
    parser.add_argument('--topic', type=int, help='просмотреть одну тему по ID; 0 означает общую историю')
    parser.add_argument('--sample', type=int, help='проверить первые N порций, пометив сайт как выборку')
    parser.add_argument('--update', action='store_true', help='дополнить карточки существующей вики')
    parser.add_argument('--baseline-export', type=Path, help='исходный экспорт для первого обновления старой вики')
    parser.add_argument('--recover', type=int, default=0, help='выбрать до N пропущенных источников из кэша')
    parser.add_argument('--recover-id', type=int, action='append', default=[], metavar='ID', help='перечитать указанный старый пост')
    parser.add_argument('--patch', type=Path, help='применить проверенный JSON с ручными дополнениями')
    parser.add_argument('--telegram-source', choices=('auto', 'web', 'mtproto'),
                        help='способ чтения ссылки Telegram, по умолчанию auto')
    parser.add_argument('--limit', type=int, help='число последних сообщений по ссылке, по умолчанию 200. 0 — вся доступная история')
    parser.add_argument('--telegram-session', type=Path, help='локальный файл авторизации Telethon')
    parser.add_argument('--telegram-login', action='store_true', help='войти в Telegram в интерактивном терминале')
    args = parser.parse_args()
    if args.base_url is None:
        args.base_url = defaults.base_url if args.backend == defaults.backend else default_model_url(args.backend)
    if (args.chunk_chars < 1000 or args.context < 4096 or args.timeout < 1
            or not 1 <= args.cards_per_section <= 24 or (args.sample is not None and args.sample < 1)):
        parser.error('Проверь размер порции, окно, таймаут, лимиты карточек и выборки.')
    if args.recover < 0 or any(mid < 1 for mid in args.recover_id):
        parser.error('Для восстановления нужны положительные ID и неотрицательное число источников.')
    if args.update and (args.sample is not None or args.topic is not None):
        parser.error('Для обновления передай источник без --topic и --sample. Для отдельных постов есть --recover-id.')
    if not args.update and (args.baseline_export or args.recover or args.recover_id or args.patch):
        parser.error('Параметры дополнения карточек используются вместе с --update.')
    if args.limit is not None and args.limit < 0:
        parser.error('Лимит сообщений должен быть неотрицательным.')
    if not is_telegram_input(args.export) and (
        args.limit is not None or args.telegram_source or args.telegram_session or args.telegram_login
    ):
        parser.error('Параметры Telegram используются со ссылкой t.me.')
    args.config = config
    return args


def model_for(args, cache: Path) -> Model:
    settings, profile = args.config.model, args.config.wiki
    return Model(args.backend, args.base_url, args.model, args.context, args.timeout, cache,
                 api_key=settings.api_key, temperature=settings.temperature,
                 max_output_tokens=settings.max_output_tokens, language=profile.language, focus=profile.focus)


def run() -> None:
    args = arguments()
    suffix = '-wiki-preview' if args.sample is not None or args.topic is not None else '-wiki'
    if is_telegram_input(args.export):
        archive = archive_from_url(args)
        source_dir = None
        default_output = Path.cwd() / f'telegram-{archive.permalink.rsplit("/", 1)[-1]}{suffix}'
    else:
        source = Path(args.export).expanduser().resolve()
        archive = archive_from(source, args.chat_link, args.chat)
        source_dir = source if source.is_dir() else source.parent
        default_output = source_dir.with_name(source_dir.name + suffix)
    output = (args.output or default_output).expanduser().resolve()
    if output == source_dir:
        raise ValueError('Выбери папку сайта отдельно от экспорта.')
    if args.update:
        from wiki_update import run_update

        run_update(args, output, archive)
        return
    if args.topic is not None and args.topic != 0 and args.topic not in archive.topics:
        raise ValueError(f'Тема #{args.topic} отсутствует в экспорте.')
    all_chunks = list(chunks(archive, args.chunk_chars, None))
    selected = all_chunks if args.topic is None else list(chunks(archive, args.chunk_chars, args.topic))
    work = selected[:args.sample]
    stats, topics = metadata(archive)
    print(f'{archive.name} · {stats["period"]} · {stats["messageCount"]} сообщений · {stats["topicCount"]} тем')
    description = archive.permalink or 'нужен --chat-link'
    print(f'Адрес сообщений: {description} ({archive.permalink_origin})')
    if archive.window_limited:
        print('Загружено окно последних сообщений. Его размер можно изменить через --limit.')
    print(f'Порций к обработке: {len(work)} из {len(all_chunks)}', flush=True)
    if args.inspect:
        for topic in topics:
            print(f'  #{topic["id"]}  {topic["count"]:>6}  {topic["name"]}')
        return
    if not archive.permalink:
        raise ValueError('Адрес чата не удалось восстановить. Добавь --chat-link со скопированной ссылкой на сообщение.')
    if not work:
        raise ValueError('В выбранном диапазоне нет текстовых сообщений.')
    previous = _existing_output(output)
    cache = (args.cache or output.parent / '.telegram-wiki-cache').expanduser().resolve()
    model = model_for(args, cache)
    print(f'Модель {args.model} · {args.base_url}', flush=True)
    candidates = extract(model, work)
    cards = curate(model, candidates, args.cards_per_section, archive)
    cards = review(model, cards, archive, args.chunk_chars)
    known_topics = []
    if previous and previous['metadata'].get('permalink') == archive.permalink:
        known_topics = previous.get('wikiTopics', [])
    wiki_topics = assign_topics(model, cards, known_topics, args.config.wiki.topics)
    build_site(output, archive, cards, dict(
        chunkCount=len(all_chunks), processedChunks=len(work),
        selectionTopic=args.topic, model=args.model, candidateCount=len(candidates),
    ), args.config.wiki, wiki_topics=wiki_topics)
    print(f'Сайт: {output / "index.html"} · {len(cards)} карточек')


if __name__ == '__main__':
    try:
        run()
    except (OSError, ValueError, RuntimeError) as error:
        print(f'Ошибка: {error}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nРабота прервана. Повторный запуск использует кэш завершённых порций.', file=sys.stderr)
        sys.exit(130)

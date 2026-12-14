"""Incrementally add sourced changes to a generated or curated wiki."""

from __future__ import annotations

from base64 import b64decode, b64encode
from collections import Counter
from contextlib import nullcontext
from datetime import datetime
import fcntl
import hashlib
import json
from pathlib import Path
import re
import zlib

from telegram_export import archive_from, metadata
from wiki_model import (
    CARD_FORMAT, CARD_SCHEMA, CATEGORY_RULES, EVIDENCE_RULES, EXTRACT, EXTRACT_SCHEMA, ROLE, SCHEMA_STRING, InvalidAnswer,
    _array, _str, atomic_text, compact_json, extraction_validator, object_schema, resolve_sources,
)
from wiki_topics import assign_topics, pending_topics


UPDATE_PROMPT = f"""{ROLE}
messages — новые, изменённые или выбранные для проверки сообщения. context — соседние
реплики. targets — возможные связанные карточки.
Для одного события выбери одну связанную карточку или создай новую для отдельного
опыта. Совпадение общего термина не означает, что речь об одном и том же случае.
Для изменения верни {{card_id,label,text,status,sources}} в updates. card_id должен
быть из targets. Объедини факты одного сообщения для одной карточки в text.
status — обязательное поле. Передай новый статус, если в сообщении подтверждён
переход (например, получение заказанного товара). Для остальных изменений передай null.
{CATEGORY_RULES}
{EVIDENCE_RULES}
Для каждого изменения и новой карточки приведи хотя бы один источник из messages.
{CARD_FORMAT}
Верни {{"updates":[...],"cards":[...]}}. В каждом массиве 0–6 элементов."""

UPDATE_ITEM = object_schema({
    'card_id': SCHEMA_STRING, 'label': SCHEMA_STRING, 'text': SCHEMA_STRING,
    'status': {'anyOf': [SCHEMA_STRING, {'type': 'null'}]},
    'sources': CARD_SCHEMA['properties']['sources'],
})
UPDATE_SCHEMA = object_schema({
    'updates': {'type': 'array', 'maxItems': 6, 'items': UPDATE_ITEM},
    'cards': EXTRACT_SCHEMA['properties']['cards'],
})
WORD = re.compile(r'[\w-]{3,}', re.UNICODE)
DATA_PREFIX = 'window.wikiData = '


def fingerprints(archive):
    return {
        str(m.id): hashlib.blake2s(compact_json([m.author, m.date, m.text, m.reply, m.media]).encode(),
                                 digest_size=16).hexdigest()
        for m in archive.normal
    }


def _snapshot(messages, tried=()):
    index = zlib.compress(compact_json(messages).encode())
    return dict(version=1, messages=b64encode(index).decode('ascii'), recovered=sorted(tried))


def snapshot(archive):
    return _snapshot(fingerprints(archive))


def _read_site(folder):
    files = ('index.html', 'style.css', 'app.js', 'data.js')
    if not all((folder / name).is_file() for name in files):
        raise ValueError(f'В {folder} нет готовой вики. Для обновления выбери её папку через --output.')
    raw = (folder / 'data.js').read_text(encoding='utf-8')
    if not raw.startswith(DATA_PREFIX):
        raise ValueError('Файл данных не соответствует формату wikiData.')
    data = json.loads(raw[len(DATA_PREFIX):].strip().removesuffix(';'))
    if (not isinstance(data, dict) or not isinstance(data.get('metadata'), dict)
            or not isinstance(data.get('topics'), list) or not isinstance(data.get('cards'), list)):
        raise ValueError('Неполный каталог wikiData в выбранной папке.')
    ids = {card['id'] for card in data['cards']}
    if len(ids) != len(data['cards']):
        raise ValueError('В существующем сайте повторяются ID карточек.')
    return data


def _prefix(data):
    meta = data['metadata']
    if meta.get('permalink'):
        return meta['permalink']
    if meta.get('groupId'):
        return f'https://t.me/c/{meta["groupId"]}'
    raise ValueError('В сайте нет адреса исходной группы.')


def _identity(archive, expected, name):
    if archive.permalink and archive.permalink != expected:
        raise ValueError(f'Вики относится к {expected}, выгрузка — к {archive.permalink}.')
    if not archive.permalink and (not name or archive.name != name):
        raise ValueError('Группу выгрузки не удалось сопоставить с вики. Добавь --chat-link.')
    archive.permalink = expected


def _initial(data, archive, baseline):
    existing = data['metadata']
    if existing.get('selectionTopic') is not None or (
        'processedChunks' in existing and existing['processedChunks'] < existing['chunkCount']
    ):
        raise ValueError('Для обновления выбери полную вики. Эта папка содержит пробную выборку.')
    state = data.get('sync')
    if state:
        if state.get('version') != 1:
            raise ValueError('Неподдерживаемая версия истории обновлений.')
        try:
            seen = json.loads(zlib.decompress(b64decode(state['messages'], validate=True)))
            return seen, set(state.get('recovered', []))
        except (ValueError, KeyError, TypeError, zlib.error) as error:
            raise ValueError('Повреждён индекс ранее обработанных сообщений.') from error
    original = baseline or archive
    stats, _ = metadata(original)
    site_dates = re.findall(r'\d{2}\.\d{2}\.\d{4}', existing.get('period', ''))
    export_dates = re.findall(r'\d{2}\.\d{2}\.\d{4}', stats['period'])
    if existing.get('messageCount') != stats['messageCount'] or site_dates != export_dates:
        raise ValueError('Вики создана до появления индекса обновлений. Передай её исходную выгрузку через --baseline-export.')
    for card in data['cards']:
        for source in card['sources']:
            message = original.messages.get(source['id'])
            if not message or (source.get('date') and source['date'] != message.date):
                raise ValueError(f'Исходный экспорт не подтверждает сообщение #{source["id"]} из вики.')
    return fingerprints(original), set()


def _cached_drafts(model, work):
    legacy_file = Path(__file__).with_name('legacy_extract_prompt.txt')
    legacy = legacy_file.read_text(encoding='utf-8') if legacy_file.is_file() else None

    def cached(item, splits=2):
        rows = item['messages']
        payload = compact_json(item)
        paths = [model.cache_path(EXTRACT, payload, EXTRACT_SCHEMA)]
        if legacy:
            paths.append(model.cache_path(legacy, payload, EXTRACT_SCHEMA, legacy=True))
        for path in paths:
            if path.is_file():
                try:
                    return extraction_validator(rows, item['context'])(json.loads(path.read_text(encoding='utf-8')))
                except (ValueError, TypeError, KeyError):
                    continue
        if not splits or len(rows) < 2:
            return []
        center = len(rows) // 2
        return (cached({**item, 'messages': rows[:center]}, splits - 1)
                + cached({**item, 'messages': rows[center:]}, splits - 1))

    for item in work:
        yield from cached(item)


def _recovery(model, archive, cards, tried, limit, chunk_limit):
    from wiki import chunks

    used = {s['id'] for card in cards for s in card['sources']} | tried
    topic_counts = Counter(card['topic'] for card in cards)
    candidates = {}
    for card in _cached_drafts(model, chunks(archive, chunk_limit, None)):
        mid = card['sources'][0]['id']
        if mid in used:
            continue
        score = (len({item['id'] for item in card['sources']}), bool(card['metric']), len(card['fields']))
        prior = candidates.get(mid)
        if not prior or score > prior[0]:
            candidates[mid] = (score, card)
    picked = {}
    for _ in range(min(limit, len(candidates))):
        mid = max(candidates, key=lambda n: (
            -topic_counts[archive.messages[n].topic], *candidates[n][0], n,
        ))
        picked[mid] = candidates.pop(mid)[1]['title']
        topic_counts[archive.messages[mid].topic] += 1
    return picked


def _words(value):
    return set(WORD.findall(value.casefold()))


def _targets(item, archive, cards, historical=False):
    rows = item['messages']
    text = _words(' '.join(row['text'] for row in rows))
    authors = {row['author'] for row in rows if row['author']}
    direct = {row['id'] for row in rows}
    for row in rows:
        ancestor = row.get('reply_to')
        for _ in range(12):
            if not ancestor or ancestor in direct:
                break
            direct.add(ancestor)
            parent = archive.messages.get(ancestor)
            ancestor = parent.reply if parent else 0
    ranked = []
    for order, card in enumerate(cards):
        linked = direct.intersection(s['id'] for s in card['sources'])
        topic = item['topic_id'] != 0 and item['topic_id'] in card['topics']
        title = _words(card['title'] + ' ' + ' '.join(card['tags']))
        details = _words(' '.join([card['lead'], *(f['text'] for f in card['fields'])]))
        overlap = len(text.intersection(title)) * 2 + len(text.intersection(details - title))
        if linked or (not historical and topic and card['author'] in authors and overlap >= 2):
            ranked.append(((bool(linked), overlap, -order), card))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    if any(score[0] for score, _ in ranked):
        ranked = [(score, card) for score, card in ranked if score[0]]
    return [
        dict(id=card['id'], category=card['category'], title=card['title'], lead=card['lead'],
             status=card.get('status'), fields=card['fields'][-5:],
             author=card['author'], date=card['date'],
             source_ids=[s['id'] for s in card['sources']])
        for _, card in ranked[:3]
    ]


def _validate_patch(rows, context, targets, maximum=6):
    excerpts = {(row['id'], row['part']): row['text'] for row in rows + context}
    active = {row['id'] for row in rows}
    validate_new = extraction_validator(rows, context)

    def compact_labels(item):
        if not isinstance(item, dict) or not isinstance(item.get('sources'), list):
            return item
        sources = []
        for ref in item['sources']:
            if isinstance(ref, dict) and isinstance(ref.get('label'), str):
                label = ' '.join(ref['label'].split()) or 'Сообщение в Telegram'
                ref = {**ref, 'label': label if len(label) <= 100 else label[:99] + '…'}
            sources.append(ref)
        return {**item, 'sources': sources}

    def validate(answer):
        if not isinstance(answer, dict):
            raise InvalidAnswer('Дополнения должны быть JSON-объектом с updates и cards.')
        new_cards = _array(answer.get('cards'), 'cards', 0, 6)
        added = validate_new({'cards': [compact_labels(item) for item in new_cards]})
        updates = []
        for item in _array(answer.get('updates'), 'updates', 0, maximum):
            if (not isinstance(item, dict) or not isinstance(item.get('card_id'), str)
                    or item['card_id'] not in targets):
                raise InvalidAnswer('Используй card_id одной из имеющихся карточек.')
            status = item.get('status')
            updates.append(dict(
                card_id=item['card_id'],
                label=_str(item.get('label'), 'updates.label', 60),
                text=_str(item.get('text'), 'updates.text', 900),
                status=_str(status, 'updates.status', 60) if status else None,
                sources=resolve_sources(compact_labels(item).get('sources'), excerpts),
            ))
        for card in updates + added:
            if active.isdisjoint(source['id'] for source in card['sources']):
                raise InvalidAnswer('У каждого дополнения нужен источник из messages.')
        return updates, added

    return validate


def _apply(cards, updates, added, archive, edited):
    from wiki import _site_card

    by_id = {card['id']: card for card in cards}
    by_source = {(card['category'], source['id']): card['id'] for card in cards for source in card['sources']}
    inserted = 0
    for new in added:
        key = (new['category'], new['sources'][0]['id'])
        parent = archive.messages[key[1]].reply
        existing = by_source.get(key) or by_source.get((key[0], parent))
        if existing:
            # A reply to a known article belongs at the bottom of that article.
            if key not in by_source or key[1] in edited:
                updates.append(dict(card_id=existing, label='Дополнение', text=new['lead'],
                                    sources=new['sources'], status=None))
            continue
        slug = f'{key[0]}-{key[1]}'
        if slug in by_id:
            raise ValueError(f'ID новой карточки {slug} уже занят.')
        published = _site_card(dict(id=slug, **new), archive)
        cards.append(published)
        by_id[slug] = published
        by_source.update(((key[0], source['id']), slug) for source in published['sources'])
        inserted += 1

    changed = set()
    existing_events = {card['id']: set(card.get('updateEvents', [])) for card in cards}
    for change in updates:
        card = by_id[change['card_id']]
        current = {source['id']: source for source in card['sources']}
        new_refs = _site_card(change, archive)['sources']
        event = hashlib.blake2s(compact_json(sorted({
            (ref['id'], archive.messages[ref['id']].text) for ref in new_refs
        })).encode(), digest_size=16).hexdigest()
        if event in existing_events[card['id']]:
            continue
        for ref in new_refs:
            prior = current.get(ref['id'])
            if prior:
                original = archive.messages[ref['id']].text
                quotes = [quote for quote in prior.get('quotes', []) if quote in original]
                prior['quotes'] = list(dict.fromkeys(quotes + ref['quotes']))
            else:
                card['sources'].append(ref)
                by_source[(card['category'], ref['id'])] = card['id']
            topic = archive.messages[ref['id']].topic
            if topic not in card['topics']:
                card['topics'].append(topic)
        field = dict(label=change['label'], text=change['text'])
        if field not in card['fields']:
            card['fields'].append(field)
        if change['status']:
            card['status'] = change['status']
        history = card.setdefault('updateEvents', [])
        if event not in history:
            history.append(event)
        changed.add(card['id'])
    return inserted, len(changed)


def _refresh(data, archive, current, seen):
    stats, topics = metadata(archive)
    known = {topic['id']: topic for topic in data['topics']}
    if not seen.keys() <= current.keys():
        # A partial export supports new topic links while keeping the full-archive counters.
        for topic in topics:
            if topic['id'] not in known:
                data['topics'].append(topic)
            elif topic['hasLink']:
                known[topic['id']]['hasLink'] = True
        data['metadata']['topicCount'] = sum(bool(topic['id']) for topic in data['topics'])
        return
    meta = data['metadata']
    for topic in topics:
        if topic['id'] in known:
            topic['name'] = known[topic['id']]['name']
    guide = meta.get('guide')
    stats.pop('guide')
    meta.update(stats)
    meta['guide'] = guide
    data['topics'] = topics


def run_update(args, output: Path, archive):
    from wiki import PROJECT, chunks, model_for

    _read_site(output)  # Check the directory before opening a lock file.
    lock = nullcontext() if args.inspect else (output / '.wiki-update.lock').open('a')
    with lock as guard:
        if guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
        data = _read_site(output)
        expected = _prefix(data)
        _identity(archive, expected, data['metadata'].get('name'))
        baseline = (archive_from(args.baseline_export.expanduser().resolve(), expected, args.chat)
                    if args.baseline_export else None)
        seen, tried = _initial(data, archive, baseline)
        current = fingerprints(archive)
        if archive.window_limited and seen and current and min(map(int, current)) > max(map(int, seen)):
            raise ValueError('Окно загрузки не дошло до последнего обработанного сообщения. Увеличь --limit.')
        changed = {int(mid) for mid, digest in current.items() if seen.get(mid) != digest}
        eligible = {mid for mid in changed if archive.messages[mid].text}
        recovered = dict.fromkeys(args.recover_id, '')
        patch = None
        if args.patch:
            patch = json.loads(args.patch.expanduser().read_text(encoding='utf-8'))
            if not isinstance(patch, dict):
                raise InvalidAnswer('Дополнения должны быть JSON-объектом с updates и cards.')
            for item in _array(patch.get('updates'), 'updates', 0, 6) + _array(patch.get('cards'), 'cards', 0, 6):
                if isinstance(item, dict) and isinstance(item.get('sources'), list):
                    for ref in item['sources']:
                        if isinstance(ref, dict) and type(mid := ref.get('id')) is int and mid not in eligible:
                            recovered.setdefault(mid, '')
        for mid in recovered:
            message = archive.messages.get(mid)
            if not message or message.service or not message.text:
                raise ValueError(f'В выгрузке отсутствует текст исходного сообщения #{mid}.')
        model = None
        if args.recover or (not args.inspect and not args.patch):
            cache = (args.cache or output.parent / '.telegram-wiki-cache').expanduser().resolve()
            model = model_for(args, cache)
        if args.recover:
            recovered.update({mid: title for mid, title in _recovery(
                model, baseline or archive, data['cards'], tried | set(recovered) | changed,
                args.recover, args.chunk_chars,
            ).items() if mid in archive.messages and archive.messages[mid].text})
        update_limit = min(args.config.pipeline.update_chunk_chars, args.chunk_chars)
        recent = list(chunks(archive, update_limit, None, eligible))
        older = list(chunks(archive, update_limit, None, set(recovered) - eligible))
        work = recent + older
        saved_topics = data.get('wikiTopics')
        configured_topics = args.config.wiki.topics
        known_topics = list(configured_topics) if configured_topics else (saved_topics or [])
        unassigned = pending_topics(data['cards'], known_topics)
        needs_topics = saved_topics != known_topics or bool(unassigned)
        print(f'Вики {output.name} · карточек {len(data["cards"])}')
        print(f'Новых или изменённых сообщений {len(changed)} · старых источников {len(recovered)} · порций {len(work)}', flush=True)
        if unassigned and not args.patch:
            print(f'Карточек для распределения по темам: {len(unassigned)}')
        for mid, title in recovered.items():
            print(f'  #{mid} {title}'.rstrip())
        if args.inspect:
            return
        if not work and not changed and data.get('sync') and not args.patch and not needs_topics:
            print('Обновлений нет. Сайт уже учитывает эту выгрузку.')
            return

        updates, added = [], []
        if args.patch:
            rows = [row for item in work for row in item['messages']]
            context = [row for item in work for row in item['context']]
            updates, added = _validate_patch(rows, context, {c['id'] for c in data['cards']})(patch)
        else:
            for index, item in enumerate(work, start=1):
                targets = _targets(item, archive, data['cards'], historical=index > len(recent))
                result, cached = model.json_call(
                    UPDATE_PROMPT, {**item, 'targets': targets}, UPDATE_SCHEMA,
                    _validate_patch(item['messages'], item['context'], {c['id'] for c in targets}),
                )
                corrections, articles = result
                updates.extend(corrections)
                added.extend(articles)
                suffix = ' · из кэша' if cached else ''
                print(f'{index}/{len(work)} · дополнений {len(corrections)} · новых {len(articles)}{suffix}', flush=True)

        cited = {ref['id'] for item in updates + added for ref in item['sources']}
        edited = {mid for mid in changed if str(mid) in seen}
        inserted, amended = _apply(data['cards'], updates, added, archive, edited)
        if not args.patch:
            data['wikiTopics'] = assign_topics(model, data['cards'], saved_topics or [], configured_topics)
        if work or changed:
            _refresh(data, archive, current, seen)
        if args.patch:
            accepted = cited | (changed - eligible)
            current = {mid: digest for mid, digest in current.items() if int(mid) in accepted}
            recovered = {mid: title for mid, title in recovered.items() if mid in cited}
        reviewed = tried | set(recovered) | (cited if args.patch else set())
        data['sync'] = _snapshot({**seen, **current}, reviewed)
        if inserted or amended or changed or (needs_topics and not args.patch):
            data['metadata']['lastUpdate'] = datetime.now().date().isoformat()
        serialized = DATA_PREFIX + json.dumps(data, ensure_ascii=False, indent=2) + ';\n'
        if saved_topics is None and not args.patch:
            app = (PROJECT / 'site' / 'app.js').read_text(encoding='utf-8')
            atomic_text(output / 'app.js', app, public=True)
        atomic_text(output / 'data.js', serialized, public=True)
        print(f'Готово · добавлено {inserted} · дополнено {amended} · всего {len(data["cards"])} карточек')

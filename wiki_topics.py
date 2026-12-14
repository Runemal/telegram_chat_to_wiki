"""Assign and reuse subject headings for published cards."""

from __future__ import annotations

import unicodedata

from wiki_model import ROLE, SCHEMA_ID, SCHEMA_STRING, InvalidAnswer, _array, _str, object_schema


CLASSIFY = f"""{ROLE}
Назначь каждой карточке одну предметную тему для навигации по вики.
В topics перечислены уже известные темы и, где есть, примеры карточек.
Если подходящая тема уже есть, верни её название дословно. Используй одну тему
для близких карточек, даже если у них разные инструменты или подходы.
Если fixed=true, используй только topics, выбирая ближайшую подходящую тему.
Иначе добавляй тему только для материала, который не покрыт известными темами.
Посмотри на всю порцию перед ответом. Сначала собери группы из двух или более
карточек с общим предметом. Для оставшихся карточек предложи отдельную тему
только если их нельзя содержательно объединить. Обычно для первой порции
из 7–12 карточек достаточно 3–5 тем.
Например, настройка копирования и проверка восстановления могут войти
в общую тему «Резервное копирование». Не выделяй отдельную тему
для каждой технологии, если она подходит более широкой предметной теме.
Используй короткие названия, обычно 1–4 слова. Объединяй синонимы и близкие темы
внутри порции. Названия должны описывать предмет карточки, а не её формат,
автора или исходный чат.
Верни темы группами в формате {{"groups":[{{"topic":"название темы","cards":[1,2]}}]}}.
Каждый номер карточки должен войти ровно в одну группу."""

FIXED_PRIORITY = """
В фиксированном списке сравни все темы с основной задачей каждой карточки.
Выбирай наиболее точную по смыслу, даже если по второстепенным деталям
карточка похожа на группу из другой темы."""


def topic_key(value: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().replace('ё', 'е').split())


def topic_name(value) -> str:
    name = _str(value, 'название темы', 80)
    if not any(char.isalnum() for char in name):
        raise InvalidAnswer('Название темы должно содержать букву или цифру.')
    return name


def pending_topics(cards: list[dict], known: list[str] | tuple[str, ...]) -> list[dict]:
    allowed = set(known)
    return [card for card in cards if card.get('wikiTopic') not in allowed]


def assign_topics(model, cards: list[dict], saved: list[str], configured: tuple[str, ...]) -> list[str]:
    known = list(configured or saved)
    pending = pending_topics(cards, known)
    if not pending:
        return known
    if len(configured) == 1:
        for card in pending:
            card['wikiTopic'] = configured[0]
        return known

    canonical = {topic_key(name): name for name in known}
    examples = {}
    for card in cards:
        if card.get('wikiTopic') in known:
            examples.setdefault(card['wikiTopic'], card['title'])
    topic_schema = {'type': 'string', 'enum': known} if configured else SCHEMA_STRING
    batch_size = 12
    for start in range(0, len(pending), batch_size):
        batch = pending[start:start + batch_size]
        schema = object_schema({'groups': {
            'type': 'array', 'minItems': 1, 'maxItems': len(batch),
            'items': object_schema({
                'topic': topic_schema,
                'cards': {'type': 'array', 'minItems': 1, 'maxItems': len(batch), 'items': SCHEMA_ID},
            }),
        }})

        def validate(answer):
            if not isinstance(answer, dict):
                raise InvalidAnswer('Верни объект с groups.')
            assignments = {}
            for group in _array(answer.get('groups'), 'groups', 1, len(batch)):
                if not isinstance(group, dict):
                    raise InvalidAnswer('У каждой группы нужны тема и номера карточек.')
                name = topic_name(group.get('topic'))
                key = topic_key(name)
                if configured and key not in canonical:
                    raise InvalidAnswer('Используй только темы из списка topics.')
                for index in _array(group.get('cards'), 'cards', 1, len(batch)):
                    if type(index) is not int or not 1 <= index <= len(batch) or index in assignments:
                        raise InvalidAnswer('Укажи каждый номер карточки ровно один раз.')
                    assignments[index] = canonical.get(key, name)
            if len(assignments) != len(batch):
                raise InvalidAnswer('Распредели по темам все карточки из порции.')
            return assignments

        payload = {
            'fixed': bool(configured),
            'topics': [{'name': name, 'example': examples.get(name)} for name in known],
            'cards': [
                {'card': index, 'title': card['title'], 'lead': card['lead'][:270],
                 'tags': ', '.join(card['tags'])[:160]}
                for index, card in enumerate(batch, 1)
            ],
        }
        prompt = CLASSIFY + FIXED_PRIORITY if configured else CLASSIFY
        assignments, cached = model.json_call(prompt, payload, schema, validate)
        for index, card in enumerate(batch, 1):
            name = assignments[index]
            key = topic_key(name)
            if key not in canonical:
                canonical[key] = name
                known.append(name)
            card['wikiTopic'] = name = canonical[key]
            examples.setdefault(name, card['title'])
        suffix = ' · из кэша' if cached else ''
        print(f'Темы вики · распределено {start + len(batch)}/{len(pending)}{suffix}', flush=True)
    return known

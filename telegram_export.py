"""Read one group from a Telegram Desktop text export."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


PRIVATE_LINK = re.compile(r'https?://t[.]me/c/(\d+)/(?:\d+/)?(\d+)(?!\d)', re.I)
TOPIC_CREATED = re.compile(r'created topic [«“"](.*?)[»”"]')
TOPIC_RENAMED = re.compile(r'changed topic title to [«“"](.*?)[»”"]')
PAGE_NAME = re.compile(r'messages(\d*)[.]html')
LOCAL_REPLY = re.compile(r'(?:#go_to_message|#message)(\d+)$')


@dataclass
class Message:
    id: int
    author: str = ''
    date: str = ''
    text: str = ''
    reply: int = 0
    topic: int = 0
    media: bool = False
    service: bool = False
    links: list[str] = field(default_factory=list)
    topic_title: str = ''


@dataclass
class Archive:
    name: str
    format: str
    pages: int
    messages: dict[int, Message]
    topics: dict[int, str]
    permalink: str | None
    permalink_origin: str
    candidates: list[tuple[str, int]]
    topic_links: set[int] = field(default_factory=set)
    window_limited: bool = False

    @property
    def normal(self) -> list[Message]:
        return [message for message in self.messages.values() if not message.service]


def positive_id(value) -> int:
    return int(str(value)) if str(value).isascii() and str(value).isdecimal() else 0


def _text(value) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ''.join(_text(part) for part in value)
    if isinstance(value, dict):
        return _text(value.get('text'))
    return ''


def _link_prefix(value: str) -> str:
    if value.startswith('@'):
        value = 'https://t.me/' + value[1:]
    parsed = urlsplit(value)
    if parsed.scheme not in ('http', 'https') or parsed.netloc.lower() != 't.me':
        raise ValueError('Укажи ссылку из Telegram вида https://t.me/c/123/456 или https://t.me/username.')
    path = parsed.path.strip('/')
    match = re.fullmatch(r'c/(\d+)(?:/\d+){0,2}', path)
    if match:
        return 'https://t.me/c/' + match[1]
    match = re.fullmatch(r'(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+){0,2}', path)
    if match and match[1].lower() not in {'joinchat', 'share', 'proxy', 'login', 'addstickers'}:
        return 'https://t.me/' + match[1]
    raise ValueError('Для группы по приглашению скопируй ссылку на сообщение внутри группы.')


class ChatHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.messages: list[Message] = []
        self.depth = 0
        self.current: Message | None = None
        self.start = 0
        self.capture: tuple[str, int] | None = None
        self.text_parts: list[str] = []
        self.last_author = ''
        self.name = ''
        self.in_header = 0
        self.page_links: set[int] = set()

    def handle_starttag(self, tag: str, attributes: list[tuple[str, str | None]]) -> None:
        attrs = dict(attributes)
        classes = set((attrs.get('class') or '').split())
        if tag == 'div':
            self.depth += 1
            if 'page_header' in classes:
                self.in_header = self.depth
            if self.in_header and {'text', 'bold'} <= classes:
                self.capture = ('name', self.depth)
                self.text_parts = []
            elif 'message' in classes:
                msg_id = (attrs.get('id') or '').removeprefix('message')
                if positive_id(msg_id):
                    author = self.last_author if 'joined' in classes else ''
                    self.current = Message(int(msg_id), author=author, service='service' in classes)
                    self.start = self.depth
            elif self.current:
                if self.current.service and classes == {'body', 'details'} and self.depth == self.start + 1:
                    self.capture = ('text', self.depth)
                    self.text_parts = []
                if not self.current.service and self.depth == self.start + 2:
                    if 'date' in classes:
                        self.current.date = (attrs.get('title') or '').split(' ')[0]
                    if 'from_name' in classes or classes == {'text'}:
                        self.capture = ('author' if 'from_name' in classes else 'text', self.depth)
                        self.text_parts = []
                    if 'reply_to' in classes:
                        self.capture = ('reply', self.depth)
                        self.text_parts = []
                if 'media_wrap' in classes:
                    self.current.media = True
        if tag == 'br' and self.capture:
            self.text_parts.append('\n')
        if tag == 'a' and (href := attrs.get('href')):
            filename = href.split('#')[0]
            if 'pagination' in classes and (match := PAGE_NAME.fullmatch(filename)):
                self.page_links.add(int(match[1] or 1))
            if self.current and self.capture:
                kind, _ = self.capture
                if kind == 'reply' and (ref := LOCAL_REPLY.search(href)):
                    self.current.reply = int(ref[1])
                elif kind == 'text':
                    self.current.links.append(href)

    def handle_data(self, data: str) -> None:
        if self.capture:
            self.text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != 'div':
            return
        if self.capture and self.capture[1] == self.depth:
            name, _ = self.capture
            value = ''.join(self.text_parts).strip()
            if name == 'name':
                self.name = value
            elif self.current and name == 'author':
                self.last_author = self.current.author = value
            elif self.current and name == 'text':
                self.current.text = value
            self.capture = None
            self.text_parts = []
        if self.current and self.depth == self.start:
            self.messages.append(self.current)
            self.current = None
        if self.in_header == self.depth:
            self.in_header = 0
        self.depth -= 1


def _html(folder: Path) -> tuple[str, int, list[Message]]:
    pages = {}
    for path in folder.glob('messages*.html'):
        if match := PAGE_NAME.fullmatch(path.name):
            page = int(match[1] or 1)
            if page in pages:
                raise ValueError(f'В экспорте два HTML-файла для страницы {page}.')
            pages[page] = path

    if not pages or 1 not in pages:
        raise ValueError('В папке нет messages.html или result.json.')
    missing = set(range(1, max(pages) + 1)) - pages.keys()
    if missing:
        raise ValueError(f'В HTML-экспорте пропущены страницы {sorted(missing)}.')
    messages = []
    title = ''
    for index, path in sorted(pages.items()):
        parser = ChatHTML()
        parser.feed(path.read_text(encoding='utf-8-sig'))
        parser.close()
        if parser.page_links - pages.keys():
            raise ValueError(f'{path.name} ссылается на отсутствующую страницу экспорта.')
        title = title or parser.name
        if parser.name and parser.name != title:
            raise ValueError(f'На странице {index} обнаружено другое название чата.')
        messages.extend(parser.messages)
    return title or folder.name, len(pages), messages


def _json(path: Path, chat: str | None) -> tuple[str, str | None, list[Message]]:
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('Нужен result.json из Telegram Desktop.')
    if 'messages' not in data:
        chats = data.get('chats', {}).get('list', [])
        selected = [item for item in chats if chat and str(item.get('id')) == chat]
        if len(selected) != 1:
            raise ValueError('Это общий экспорт аккаунта. Укажи --chat с ID чата или экспортируй один чат.')
        data = selected[0]
    entries = data.get('messages')
    if not isinstance(entries, list):
        raise ValueError('В JSON выбранного чата нет списка сообщений.')
    messages = []
    for row in entries:
        if not (mid := positive_id(row.get('id'))):
            continue
        service = row.get('type') == 'service'
        action = str(row.get('action') or '')
        title = row.get('title') or row.get('topic_title') or ''
        # Topic names can be attached to a service action or to its text.
        if action in {'create_topic', 'topic_created', 'topic_create'} and title:
            service = True
            topic_title = str(title)
        else:
            topic_title = ''
        entities = row.get('text_entities') or row.get('text') or []
        links = [
            entry.get('href') or entry.get('text', '')
            for entry in entities if isinstance(entry, dict) and entry.get('type') in {'link', 'text_link'}
        ] if isinstance(entities, list) else []
        date = str(row.get('date', ''))
        try:
            date = datetime.fromisoformat(date).strftime('%d.%m.%Y')
        except ValueError:
            date = ''
        messages.append(Message(
            id=mid, author=_text(row.get('from') or row.get('actor')), date=date,
            text=_text(row.get('text')), reply=positive_id(row.get('reply_to_message_id')),
            topic=positive_id(row.get('topic_id') or row.get('forum_topic_id') or row.get('reply_to_top_id')),
            media=any(row.get(key) for key in ('file', 'photo', 'media_type', 'sticker_emoji')),
            service=service, links=links, topic_title=topic_title,
        ))
    chat_type = str(data.get('type') or '')
    identifier = str(data.get('id') or '')
    if identifier.startswith('-100'):
        identifier = identifier[4:]
    prefix = f'https://t.me/c/{identifier}' if positive_id(identifier) and (
        'supergroup' in chat_type or 'channel' in chat_type
    ) else None
    return str(data.get('name') or path.parent.name), prefix, messages


def archive_from(path: Path, chat_link: str | None = None, chat: str | None = None) -> Archive:
    if not path.exists():
        raise ValueError(f'Путь экспорта не существует: {path}')
    json_path = path / 'result.json' if path.is_dir() else path
    if json_path.is_file() and json_path.suffix.lower() == '.json':
        name, prefix, items = _json(json_path, chat)
        pages, source_format = 1, 'JSON'
    elif path.is_dir() or PAGE_NAME.fullmatch(path.name):
        name, pages, items = _html(path if path.is_dir() else path.parent)
        prefix, source_format = None, 'HTML'
    else:
        raise ValueError('Укажи папку экспорта, messages.html или result.json.')

    messages = {message.id: message for message in sorted(items, key=lambda message: message.id)}
    if len(messages) != len(items):
        raise ValueError('В экспорте повторяются ID сообщений.')
    if not any(not message.service and message.text for message in items):
        raise ValueError('В экспорте не найдено текстовых сообщений.')

    # Require links to distinct IDs present in this archive before inferring a private link prefix.
    seen = defaultdict(set)
    referenced = defaultdict(list)
    for message in messages.values():
        for link in message.links + [message.text]:
            for match in PRIVATE_LINK.finditer(link):
                candidate, target = match.groups()
                if int(target) in messages:
                    seen[candidate].add(int(target))
                    referenced[candidate].append((match[0], int(target)))
    candidates = sorted(((id_, len(ids)) for id_, ids in seen.items()), key=lambda pair: (-pair[1], pair[0]))
    origin = 'JSON' if prefix else 'unknown'
    if chat_link:
        prefix, origin = _link_prefix(chat_link), 'explicit'
    elif not prefix and candidates:
        identifier, score = candidates[0]
        if score >= 2 and (len(candidates) == 1 or score >= 2 * candidates[1][1]):
            prefix, origin = 'https://t.me/c/' + identifier, 'inferred'

    topics = {}
    for message in messages.values():
        if message.topic_title:
            topics[message.id] = message.topic_title
        elif message.service and (match := TOPIC_CREATED.search(message.text)):
            topics[message.id] = match[1]
        elif message.topic:
            topics.setdefault(message.topic, f'Тема #{message.topic}')
        if message.service and (match := TOPIC_RENAMED.search(message.text)):
            if message.topic or message.reply in topics:
                topics[message.topic or message.reply] = match[1]

    inferred = {}
    if prefix and prefix.startswith('https://t.me/c/'):
        for link, target in referenced[prefix.rsplit('/', 1)[-1]]:
            parts = urlsplit(link).path.strip('/').split('/')
            if len(parts) == 4 and (topic := int(parts[2])) in topics:
                inferred[target] = topic
    for message in messages.values():
        parent = messages.get(message.reply)
        message.topic = (message.topic or (message.id if message.id in topics else 0)
                         or inferred.get(message.id) or (parent.topic if parent else 0))

    # Topic links to missing creation messages cannot be confirmed by this export.
    return Archive(name, source_format, pages, messages, topics, prefix, origin, candidates)


def metadata(archive: Archive) -> tuple[dict, list[dict]]:
    ordinary = archive.normal
    dates = []
    for message in ordinary:
        try:
            dates.append(datetime.strptime(message.date, '%d.%m.%Y'))
        except ValueError:
            pass
    if dates:
        first, last = min(dates), max(dates)
        date_range = f'{first:%d.%m.%Y} — {last:%d.%m.%Y}'
        period_short = str(first.year) if first.year == last.year else f'{first.year}–{last.year}'
    else:
        date_range = period_short = 'Дата не указана'
    counts = Counter(message.topic for message in ordinary)
    topics = [
        dict(id=topic, name=name, count=counts[topic], hasLink=topic in archive.messages or topic in archive.topic_links)
        for topic, name in sorted(archive.topics.items(), key=lambda item: (-counts[item[0]], item[1]))
    ]
    topics.append(dict(id=0, name='Общая история / тема неизвестна', count=counts[0], hasLink=False))
    return dict(
        name=archive.name, format=archive.format, pages=archive.pages, permalink=archive.permalink,
        permalinkOrigin=archive.permalink_origin, guide=next((msg.id for msg in ordinary if msg.text), 0),
        messageCount=len(ordinary), serviceCount=len(archive.messages) - len(ordinary),
        textCount=sum(bool(msg.text) for msg in ordinary), mediaCount=sum(msg.media for msg in ordinary),
        topicCount=len(archive.topics), unassignedCount=counts[0], period=date_range,
        periodShort=period_short, windowLimited=archive.window_limited,
    ), topics

"""Read Telegram sources identified by a t.me URL."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from telegram_export import Archive, Message, _link_prefix


USERNAME = r'[A-Za-z][A-Za-z0-9_]{3,31}'
MAX_PAGE_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class TelegramLink:
    kind: str
    value: str


def is_telegram_input(value: str) -> bool:
    return value.startswith(('https://', 'http://', 't.me/', '@'))


def parse_link(value: str) -> TelegramLink:
    if value.startswith('@'):
        value = 'https://t.me/' + value[1:]
    elif value.startswith('t.me/'):
        value = 'https://' + value
    parsed = urlsplit(value)
    if parsed.scheme not in {'http', 'https'} or parsed.netloc.lower() != 't.me':
        raise ValueError('Укажи ссылку Telegram на t.me.')
    path = parsed.path.strip('/')
    if private := re.fullmatch(r'c/([1-9]\d*)(?:/[1-9]\d*){0,2}', path):
        return TelegramLink('private', private[1])
    if invite := re.fullmatch(r'(?:\+|joinchat/)([A-Za-z0-9_-]+)', path):
        return TelegramLink('invite', invite[1])
    public = re.fullmatch(rf'(?:s/)?({USERNAME})(?:/[1-9]\d*){{0,2}}', path)
    if public and public[1].lower() not in {
        'joinchat', 'share', 'proxy', 'login', 'addstickers', 'addemoji', 'addtheme',
        'setlanguage', 'confirmphone', 'invoice', 'boost',
    }:
        return TelegramLink('public', public[1].lower())
    raise ValueError('Нужна ссылка на канал, группу, сообщение внутри чата или приглашение.')


def display_date(value: datetime | None) -> str:
    return value.astimezone().strftime('%d.%m.%Y') if value else ''


class WebFeed(HTMLParser):
    def __init__(self, username: str):
        super().__init__(convert_charrefs=True)
        self.username = username
        self.title = ''
        self.before = None
        self.messages = []
        self.depth = 0
        self.message_depth = 0
        self.text_depth = 0
        self.author_tag = ''
        self.author_parts = []
        self.text_parts = []
        self.current = None

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = set((attrs.get('class') or '').split())
        if tag == 'meta' and attrs.get('property') == 'og:title':
            self.title = attrs.get('content') or ''
        if tag == 'a' and 'js-messages_more' in classes:
            cursor = attrs.get('data-before') or ''
            if re.fullmatch(r'[1-9]\d*', cursor):
                self.before = int(cursor)
        if tag == 'div':
            self.depth += 1
            if 'tgme_widget_message' in classes:
                post = (attrs.get('data-post') or '').split('/')
                if (len(post) == 2 and post[0].lower() == self.username
                        and re.fullmatch(r'[1-9]\d*', post[1])):
                    self.current = Message(id=int(post[1]))
                    self.message_depth = self.depth
            if self.current and 'tgme_widget_message_text' in classes:
                self.text_depth = self.depth
                self.text_parts = []
        if not self.current:
            return

        if classes.intersection({'tgme_widget_message_owner_name', 'tgme_widget_message_from_author'}):
            self.author_tag = tag
            self.author_parts = []
        if tag == 'time' and attrs.get('datetime'):
            try:
                self.current.date = display_date(datetime.fromisoformat(attrs['datetime']))
            except ValueError:
                pass
        if tag == 'br' and self.text_depth:
            self.text_parts.append('\n')
        if tag == 'a' and (href := attrs.get('href')):
            if 'tgme_widget_message_reply' in classes:
                parsed = urlsplit(urljoin('https://t.me/', href))
                match = re.fullmatch(rf'/(?:s/)?{re.escape(self.username)}/([1-9]\d*)/?', parsed.path, re.I)
                if parsed.netloc.lower() == 't.me' and match:
                    self.current.reply = int(match[1])
            elif self.text_depth:
                self.current.links.append(href)
        if any(name.startswith('tgme_widget_message_' + kind) for kind in ('photo_', 'video_', 'document_', 'voice_')
               for name in classes) or 'message_media_not_supported' in classes:
            self.current.media = True

    def handle_data(self, data):
        if self.text_depth:
            self.text_parts.append(data)
        if self.author_tag:
            self.author_parts.append(data)

    def handle_endtag(self, tag):
        if tag == self.author_tag and self.current:
            self.current.author = ''.join(self.author_parts).strip() or self.current.author
            self.author_tag = ''
        if tag != 'div':
            return
        if self.current and self.depth == self.text_depth:
            self.current.text = ''.join(self.text_parts).strip()
            self.text_depth = 0
        if self.current and self.depth == self.message_depth:
            self.messages.append(self.current)
            self.current = None
            self.author_tag = ''
        self.depth -= 1


class WebFeedUnavailable(ValueError):
    pass


class TelegramRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        if parsed.scheme != 'https' or parsed.netloc.lower() != 't.me':
            raise WebFeedUnavailable('Telegram перенаправил запрос за пределы публичной ленты.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _web_page(username: str, before: int | None, timeout: int):
    url = f'https://t.me/s/{username}' + (f'?before={before}' if before else '')
    request = Request(url, headers={'User-Agent': 'TelegramWiki/1.0', 'Accept': 'text/html'})
    try:
        with build_opener(TelegramRedirect()).open(request, timeout=timeout) as response:
            data = response.read(MAX_PAGE_BYTES + 1)
    except HTTPError as error:
        if error.code == 429:
            raise OSError('Telegram ограничил частоту запросов. Повтори загрузку позже.') from error
        if not before and error.code in {401, 403, 404}:
            raise WebFeedUnavailable('У чата нет доступной публичной веб-ленты.') from error
        raise OSError(f'Ошибка загрузки веб-ленты Telegram (HTTP {error.code}).') from error
    except URLError as error:
        raise OSError(f'Веб-лента Telegram недоступна: {error.reason}') from error
    if len(data) > MAX_PAGE_BYTES:
        raise ValueError('Размер страницы Telegram превышает 16 МБ.')
    page = WebFeed(username)
    page.feed(data.decode('utf-8', errors='replace'))
    page.close()
    return page


def archive_from_web(username: str, limit: int, timeout: int = 25) -> Archive:
    seen, name, cursor, pages = {}, '', None, 0
    truncated = False
    while True:
        page = _web_page(username, cursor, timeout)
        if not page.messages:
            if not pages:
                raise WebFeedUnavailable('Веб-страница Telegram не показывает историю чата.')
            raise OSError('Telegram не вернул предыдущую страницу истории. Загрузка остановлена.')
        pages += 1
        name = name or page.title or username
        unseen = [message for message in page.messages if message.id not in seen]
        if not unseen or (cursor and page.before and page.before >= cursor):
            raise OSError('Веб-лента Telegram повторила страницу при перелистывании.')
        for message in unseen:
            message.author = message.author or name
            seen[message.id] = message
        cursor = page.before
        if limit and len(seen) >= limit:
            truncated = bool(cursor or len(seen) > limit)
            break
        if not cursor:
            break

    ids = sorted(seen)[-limit:] if limit else sorted(seen)
    return Archive(name, 'Telegram HTTP', pages, {mid: seen[mid] for mid in ids}, {},
                   f'https://t.me/{username}', 'web', [], window_limited=truncated)


def archive_from_url(args) -> Archive:
    link = parse_link(args.export)
    settings = args.config.telegram
    limit = args.limit if args.limit is not None else settings.limit
    mode = args.telegram_source or settings.source
    if mode == 'web' and (link.kind != 'public' or args.telegram_login):
        raise ValueError('Для авторизации и закрытых ссылок используй --telegram-source mtproto.')
    if link.kind == 'public' and mode != 'mtproto' and not args.telegram_login:
        try:
            archive = archive_from_web(link.value, limit, settings.timeout)
        except WebFeedUnavailable as error:
            if mode == 'web' or not (settings.api_id and settings.api_hash):
                raise ValueError(f'{error} Для группы используй --telegram-source mtproto с авторизованным аккаунтом.') from error
        else:
            if args.chat_link:
                archive.permalink = _link_prefix(args.chat_link)
            return archive
    from telegram_mtproto import archive_from_api

    archive = archive_from_api(link, limit, args.telegram_session or settings.session, args.telegram_login, settings)
    if args.chat_link:
        archive.permalink = _link_prefix(args.chat_link)
    return archive

"""Read Telegram channels and forums with an existing user authorization."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

from telegram_export import Archive, Message
from telegram_url import TelegramLink, display_date
from wiki_config import TelegramConfig


def archive_from_api(link: TelegramLink, limit: int, session: Path | None, login: bool, settings: TelegramConfig) -> Archive:
    try:
        from telethon import TelegramClient, errors, functions, types, utils
    except ImportError as error:
        raise ValueError('Для режима MTProto установи зависимость из requirements-mtproto.txt.') from error

    if not settings.api_id or not settings.api_hash:
        raise ValueError('Для MTProto заполни api_id и api_hash в секции [telegram] файла config.toml.')
    session = (session or Path('~/.local/share/telegram-wiki/telegram.session')).expanduser()
    if session.suffix != '.session':
        session = session.with_name(session.name + '.session')
    if not session.exists() and not login:
        raise ValueError('Сессия ещё не создана. Выполни --telegram-login --inspect из своего терминала.')
    if login and not sys.stdin.isatty():
        raise ValueError('Для --telegram-login открой интерактивный терминал.')
    if not session.exists():
        session.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(session, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)

    async def read():
        client = TelegramClient(str(session), settings.api_id, settings.api_hash, receive_updates=False,
                                timeout=settings.timeout, connection_retries=2, request_retries=3)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                if not login:
                    raise ValueError('Сессия Telegram просрочена. Выполни --telegram-login --inspect в терминале.')
                await client.start()
            return await _read_history(client, link, limit, functions, types, utils)
        finally:
            await client.disconnect()

    try:
        return asyncio.run(read())
    except errors.FloodWaitError as error:
        raise OSError(f'Telegram запросил паузу {error.seconds} с. Продолжи загрузку после неё.') from error
    except errors.RPCError as error:
        raise OSError(f'Telegram не разрешил или не смог выполнить запрос ({type(error).__name__}).') from error


async def _resolve_chat(client, link, functions, types):
    if link.kind == 'invite':
        invite = await client(functions.messages.CheckChatInviteRequest(hash=link.value))
        if not isinstance(invite, types.ChatInviteAlready):
            raise ValueError('Аккаунту нужен доступ к группе. Открой приглашение в Telegram и войди в группу там.')
        entity = invite.chat
    elif link.kind == 'private':
        channel = types.PeerChannel(int(link.value))
        try:
            entity = await client.get_entity(channel)
        except ValueError:
            entity = None
            async for dialog in client.iter_dialogs():
                if isinstance(dialog.entity, types.Channel) and dialog.entity.id == channel.channel_id:
                    entity = dialog.entity
                    break
            if entity is None:
                raise ValueError('Аккаунт не видит группу или канал из ссылки t.me/c/.') from None
    else:
        entity = await client.get_entity(link.value)
    if not isinstance(entity, types.Channel):
        raise ValueError('Генератор по ссылке поддерживает каналы и супергруппы с постоянными ссылками на сообщения.')
    return entity


async def _forum_topics(client, peer, functions, types):
    result = {}
    offset_date, offset_id, offset_topic = None, 0, 0
    while True:
        response = await client(functions.messages.GetForumTopicsRequest(
            peer=peer, offset_date=offset_date, offset_id=offset_id, offset_topic=offset_topic, limit=100,
        ))
        topics = [topic for topic in response.topics if isinstance(topic, types.ForumTopic)]
        if not topics:
            break
        for topic in topics:
            result[topic.id] = topic.title or f'Тема #{topic.id}'
        if len(result) >= response.count:
            break
        tail = topics[-1]
        dates = {message.id: message.date for message in response.messages if getattr(message, 'date', None)}
        last_date = tail.date if response.order_by_create_date else dates.get(tail.top_message, tail.date)
        cursor = last_date, tail.top_message, tail.id
        if cursor == (offset_date, offset_id, offset_topic):
            raise OSError('Telegram повторил страницу списка тем.')
        offset_date, offset_id, offset_topic = cursor
    return result


def _topic_of(row, reply, topics):
    if row.id in topics:
        return row.id
    if reply and getattr(reply, 'forum_topic', False):
        return getattr(reply, 'reply_to_top_id', None) or getattr(reply, 'reply_to_msg_id', None) or 1
    return 1


async def _read_history(client, link, limit, functions, types, utils):
    entity = await _resolve_chat(client, link, functions, types)
    peer = await client.get_input_entity(entity)
    topics = await _forum_topics(client, peer, functions, types) if entity.forum else {}
    trusted_topics = set(topics)
    messages = {}
    seen = 0
    limited = False
    async for row in client.iter_messages(peer, limit=(limit + 1) if limit else None):
        seen += 1
        if limit and seen > limit:
            limited = True
            break
        action = getattr(row, 'action', None)
        if entity.forum and isinstance(action, types.MessageActionTopicCreate):
            topics.setdefault(row.id, action.title)
            trusted_topics.add(row.id)
        reply = getattr(row, 'reply_to', None)
        topic = _topic_of(row, reply, topics) if entity.forum else 0
        if topic:
            topics.setdefault(topic, 'Общая' if topic == 1 else f'Тема #{topic}')
        sender = getattr(row, 'sender', None)
        author = (getattr(row, 'post_author', None) or (utils.get_display_name(sender) if sender else '')
                  or (entity.title if entity.broadcast else 'Участник Telegram'))
        messages[row.id] = Message(
            id=row.id, author=author, date=display_date(getattr(row, 'date', None)),
            text=getattr(row, 'message', None) or '',
            reply=getattr(reply, 'reply_to_msg_id', None) or 0,
            topic=topic, media=bool(getattr(row, 'media', None)),
            service=isinstance(row, types.MessageService),
        )
    if not messages:
        raise ValueError('У выбранного чата нет сообщений, доступных аккаунту.')
    if link.kind == 'public' and entity.username:
        prefix = f'https://t.me/{entity.username.lower()}'
    else:
        prefix = f'https://t.me/c/{entity.id}'
    return Archive(entity.title, 'Telegram MTProto', 1, dict(sorted(messages.items())), topics,
                   prefix, 'mtproto', [], topic_links=trusted_topics, window_limited=limited)

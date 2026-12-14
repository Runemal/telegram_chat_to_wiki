"""Regression tests for reading links without Telegram accounts or model calls."""

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telegram_export import metadata
from telegram_mtproto import _read_history
from telegram_url import TelegramLink, WebFeed, archive_from_web, parse_link


def page(ids, before=None):
    feed = WebFeed('example')
    pagination = (f'<a class="js-messages_more" data-before="{before}"></a>' if before else '')
    entries = ''.join(
        f'<div class="tgme_widget_message" data-post="example/{mid}">'
        f'<a class="tgme_widget_message_reply" href="/example/{mid-1}">Ответ</a>'
        '<div class="tgme_widget_message_text">Первый абзац<br>Второй абзац</div>'
        '<a class="tgme_widget_message_date"><time datetime="2026-03-14T12:00:00+00:00"></time></a>'
        '</div>'
        for mid in ids
    )
    feed.feed('<meta property="og:title" content="Тестовый канал">' + pagination + entries)
    feed.close()
    return feed


class WebSource(unittest.TestCase):
    def test_pagination_keeps_recent_ids_and_reply_links(self):
        with patch('telegram_url._web_page', side_effect=[page([12, 13], 12), page([10, 11])]) as fetch:
            result = archive_from_web('example', 3)
        self.assertEqual(fetch.call_args_list[1].args, ('example', 12, 25))
        self.assertEqual(list(result.messages), [11, 12, 13])
        self.assertEqual(result.messages[12].reply, 11)
        self.assertEqual(result.messages[12].text, 'Первый абзац\nВторой абзац')
        self.assertTrue(result.window_limited)
        self.assertEqual(result.permalink, 'https://t.me/example')

    def test_repeated_page_reports_incomplete_read(self):
        with patch('telegram_url._web_page', side_effect=[page([12, 13], 12), page([12, 13], 12)]):
            with self.assertRaises(OSError):
                archive_from_web('example', 5)

    def test_link_forms(self):
        self.assertEqual(parse_link('https://t.me/s/Example/102'), TelegramLink('public', 'example'))
        self.assertEqual(parse_link('https://t.me/c/9876/21/102'), TelegramLink('private', '9876'))
        self.assertEqual(parse_link('https://t.me/+test_invite'), TelegramLink('invite', 'test_invite'))
        with self.assertRaises(ValueError):
            parse_link('https://t.me.example.com/example')


class ForumSource(unittest.IsolatedAsyncioTestCase):
    async def test_topic_catalog_and_replies_in_recent_window(self):
        class Channel(SimpleNamespace):
            pass

        class PeerChannel(SimpleNamespace):
            def __init__(self, value):
                super().__init__(id=value)

        class ForumTopic(SimpleNamespace):
            pass

        class Service(SimpleNamespace):
            pass

        class TopicCreated(SimpleNamespace):
            pass

        fake_types = SimpleNamespace(Channel=Channel, PeerChannel=PeerChannel, ForumTopic=ForumTopic,
                                     MessageService=Service, MessageActionTopicCreate=TopicCreated)
        fake_functions = SimpleNamespace(messages=SimpleNamespace(GetForumTopicsRequest=SimpleNamespace))
        stamp = datetime(2026, 3, 14, tzinfo=timezone.utc)
        entity = Channel(id=8765, username=None, forum=True, broadcast=False, title='Тестовый форум')

        class Client:
            async def get_entity(self, peer):
                return entity

            async def get_input_entity(self, requested):
                return requested

            async def __call__(self, request):
                return SimpleNamespace(
                    count=2, messages=[], order_by_create_date=False,
                    topics=[ForumTopic(id=1, title='Общая'), ForumTopic(id=33, title='Сборки')],
                )

            async def iter_messages(self, peer, limit):
                for i, reply in [(90, SimpleNamespace(forum_topic=True, reply_to_top_id=33, reply_to_msg_id=89)),
                                 (85, None), (70, None)]:
                    yield SimpleNamespace(id=i, sender='Имя в группе', date=stamp, message='Тест',
                                          reply_to=reply, media=None)

        result = await _read_history(Client(), TelegramLink('private', '8765'), 2,
                                     fake_functions, fake_types, SimpleNamespace(get_display_name=lambda s: s))
        self.assertEqual(result.permalink, 'https://t.me/c/8765')
        self.assertEqual(list(result.messages), [85, 90])
        self.assertEqual(result.messages[90].topic, 33)
        self.assertEqual(result.messages[90].reply, 89)
        self.assertEqual(result.messages[85].topic, 1)
        self.assertTrue(result.window_limited)
        self.assertTrue(next(t for t in metadata(result)[1] if t['id'] == 33)['hasLink'])


if __name__ == '__main__':
    unittest.main()

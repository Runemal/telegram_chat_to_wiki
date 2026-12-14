"""Subject classification and incremental reuse."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from telegram_export import Archive, Message
from wiki import build_site
from wiki_config import PipelineConfig, WikiConfig, load_config
from wiki_model import InvalidAnswer
from wiki_topics import assign_topics
from wiki_update import _read_site, run_update


def article(number):
    return {
        'id': f'cases-{number}', 'category': 'cases', 'title': f'Карточка {number}',
        'lead': 'Описание', 'tags': ['тест'], 'status': None, 'fields': [], 'metric': None,
        'sources': [{'id': number, 'label': 'Источник', 'quote': f'Сообщение {number}'}],
    }


def groups(names):
    indices = {}
    for i, name in enumerate(names, 1):
        indices.setdefault(name, []).append(i)
    return {'groups': [{'topic': name, 'cards': cards} for name, cards in indices.items()]}


class WikiTopicsTest(unittest.TestCase):
    def test_auto_reuses_saved_topics_and_carries_new_ones_to_next_batch(self):
        cards = [dict(article(0), wikiTopic='PHP'), *(article(i) for i in range(1, 14))]
        model = Mock()

        def classify(prompt, payload, schema, validate):
            names = [topic['name'] for topic in payload['topics']]
            if len(payload['cards']) == 12:
                self.assertEqual(names, ['PHP'])
                self.assertEqual(payload['cards'][0]['title'], 'Карточка 1')
                return validate(groups(['php', 'Docker', *['docker'] * 10])), False
            self.assertEqual(names, ['PHP', 'Docker'])
            return validate(groups(['Docker'])), False

        model.json_call.side_effect = classify
        self.assertEqual(assign_topics(model, cards, ['PHP'], ()), ['PHP', 'Docker'])
        self.assertEqual([card['wikiTopic'] for card in cards], ['PHP', 'PHP', *['Docker'] * 12])

    def test_config_uses_ordered_closed_list_and_rejects_duplicate_names(self):
        with TemporaryDirectory() as work:
            path = Path(work) / 'config.toml'
            path.write_text('[wiki]\ntopics = [" Docker ", "PHP"]\n')
            profile = load_config(path).wiki
            self.assertEqual(profile.topics, ('Docker', 'PHP'))
            path.write_text('[wiki]\ntopics = [" Docker ", "docker"]\n')
            with self.assertRaisesRegex(ValueError, 'повторяющиеся'):
                load_config(path)

        model = Mock()

        def classify(prompt, payload, schema, validate):
            self.assertTrue(payload['fixed'])
            with self.assertRaises(InvalidAnswer):
                validate(groups(['Новая тема']))
            return validate(groups(['PHP'])), False

        model.json_call.side_effect = classify
        cards = [dict(article(1), wikiTopic='Старая тема')]
        self.assertEqual(assign_topics(model, cards, ['Старая тема'], profile.topics), ['Docker', 'PHP'])
        self.assertEqual(cards[0]['wikiTopic'], 'PHP')

    def test_update_classifies_existing_cards_without_reprocessing_messages(self):
        message = Message(1, date='01.12.2026', text='Сообщение 1')
        archive = Archive('Тест', 'JSON', 1, {1: message}, {}, 'https://t.me/test', 'JSON', [])
        args = SimpleNamespace(
            inspect=False, baseline_export=None, chat=None, recover=0, recover_id=[],
            patch=None, cache=None, chunk_chars=22000,
            config=SimpleNamespace(wiki=WikiConfig(), pipeline=PipelineConfig()),
        )
        with TemporaryDirectory() as work:
            output = Path(work) / 'wiki'
            build_site(output, archive, [article(1)], dict(
                chunkCount=1, processedChunks=1, selectionTopic=None,
            ))
            original = _read_site(output)
            model = Mock()
            model.json_call.side_effect = lambda prompt, payload, schema, validate: (
                validate(groups(['PHP'])), False
            )
            with patch('wiki.model_for', return_value=model):
                run_update(args, output, archive)
                run_update(args, output, archive)
            model.json_call.assert_called_once()
            updated = _read_site(output)
            self.assertEqual(updated['sync'], original['sync'])
            self.assertEqual(updated['wikiTopics'], ['PHP'])
            self.assertEqual(updated['cards'], [dict(original['cards'][0], wikiTopic='PHP')])
            self.assertIn('wikiTopics', (output / 'app.js').read_text())

            next_message = Message(2, date='02.12.2026', text='Сообщение 2')
            next_archive = Archive('Тест', 'JSON', 1, {1: message, 2: next_message}, {},
                                   'https://t.me/test', 'JSON', [])
            new_article = dict(article(2), fields=[{'label': 'Приём', 'text': 'Обновление'}],
                               sources=[{'id': 2, 'part': 1, 'label': 'Источник'}])

            def update(prompt, payload, schema, validate):
                if 'messages' in payload:
                    self.assertEqual([msg['id'] for msg in payload['messages']], [2])
                    return validate({'updates': [], 'cards': [new_article]}), False
                self.assertEqual(payload['topics'], [{'name': 'PHP', 'example': 'Карточка 1'}])
                self.assertEqual([c['title'] for c in payload['cards']], ['Карточка 2'])
                return validate(groups(['PHP'])), False

            model.reset_mock()
            model.json_call.side_effect = update
            with patch('wiki.model_for', return_value=model):
                run_update(args, output, next_archive)
                run_update(args, output, next_archive)
            self.assertEqual(model.json_call.call_count, 2)
            data = _read_site(output)
            self.assertEqual(data['wikiTopics'], ['PHP'])
            self.assertEqual([card['wikiTopic'] for card in data['cards']], ['PHP', 'PHP'])


if __name__ == '__main__':
    unittest.main()

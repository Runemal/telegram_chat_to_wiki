"""Profile precedence, transport secrets and prompt cache identity."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from wiki_config import load_config
from wiki_model import EXTRACT, EXTRACT_SCHEMA, Model
from telegram_export import Archive, Message
from wiki_update import _apply


class WikiProfileTest(unittest.TestCase):
    def test_toml_credentials_take_precedence_and_stay_out_of_repr(self):
        with TemporaryDirectory() as work:
            folder = Path(work)
            config = folder / 'profile.toml'
            config.write_text('''
[wiki]
focus = "веломастерская"
language = "English"
[model]
backend = "openai"
api_key = "profile-model-key"
temperature = 0.3
max_output_tokens = 1250
[telegram]
api_id = 12345
api_hash = "profile-telegram-key"
session = "session/local.session"
[pipeline]
output_dir = "site"
''', encoding='utf-8')
            with patch.dict(os.environ, {'WIKI_API_KEY': 'environment-key', 'TELEGRAM_API_ID': '99999',
                                        'TELEGRAM_API_HASH': 'environment-telegram-key'}):
                profile = load_config(config)
            self.assertEqual(profile.model.api_key, 'profile-model-key')
            self.assertEqual(profile.telegram.api_id, 12345)
            self.assertEqual(profile.telegram.api_hash, 'profile-telegram-key')
            self.assertEqual(profile.telegram.session, folder / 'session/local.session')
            self.assertEqual(profile.pipeline.output_dir, folder / 'site')
            self.assertNotIn('profile-model-key', repr(profile))
            self.assertNotIn('profile-telegram-key', repr(profile))

    def test_model_settings_are_used_without_sending_key_in_input(self):
        @contextmanager
        def server(request, timeout):
            request_body = json.loads(request.data)
            self.assertEqual(request.get_header('Authorization'), 'Bearer mock-key')
            self.assertEqual(request_body['max_tokens'], 1250)
            self.assertEqual(request_body['temperature'], 0.3)
            self.assertNotIn('mock-key', request.data.decode())
            self.assertIn('веломастерская', request_body['messages'][0]['content'])
            import io
            yield io.StringIO('{"choices":[{"message":{"content":"{\\"cards\\":[]}"}}]}')

        with TemporaryDirectory() as temp:
            path = Path(temp)
            model = Model('openai', 'https://example.test/v1', 'test-model', 8192, 10, path,
                          api_key='mock-key', temperature=0.3, max_output_tokens=1250,
                          focus='веломастерская')
            other = Model('openai', 'https://example.test/v1', 'test-model', 8192, 10, path,
                          temperature=0.3, max_output_tokens=1250, focus='керамика')
            self.assertNotEqual(model.cache_path(EXTRACT, '{}', EXTRACT_SCHEMA),
                                other.cache_path(EXTRACT, '{}', EXTRACT_SCHEMA))
            with patch('wiki_model.urlopen', side_effect=server):
                response, cached = model.json_call(EXTRACT, {}, EXTRACT_SCHEMA, lambda answer: answer)
            self.assertEqual(response, {'cards': []})
            self.assertFalse(cached)
            self.assertNotIn('mock-key', next(path.glob('*.json')).read_text())

    def test_old_flat_config_still_loads(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'config.toml'
            path.write_text('backend="ollama"\nmodel="legacy"\nchunk_chars=9000\n', encoding='utf-8')
            config = load_config(path)
            self.assertEqual(config.model.name, 'legacy')
            self.assertEqual(config.pipeline.chunk_chars, 9000)

    def test_patch_keeps_two_facts_from_one_source_and_sets_new_status(self):
        message = Message(8, text='Получено. Оплачено 500 ₽.')
        archive = Archive('Тест', 'JSON', 1, {8: message}, {}, 'https://t.me/c/42', 'JSON', [])
        card = {'id': 'purchases-7', 'category': 'purchases', 'status': 'заказано',
                'fields': [], 'topics': [0], 'sources': []}
        source = {'id': 8, 'label': 'Получение', 'quote': message.text}
        updates = [dict(card_id=card['id'], label='Оплата', text='500 ₽', status=None, sources=[source]),
                   dict(card_id=card['id'], label='Доставка', text='Получено', status='получено', sources=[source])]
        self.assertEqual(_apply([card], updates, [], archive, set()), (0, 1))
        self.assertEqual(len(card['fields']), 2)
        self.assertEqual(len(card['sources']), 1)
        self.assertEqual(card['status'], 'получено')
        self.assertEqual(_apply([card], updates, [], archive, set()), (0, 0))


if __name__ == '__main__':
    unittest.main()

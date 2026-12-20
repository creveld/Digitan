import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.character import UserCharacter
from core.constant import Constant
from core.error import InputError
from core.sql import Connect
from core.world import MapParser
from server import auth as auth_routes, score as score_routes


class WorldTokenCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'world-token.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('''INSERT INTO user(user_id, current_map, stamina, max_stamina_ts,
                character_id, is_skill_sealed, insight_state) VALUES (100, 'fixture', 12, 0, 0, 1, 0)''')
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.execute('''INSERT INTO character VALUES (0, 'fixture', 20,
                50, 50, 50, 50, 50, 50, 50, 50, 50, 'skill_fatalis', 1, 0, NULL, 0, 1)''')
            connection.execute('INSERT INTO user_char VALUES (100, 0, 1, 0, 0, 0, 0)')
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(score_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (auth_routes, score_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch.object(MapParser, 'get_world_info', return_value={
            'chapter': 1, 'stamina_cost': 2, 'steps': [{'position': 0, 'capture': 3}]})
        replacement.start()
        self.addCleanup(replacement.stop)
        replacement = patch.object(UserCharacter, 'database_table_name', 'user_char')
        replacement.start()
        self.addCleanup(replacement.stop)

    def change(self, sql, values=()):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql, values)
            connection.commit()

    def stamina(self, value):
        timestamp = int(time.time() * 1000) + (Constant.MAX_STAMINA - value) * Constant.STAMINA_RECOVER_TICK
        self.change('UPDATE user SET stamina=?, max_stamina_ts=?', (value, timestamp))

    def query(self, authenticated=True, **params):
        with self.app.test_client() as client:
            return client.get('/score/token/world', query_string={'song_id': 'fixture-song', 'difficulty': 2, **params},
                              headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (connection.execute('SELECT * FROM user ORDER BY user_id').fetchall(),
                    connection.execute('SELECT * FROM songplay_token ORDER BY token').fetchall())

    def test_failed_start_preserves_existing_course_token_and_stamina(self):
        self.change('''INSERT INTO songplay_token VALUES ('c_existing', 100, NULL, NULL,
            'fixture-course', 2, 200, 3, 1, 100, 0, 0, '', '', 0)''')
        self.stamina(0)
        before = self.state()
        self.assertFalse(self.query()['success'])
        self.assertEqual(self.state(), before)

    def test_late_response_failure_rolls_back_token_replacement_and_debit(self):
        self.assertTrue(self.query()['success'])
        before = self.state()
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture world response failure')):
            self.assertFalse(self.query()['success'])
        self.assertEqual(self.state(), before)

    def test_concurrent_starts_cannot_spend_same_stamina_twice(self):
        self.stamina(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.query(), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        users, tokens = self.state()
        self.assertEqual(len(tokens), 1)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT stamina FROM user').fetchone()[0], 0)

    def test_fatalis_requires_full_doubled_cost_before_mutation(self):
        self.change('UPDATE user SET is_skill_sealed=0')
        self.stamina(2)
        before = self.state()
        self.assertFalse(self.query()['success'])
        self.assertEqual(self.state(), before)
        self.stamina(4)
        result = self.query()
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['stamina'], 0)

    def test_chinatsu_parameters_match_persisted_flags(self):
        self.change("UPDATE character SET skill_id='skill_chinatsu'")
        result = self.query(skill_id='skill_chinatsu', is_skill_sealed='false')
        self.assertTrue(result['success'])
        users, tokens = self.state()
        self.assertEqual(len(tokens), 1)
        flags = tokens[0][13]
        self.assertEqual(len(flags), 7)
        self.assertEqual(result['value']['play_parameters']['skill_chinatsu'],
                         [Constant.WORLD_VALUE_NAME_ENUM[int(flag)] for flag in flags])
        self.assertEqual(result['value']['stamina'], 10)

    def test_invalid_partner_and_play_flags_preserve_pending_token(self):
        self.assertTrue(self.query()['success'])
        before = self.state()
        for params in ({'character_id': value} for value in ('', 'bad', '-1', '2147483648')):
            self.assertFalse(self.query(**params)['success'])
            self.assertEqual(self.state(), before)
        for name in ('is_skill_sealed', 'is_char_uncapped_override'):
            for value in ('', 'False', '0', 'bad'):
                self.assertFalse(self.query(**{name: value})['success'])
                self.assertEqual(self.state(), before)
        for name, values in (('character_id', ['0', '0']), ('is_skill_sealed', ['true', 'false']),
                             ('is_char_uncapped_override', ['true', 'false'])):
            self.assertFalse(self.query(**{name: values})['success'])
            self.assertEqual(self.state(), before)

    def test_unauthenticated_start_preserves_state(self):
        before = self.state()
        self.assertFalse(self.query(authenticated=False)['success'])
        self.assertEqual(self.state(), before)

    def test_invasion_start_omits_skill_arrays_and_old_partner_flags(self):
        self.change('UPDATE user SET is_skill_sealed=0, insight_state=3')
        for skill in ('skill_ilith_ivy', 'skill_hikari_vanessa', 'skill_chinatsu'):
            self.change('UPDATE character SET skill_id=?', (skill,))
            with patch('core.score.choices', return_value=[1]):
                result = self.query(skill_id=skill, is_skill_sealed='false')
            self.assertTrue(result['success'])
            self.assertEqual(result['value']['play_parameters'], {'invasion_start': True})
            token = self.state()[1][0]
            self.assertEqual(token[12:15], (None, None, 1))

    def test_invasion_hard_keeps_required_skill_arrays(self):
        self.change('UPDATE user SET is_skill_sealed=0, insight_state=3')
        for skill, count in (('skill_ilith_ivy', 5), ('skill_hikari_vanessa', 5), ('skill_chinatsu', 7)):
            self.change('UPDATE character SET skill_id=?', (skill,))
            with patch('core.score.choices', return_value=[2]):
                result = self.query(skill_id=skill, is_skill_sealed='false')
            self.assertTrue(result['success'])
            parameters = result['value']['play_parameters']
            self.assertEqual(set(parameters), {skill, 'invasion_hard'})
            self.assertTrue(parameters['invasion_hard'])
            self.assertEqual(len(parameters[skill]), count)
            self.assertTrue(set(parameters[skill]) <= {'frag', 'prog', 'over', 'step'})
            token = self.state()[1][0]
            self.assertEqual(len(token[13 if skill == 'skill_chinatsu' else 12]), count)

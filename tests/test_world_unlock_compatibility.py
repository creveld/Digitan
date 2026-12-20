import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.sql import Connect
from core.user import UserOnline
from core.world import MapParser, UserMap
from server import auth as auth_routes, world as world_routes


class WorldUnlockCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'world.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.execute('INSERT INTO user(user_id, current_map) VALUES (100, ?)', ('old-map',))
            connection.commit()
        self.raw = {'chapter': 1, 'steps': [{'position': 0, 'capture': 3}],
                    'requires': [{'type': 'pack', 'id': 'lephon'}]}
        self.maps = {}
        self.app = Flask(__name__)
        self.app.register_blueprint(world_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (world_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch.object(MapParser, 'get_world_info', lambda map_id: self.maps.get(map_id, self.raw))
        replacement.start()
        self.addCleanup(replacement.stop)
        replacement = patch.object(MapParser, 'chapter_info', {1: ['fixture', 'normal', 'repeatable'], 2: ['other-chapter']})
        replacement.start()
        self.addCleanup(replacement.stop)

    def execute(self, sql, parameters=()):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql, parameters)
            connection.commit()

    def grant(self, kind, identifier):
        self.execute('INSERT INTO user_item VALUES (100, ?, ?, 1)', (identifier, kind))

    def unlock(self):
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            return UserMap(cursor, 'fixture', UserOnline(cursor, 100)).unlock()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('SELECT curr_position, curr_capture, is_locked FROM user_world WHERE user_id=100 AND map_id=?', ('fixture',)).fetchone()

    def test_new_requirements_enforce_all_main_and_any_alternative(self):
        self.raw['requires'].append({'type': 'single', 'id': 'main-song'})
        self.raw['requires_any'] = [{'type': 'pack', 'id': 'alternate-pack'}, {'type': 'single', 'id': 'alternate-song'}]
        self.assertFalse(self.unlock())
        self.grant('pack', 'lephon')
        self.assertFalse(self.unlock())
        self.grant('single', 'main-song')
        self.assertFalse(self.unlock())
        self.grant('single', 'alternate-song')
        self.assertTrue(self.unlock())
        self.assertEqual(self.state(), (0, 0, 0))

    def test_present_empty_requirements_suppress_legacy_fields(self):
        self.raw.update(requires=[], requires_any=[], require_type='pack', require_id='missing')
        self.assertTrue(self.unlock())

    def test_legacy_scalar_and_array_require_all_owned_ids(self):
        del self.raw['requires']
        self.raw.update(require_type='pack', require_id='lephon')
        self.assertFalse(self.unlock())
        self.grant('pack', 'lephon')
        self.raw['require_id'] = ['lephon', 'second-pack']
        self.assertFalse(self.unlock())
        self.grant('pack', 'second-pack')
        self.assertTrue(self.unlock())

    def test_character_and_chapter_positions_include_repeatable_maps(self):
        self.raw['requires'] = [{'type': 'character', 'id': '99'}, {'type': 'chapter_step', 'value': 7}]
        self.assertFalse(self.unlock())
        for table in ('user_char', 'user_char_full'):
            self.execute(f'INSERT INTO {table}(user_id, character_id) VALUES (100, 99)')
        self.execute('INSERT INTO user_world VALUES (100, ?, 4, 0, 0)', ('normal',))
        self.execute('INSERT INTO user_world VALUES (100, ?, 2, 0, 0)', ('repeatable',))
        self.execute('INSERT INTO user_world VALUES (100, ?, 100, 0, 0)', ('other-chapter',))
        self.assertFalse(self.unlock())
        self.execute('UPDATE user_world SET curr_position=3 WHERE map_id=?', ('repeatable',))
        self.assertTrue(self.unlock())

    def test_client_local_requirements_do_not_create_or_charge_currency(self):
        self.raw['requires'] = [{'type': 'fragment', 'value': 500}, {'type': 'chart_unlock', 'id': 'fixture2'},
                                {'type': 'future-type', 'id': 'future'}]
        self.raw['requires_any'] = [{'type': 'pack', 'id': 'missing'}, {'type': 'chart_unlock', 'id': 'fixture3'}]
        self.assertTrue(self.unlock())
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM user_item').fetchall(), [])
            self.assertEqual(connection.execute('SELECT current_map FROM user WHERE user_id=100').fetchone()[0], 'old-map')

    def test_failed_unlock_and_repeated_success_preserve_progress(self):
        self.execute('INSERT INTO user_world VALUES (100, ?, 4, 1.5, 1)', ('fixture',))
        self.assertFalse(self.unlock())
        self.assertEqual(self.state(), (4, 1.5, 1))
        self.grant('pack', 'lephon')
        self.assertTrue(self.unlock())
        self.execute('UPDATE user_world SET curr_position=3, curr_capture=1.25 WHERE map_id=?', ('fixture',))
        self.assertTrue(self.unlock())
        self.assertEqual(self.state(), (3, 1.25, 0))

    def test_route_denial_uses_protocol_envelope_and_requires_auth(self):
        with self.app.test_client() as client:
            unauthenticated = client.post('/world/map/me', data={'map_id': 'fixture'}).get_json()
            self.assertFalse(unauthenticated['success'])
            self.assertIsNone(self.state())
            result = client.post('/world/map/me', data={'map_id': 'fixture'}, headers={'Authorization': 'Bearer test-token'})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.get_json(), {'success': False, 'error_code': 108})
            self.grant('pack', 'lephon')
            accepted = client.post('/world/map/me', data={'map_id': 'fixture'}, headers={'Authorization': 'Bearer test-token'}).get_json()
            self.assertTrue(accepted['success'])
            self.assertIs(accepted['value']['is_locked'], False)

    def test_packaged_lephon_map_requires_owned_pack(self):
        self.raw = json.loads(Path('database/map/lephon_nell.json').read_text(encoding='utf-8'))
        self.assertFalse(self.unlock())
        self.grant('pack', 'lephon')
        self.assertTrue(self.unlock())

    def test_chapter_completion_counts_repeatables_and_defers_special_local_gates(self):
        self.raw['steps'] = [{'position': i, 'capture': 3} for i in range(3)]
        self.raw['requires'] = [{'type': 'chapter_maps', 'value': 2}]
        self.assertFalse(self.unlock())
        self.execute('INSERT INTO user_world VALUES (100, ?, 2, 0, 0)', ('normal',))
        self.execute('INSERT INTO user_world VALUES (100, ?, 1, 0, 0)', ('repeatable',))
        self.assertFalse(self.unlock())
        self.execute('UPDATE user_world SET curr_position=2 WHERE map_id=?', ('repeatable',))
        self.assertTrue(self.unlock())
        self.raw['requires'] = [{'type': 'chapter_maps', 'value': 3}]
        self.execute('UPDATE user_world SET is_locked=1 WHERE map_id=?', ('fixture',))
        self.assertFalse(self.unlock())
        with patch.object(MapParser, 'chapter_info', {1: ['fixture', 'normal', 'repeatable', 'finale']}):
            self.maps['finale'] = dict(self.raw, require_localunlock_challengeid='finale')
            self.execute('INSERT INTO user_world VALUES (100, ?, 2, 0, 0)', ('finale',))
            with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
                arcmap = UserMap(cursor, 'fixture', UserOnline(cursor, 100))
                arcmap.select()
                self.assertIsNone(arcmap.server_requirement_met(self.raw['requires'][0]))
            self.assertTrue(self.unlock())

    def test_legacy_numeric_default_matches_client_and_hidden_maps_do_not_count(self):
        del self.raw['requires']
        self.raw['require_type'] = 'chapter_step'
        self.assertTrue(self.unlock())
        self.execute('UPDATE user_world SET is_locked=1 WHERE map_id=?', ('fixture',))
        self.raw['require_value'] = 10
        self.execute('INSERT INTO user_world VALUES (100, ?, 100, 0, 0)', ('lephon_nell',))
        self.execute('UPDATE user_world_map SET lephon_nell_state=4 WHERE user_id=100')
        with patch.object(MapParser, 'chapter_info', {1: ['fixture', 'lephon_nell']}):
            self.assertFalse(self.unlock())

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask, request

from core.config_manager import Config
from core.constant import Constant
from core.save import FINALE_SEAL_UNLOCK_KEYS, SaveData
from core.mission import M15
from core.score import Potential, Score, UserScore
from core.sql import Connect
from core.user import UserOnline
from core.world import BaseWorldPlay
from server import others
from server import auth as auth_routes, user as user_routes
from server import purchase as purchase_routes
from server import mission as mission_routes
from server import get_bps


class ClientPrefixTests(unittest.TestCase):
    def test_both_binary_api_prefixes_resolve_same_authenticated_handler(self):
        app = Flask(__name__)
        for blueprint in get_bps():
            app.register_blueprint(blueprint)
        endpoints = []
        with app.test_client() as client:
            for prefix in ('', '/brieflywingtip/41', '/coordinatedballetclock/42'):
                path = prefix + '/featurestatus/me/purchase'
                endpoint, _ = app.url_map.bind('localhost').match(path, method='GET')
                endpoints.append(app.view_functions[endpoint])
                self.assertEqual(client.get(path).get_json(),
                                 {'success': False, 'error_code': -4})
        self.assertTrue(all(handler is endpoints[0] for handler in endpoints))
        with app.test_client() as client:
            for prefix in ('', '/brieflywingtip/41', '/coordinatedballetclock/42'):
                for suffix, method in (('/account/oauth', 'POST'),
                                       ('/purchase/me/ticket', 'POST'),
                                       ('/purchase/me/ticket/restore', 'POST'),
                                       ('/purchase/paymentlink', 'GET'),
                                       ('/user/me/migration_code', 'GET')):
                    path = prefix + suffix
                    endpoint, _ = app.url_map.bind('localhost').match(path, method=method)
                    response = client.open(path, method=method)
                    expected = 151 if suffix == '/account/oauth' else -4
                    self.assertEqual(response.get_json(), {'success': False, 'error_code': expected})
            for provider in ('google', 'apple', 'facebook', 'facebook-limited'):
                response = client.post('/auth/login/oauth/' + provider)
                self.assertEqual(response.get_json(), {'success': False, 'error_code': 151})


class SaveUnlockTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.executescript(Path('database/init/tables.sql').read_text())
        self.cursor = self.connection.cursor()
        self.user = SimpleNamespace(user_id=100)
        self.addCleanup(self.connection.close)

    def test_full_unlock_survives_repeated_download_upload(self):
        save = SaveData(self.cursor)
        sticker = sorted(Constant.STICKER_UNLOCK_KEY)[0]
        save.unlocklist_data = [
            {'unlock_key': sticker, 'complete': 0},
            {'unlock_key': sticker, 'complete': 1, 'metadata': 'keep'},
            {'unlock_key': 'example', 'complete': 0},
        ]
        save.scores_data = [{'song_id': 'example', 'score': 9000000}]
        save.story_data = [{'c': False, 'r': False, 'unknown': 7}]
        save.update_all(self.user)

        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            first = projected.to_dict()
            projected.update_all(self.user)
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            second = projected.to_dict()

        self.assertEqual(first['unlocklist'], second['unlocklist'])
        keys = [entry['unlock_key'] for entry in second['unlocklist']['']]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(Constant.STICKER_UNLOCK_KEY.issubset(keys))
        self.assertEqual(second['scores'][''], save.scores_data)
        self.assertEqual(second['story'][''][0], {'c': True, 'r': True, 'unknown': 7})
        self.assertEqual(second['unlocklist'][''][0]['metadata'], 'keep')

    def test_disabled_unlock_preserves_uploaded_save(self):
        save = SaveData(self.cursor)
        save.unlocklist_data = [{'unlock_key': 'example', 'complete': 2}]
        save.story_data = [{'c': False, 'r': True}]
        save.installid_data = 'client-install'
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            result = SaveData(self.cursor)
            result.select_all(self.user)
        self.assertEqual(result.unlocklist_data, save.unlocklist_data)
        self.assertEqual(result.story_data, save.story_data)
        self.assertEqual(result.installid_data, save.installid_data)

    def test_fresh_save_sticker_projection_is_stable(self):
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            save = SaveData(self.cursor)
            save.select_all(self.user)
            first = json.dumps(save.unlocklist_data)
            save.select_all(self.user)
        self.assertEqual(json.dumps(save.unlocklist_data), first)
        self.assertEqual(len(save.unlocklist_data), len(Constant.STICKER_UNLOCK_KEY) + len(FINALE_SEAL_UNLOCK_KEYS) + 24)

    def test_unlock_projection_never_lowers_existing_challenge_progress(self):
        save = SaveData(self.cursor)
        save.unlocklist_data = [
            {'unlock_key': 'new-client-challenge', 'complete': 25},
            {'unlock_key': 'legacy101', 'complete': 200},
            {'unlock_key': 'aegleseeker|2|3|example', 'complete': 15},
        ]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
        self.assertEqual(projected.unlocklist_data[:3], save.unlocklist_data)

    def test_type109_projection_sets_completion_bits_and_keeps_high_bits(self):
        save = SaveData(self.cursor)
        values = (0, 1, 2, 3, 4, 8, 255, 1 << 24)
        save.unlocklist_data = [
            {'unlock_key': f'fixture|2|109|{index}', 'complete': value,
             'metadata': 'keep'}
            for index, value in enumerate(values, 10)
        ]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            for row, value in zip(projected.unlocklist_data, values):
                self.assertTrue(row['complete'] & 1)
                self.assertTrue(row['complete'] & 2)
                self.assertEqual(row['complete'] & ~3, value & ~3)
                self.assertEqual(row['metadata'], 'keep')
            first = projected.unlocklist_data
            projected.update_all(self.user)
            projected.select_all(self.user)
            self.assertEqual(projected.unlocklist_data, first)

    def test_type110_projection_reaches_client_threshold_without_losing_progress(self):
        save = SaveData(self.cursor)
        values = (0, 1, 199999, 200000, 250000)
        save.unlocklist_data = [
            {'unlock_key': f'fixture{index}|2|110', 'complete': value}
            for index, value in enumerate(values)
        ]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
        for row, value in zip(projected.unlocklist_data, values):
            self.assertGreater(row['complete'], 199999)
            self.assertGreaterEqual(row['complete'], value)

    def test_type107_projection_completes_spelling_counter(self):
        save = SaveData(self.cursor)
        values = (0, 1, 7, 8, 20)
        save.unlocklist_data = [
            {'unlock_key': f'fixture{index}|2|107', 'complete': value}
            for index, value in enumerate(values)
        ]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
        for row, value in zip(projected.unlocklist_data, values):
            self.assertGreater(min(max(row['complete'], 0), 8), 7)
            self.assertGreaterEqual(row['complete'], value)

    def test_known_story_prerequisites_survive_fresh_and_existing_save_round_trips(self):
        for existing in ([], [{'ma': 15, 'mi': 6, 'c': False, 'r': False,
                              'metadata': 'keep'}]):
            save = SaveData(self.cursor)
            save.story_data = existing
            save.update_all(self.user)
            with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
                projected = SaveData(self.cursor)
                projected.select_all(self.user)
                for major in (15, 16):
                    rows = [row for row in projected.story_data
                            if (row['ma'], row['mi']) == (major, 6)]
                    self.assertEqual(len(rows), 1)
                    self.assertIs(rows[0]['c'], True)
                    self.assertIs(rows[0]['r'], True)
                if existing:
                    self.assertEqual(projected.story_data[0]['metadata'], 'keep')
                first = projected.story_data
                projected.update_all(self.user)
                projected.select_all(self.user)
                self.assertEqual(projected.story_data, first)

    def test_macula_journal_prerequisite_fills_fresh_save_and_preserves_existing_state(self):
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            fresh = SaveData(self.cursor)
            self.assertFalse(fresh.select_all(self.user))
            rows = [row for row in fresh.story_data if (row['ma'], row['mi']) == (23, 6)]
            self.assertEqual(rows, [{'ma': 23, 'mi': 6, 'c': True, 'r': True}])
            self.assertEqual(fresh.scores_data, [])

        save = SaveData(self.cursor)
        save.story_data = [{'ma': 23, 'mi': 6, 'c': False, 'r': False, 'metadata': 'keep'}]
        save.unlocklist_data = [{'unlock_key': 'undyingmacula_challenge|0', 'complete': 0}]
        save.scores_data = [{'song_id': 'uploaded', 'score': 1234567}]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            original = SaveData(self.cursor)
            original.select_all(self.user)
            self.assertEqual(original.story_data, save.story_data)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            rows = [row for row in projected.story_data if (row['ma'], row['mi']) == (23, 6)]
            self.assertEqual(rows, [{'ma': 23, 'mi': 6, 'c': True, 'r': True, 'metadata': 'keep'}])
            self.assertEqual(projected.unlocklist_data[0], save.unlocklist_data[0])
            self.assertEqual(projected.scores_data, save.scores_data)
            raw = self.cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0]
            self.assertEqual(json.loads(raw)[''], save.story_data)
            projected.update_all(self.user)
            first = projected.to_dict()
            projected.select_all(self.user)
            self.assertEqual(projected.to_dict()['story'], first['story'])

    def test_fresh_full_unlock_includes_binary_proven_story_display_rows(self):
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            self.assertFalse(projected.select_all(self.user))
            for key in ((3, 12), (18, 8), (22, 5), (103, 1)):
                with self.subTest(story=key):
                    rows = [row for row in projected.story_data
                            if (row['ma'], row['mi']) == key]
                    self.assertEqual(rows, [{'ma': key[0], 'mi': key[1], 'c': True, 'r': True}])
            self.assertEqual(projected.scores_data, [])
            self.assertEqual(self.cursor.execute('SELECT count(*) FROM user_save').fetchone()[0], 0)

    def test_story_display_projection_preserves_metadata_stages_and_saved_state(self):
        save = SaveData(self.cursor)
        save.story_data = [{'ma': 22, 'mi': 5, 'c': False, 'r': False, 'metadata': 'keep'}]
        save.unlocklist_data = [{'unlock_key': 'fixture_challenge|0|102', 'complete': 2}]
        save.scores_data = [{'song_id': 'uploaded', 'score': 9876543}]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            original = SaveData(self.cursor)
            original.select_all(self.user)
            self.assertEqual(original.story_data, save.story_data)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            self.assertEqual(projected.story_data[0],
                             {'ma': 22, 'mi': 5, 'c': True, 'r': True, 'metadata': 'keep'})
            self.assertEqual(projected.unlocklist_data[0], save.unlocklist_data[0])
            self.assertEqual(projected.scores_data, save.scores_data)
            stored = self.cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0]
            self.assertEqual(json.loads(stored)[''], save.story_data)
            first = projected.story_data
            projected.update_all(self.user)
            projected.select_all(self.user)
            self.assertEqual(projected.story_data, first)
            for key in ((3, 12), (18, 8), (22, 5), (103, 1)):
                self.assertEqual(sum((row['ma'], row['mi']) == key for row in projected.story_data), 1)

    def test_act2_story_projection_preserves_existing_row_metadata_and_read_state_when_disabled(self):
        save = SaveData(self.cursor)
        save.story_data = [{'ma': 103, 'mi': 1, 'c': False, 'r': False, 'metadata': 'keep'}]
        save.finalestate_data = 'preserve finale state'
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            original = SaveData(self.cursor)
            original.select_all(self.user)
            self.assertEqual(original.story_data, save.story_data)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            rows = [row for row in projected.story_data if (row['ma'], row['mi']) == (103, 1)]
            self.assertEqual(rows, [{'ma': 103, 'mi': 1, 'c': True, 'r': True, 'metadata': 'keep'}])
            self.assertEqual(projected.finalestate_data, save.finalestate_data)
            stored = self.cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0]
            self.assertEqual(json.loads(stored)[''], save.story_data)

    def test_typed_unlock_keys_do_not_match_unrelated_suffixes(self):
        save = SaveData(self.cursor)
        save.unlocklist_data = [
            {'unlock_key': key, 'complete': 1}
            for key in ('unrelated101', 'unrelated112', 'fixture|2|1109|0',
                        'fixture|2|3|109|0', 'fixture|2|101|extra',
                        'fixture|2|112|extra', 'unrelated110', 'unrelated107')
        ]
        save.unlocklist_data += [
            {'unlock_key': 'fixture|2|101', 'complete': 0},
            {'unlock_key': 'fixture|2|112', 'complete': 0},
            {'unlock_key': 'advanced|4|112', 'complete': 1200},
        ]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
        self.assertEqual(projected.unlocklist_data[:8], save.unlocklist_data[:8])
        self.assertEqual([row['complete'] for row in projected.unlocklist_data[8:11]],
                         [100, 999, 1200])

    def test_insight_story_rows_preserve_metadata_and_survive_save_round_trip(self):
        save = SaveData(self.cursor)
        save.story_data = [{'ma': 20, 'mi': 4, 'c': False, 'r': True, 'metadata': 'keep'},
                           {'ma': 99, 'mi': 1, 'c': True, 'r': True, 'future': 7}]
        save.scores_data = [{'song_id': 'uploaded', 'score': 1234567}]
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            projected = SaveData(self.cursor)
            projected.select_all(self.user)
            first = projected.to_dict()
            for minor in range(1, 9):
                rows = [row for row in projected.story_data
                        if (row['ma'], row['mi']) == (20, minor)]
                self.assertEqual(len(rows), 1)
                self.assertIs(rows[0]['c'], True)
                self.assertIs(rows[0]['r'], True)
            self.assertEqual(projected.story_data[0]['metadata'], 'keep')
            self.assertEqual(projected.story_data[1], save.story_data[1])
            projected.update_all(self.user)
            restored = SaveData(self.cursor)
            restored.select_all(self.user)
            self.assertEqual(restored.to_dict()['story'], first['story'])
            self.assertEqual(restored.scores_data, save.scores_data)


class WorldScoreResponseTests(unittest.TestCase):
    def test_previous_progress_uses_client_field_names(self):
        arcmap = SimpleNamespace(
            rewards_for_climbing_to_dict=lambda: [], map_id='fixture',
            curr_position=8, curr_capture=2.5, prev_position=6,
            prev_capture=1.25, is_locked=False, beyond_health=0,
            steps_modified=False, lephon_active=False, lephon_final=False,
            is_linkplay_allowed=False, steps_for_climbing=[])
        user = SimpleNamespace(user_id=100, current_map=arcmap,
                               stamina=SimpleNamespace(stamina=10, max_stamina_ts=0),
                               world_mode_locked_end_ts=0, beyond_boost_gauge=0,
                               cores=[])
        play = BaseWorldPlay(user=user, user_play=SimpleNamespace(
            stamina_multiply=1, fragment_multiply=100, prog_boost_multiply=0))
        play.character_used = SimpleNamespace(
            character_id=0, level=SimpleNamespace(exp=0, level=1),
            frag_value=50, prog_value=50, overdrive_value=50,
            skill_id_displayed='')
        with patch.object(BaseWorldPlay, 'base_progress', 2.0), \
                patch.object(BaseWorldPlay, 'final_progress', 3.0), \
                patch.object(BaseWorldPlay, 'partner_multiply', 1.0):
            result = play.to_dict()['user_map']
        self.assertEqual(result['prev_position'], 6)
        self.assertEqual(result['prev_capture'], 1.25)
        self.assertEqual(result['curr_position'], 8)
        self.assertEqual(result['curr_capture'], 2.5)


class MissionStateTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = str(Path(self.directory.name) / 'missions.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, ?)',
                               ('test-token', 100))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(mission_routes.bp)
        self.app.register_blueprint(others.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (mission_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch.object(UserOnline, 'to_dict', lambda self: {'user_id': self.user_id})
        replacement.start()
        self.addCleanup(replacement.stop)

    def post(self, operation, *missions):
        with self.app.test_client() as client:
            return client.post('/mission/me/' + operation,
                               data={f'mission_{i}': mission for i, mission in enumerate(missions, 1)},
                               headers={'Authorization': 'Bearer test-token'}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            rows = connection.execute('SELECT mission_id, status FROM user_mission WHERE user_id=100').fetchall()
            core = connection.execute('SELECT amount FROM user_item WHERE user_id=100 AND item_id=?',
                                      ('core_generic',)).fetchone()
            return dict(rows), core[0] if core else 0

    def test_claim_requires_clear_and_clear_never_reopens_claim(self):
        mission = M15.mission_id
        self.assertFalse(self.post('claim', mission)['success'])
        self.assertEqual(self.state(), ({}, 0))
        self.assertTrue(self.post('clear', mission)['success'])
        result = self.post('claim', mission)
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['missions'][0]['status'], 'claimed')
        self.assertEqual(self.state(), ({mission: 4}, 1))
        self.assertTrue(self.post('clear', mission)['success'])
        self.assertFalse(self.post('claim', mission)['success'])
        self.assertEqual(self.state(), ({mission: 4}, 1))

    def test_batch_failure_rolls_back_claims_and_rewards(self):
        first, second = M15.mission_id, 'mission_2_5_prologuestart'
        self.post('clear', first)
        self.assertFalse(self.post('claim', first, second)['success'])
        self.assertEqual(self.state(), ({first: 2}, 0))
        self.assertFalse(self.post('clear', first, 'unknown-mission')['success'])
        self.assertEqual(self.state(), ({first: 2}, 0))
        self.assertFalse(self.post('claim', first, first)['success'])
        self.assertEqual(self.state(), ({first: 2}, 0))

    def test_concurrent_claims_grant_one_reward(self):
        mission = M15.mission_id
        self.post('clear', mission)
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(lambda _: self.post('claim', mission), range(4)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(self.state(), ({mission: 4}, 1))

    def test_local_clear_metadata_allows_direct_claim_once(self):
        mission = M15.mission_id
        data = {'mission_1': mission, 'metadata_1': 'local_clear=1'}
        with self.app.test_client() as client:
            first = client.post('/mission/me/claim', data=data,
                                headers={'Authorization': 'Bearer test-token'}).get_json()
            repeated = client.post('/mission/me/claim', data=data,
                                   headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(first['success'])
        self.assertFalse(repeated['success'])
        self.assertEqual(self.state(), ({mission: 4}, 1))

    def test_legacy_fragment_claim_state_is_not_reset_by_clear(self):
        mission = M15.mission_id
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO user_mission VALUES (?, ?, 3)', (100, mission))
            connection.commit()
        result = self.post('clear', mission)
        self.assertEqual(result['value']['missions'][0]['status'], 'prevclaimedfragmission')
        self.assertTrue(self.post('claim', mission)['success'])
        self.assertEqual(self.state(), ({mission: 4}, 1))

    def test_reward_objects_use_each_request_cursor(self):
        with closing(sqlite3.connect(':memory:')) as first, closing(sqlite3.connect(':memory:')) as second:
            one, two = M15(first.cursor()), M15(second.cursor())
            self.assertIsNot(one.items[0], two.items[0])
            self.assertIs(one.items[0].c.connection, first)
            self.assertIs(two.items[0].c.connection, second)

    def test_purchase_feature_check_requires_auth_and_has_status_only(self):
        with self.app.test_client() as client:
            denied = client.get('/featurestatus/me/purchase').get_json()
            accepted = client.get('/featurestatus/me/purchase',
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertFalse(denied['success'])
        self.assertEqual(accepted, {'success': True})
        self.assertEqual(self.state(), ({}, 0))


class ScoreTimestampTests(unittest.TestCase):
    def test_best_recent30_and_recent_score_emit_same_millisecond_timestamp(self):
        seconds = 1791420000
        user = SimpleNamespace(user_id=100)
        with closing(sqlite3.connect(':memory:')) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            best_row = (100, 'fixture', 2, 9000000, 90, 100, 10, 0,
                        100, 0, seconds, 1, 1, 10.0, 10.0)
            connection.execute('INSERT INTO best_score VALUES (' + ','.join('?' for _ in best_row) + ')', best_row)
            recent_row = (100, 0, seconds, 'fixture', 2, 9000000, 90, 100, 10, 0, 100, 0, 1, 10.0)
            connection.execute('INSERT INTO recent30 VALUES (' + ','.join('?' for _ in recent_row) + ')', recent_row)
            stored = connection.execute('SELECT * FROM best_score').fetchone()
            best = UserScore(connection.cursor(), user).from_list(stored).to_dict(has_user_info=False)
            recent30 = Potential(connection.cursor(), user).recent_30_to_dict_list()[0]
            recent = Score()
            recent.set_score(9000000, 90, 100, 10, 0, 100, 0, seconds * 1000, 1)
            self.assertEqual(best['time_played'], seconds * 1000)
            self.assertEqual(recent30['time_played'], best['time_played'])
            self.assertEqual(recent.to_dict()['time_played'], best['time_played'])
            self.assertEqual(connection.execute('SELECT time_played FROM best_score').fetchone()[0], seconds)


class FriendExtensionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = str(Path(self.directory.name) / 'friends.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, ?)',
                               ('test-token', 100))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(purchase_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (purchase_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)

    def purchase(self, authenticated=True):
        with self.app.test_client() as client:
            return client.post('/purchase/me/friend/fragment',
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def current(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return UserOnline(connection.cursor(), 100).max_friend

    def test_slot_purchase_persists_and_leaves_other_users_at_default(self):
        with patch.object(Constant, 'MAX_FRIEND_COUNT', 10):
            self.assertEqual(self.purchase(), {'success': True, 'value': {'max_friend': 11}})
            self.assertEqual(self.purchase()['value']['max_friend'], 12)
            self.assertEqual(self.current(), 12)
            with closing(sqlite3.connect(self.db_path)) as connection:
                self.assertEqual(UserOnline(connection.cursor(), 101).max_friend, 10)

    def test_ceiling_and_authentication_do_not_write_state(self):
        with patch.object(Constant, 'MAX_FRIEND_COUNT', 30):
            self.assertFalse(self.purchase()['success'])
            self.assertEqual(self.current(), 30)
        with patch.object(Constant, 'MAX_FRIEND_COUNT', 10):
            self.assertFalse(self.purchase(authenticated=False)['success'])
            self.assertEqual(self.current(), 10)

    def test_concurrent_purchases_increment_once_per_success_and_respect_ceiling(self):
        with patch.object(Constant, 'MAX_FRIEND_COUNT', 28):
            with ThreadPoolExecutor(max_workers=4) as workers:
                responses = list(workers.map(lambda _: self.purchase(), range(4)))
            successful = [row['value']['max_friend'] for row in responses if row['success']]
            self.assertEqual(sorted(successful), [29, 30])
            self.assertEqual(self.current(), 30)


class WorldSceneryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db_path = str(Path(self.directory.name) / 'test.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, ?)', ('test-token', 100))
            connection.executemany('INSERT INTO item VALUES (?, ?, ?)', [
                ('scenery_owned', 'world_unlock', 1), ('scenery_locked', 'world_unlock', 1)])
            connection.execute('INSERT INTO user_item VALUES (?, ?, ?, ?)',
                               (100, 'scenery_owned', 'world_unlock', 1))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(user_routes.bp)
        factory = lambda: Connect(file_path=self.db_path, logger=self.app.logger)
        for module in (user_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.client = self.app.test_client()

    def post(self, selection, authenticated=True):
        return self.client.post('/user/me/world_unlock', data={'world_unlock': selection},
                                headers={'Authorization': 'Bearer test-token'} if authenticated else {})

    def current(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return UserOnline(connection.cursor(), 100).world_unlock

    def test_owned_scenery_persists_across_requests_and_default_reset(self):
        with patch.object(Config, 'WORLD_SCENERY_FULL_UNLOCK', False):
            self.assertTrue(self.post('scenery_owned').get_json()['success'])
            self.assertEqual(self.current(), 'scenery_owned')
            self.assertTrue(self.post('').get_json()['success'])
            self.assertEqual(self.current(), '')

    def test_unowned_scenery_does_not_replace_selection(self):
        with patch.object(Config, 'WORLD_SCENERY_FULL_UNLOCK', False):
            self.post('scenery_owned')
            self.assertFalse(self.post('scenery_locked').get_json()['success'])
            self.assertEqual(self.current(), 'scenery_owned')

    def test_full_unlock_grants_catalog_scenery_only(self):
        with patch.object(Config, 'WORLD_SCENERY_FULL_UNLOCK', True):
            self.assertTrue(self.post('scenery_locked').get_json()['success'])
            self.assertFalse(self.post('scenery_unknown').get_json()['success'])
            self.assertEqual(self.current(), 'scenery_locked')

    def test_selection_requires_authentication(self):
        self.assertFalse(self.post('scenery_owned', authenticated=False).get_json()['success'])
        self.assertEqual(self.current(), '')

    def test_invalid_profile_banner_preserves_all_other_profile_fields(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO user(user_id, is_profile_public, custom_banner, showcase_characters) VALUES (100, 0, ?, ?)',
                               ('hidden', '[1,2,3]'))
            connection.commit()
        self.post('scenery_owned')
        result = self.client.post('/user/me/profile',
                                  data={'is_profile_public': 'true', 'banner': 'unknown-banner',
                                        'world_unlock': 'scenery_owned', 'sc_char_1': '9',
                                        'sc_char_2': '2', 'sc_char_3': '3'},
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertFalse(result['success'])
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT is_profile_public, custom_banner, showcase_characters FROM user WHERE user_id=100').fetchone(),
                             (0, 'hidden', '[1,2,3]'))
        self.assertEqual(self.current(), 'scenery_owned')
        result = self.client.post('/user/me/profile',
                                  data={'is_profile_public': 'true', 'banner': 'hidden',
                                        'sc_char_1': '1', 'sc_char_2': '2', 'sc_char_3': '3'},
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(result['success'])
        self.assertIs(result['value']['is_profile_public'], True)

    def test_user_response_contains_client_required_booleans_and_scenery(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            columns = connection.execute('PRAGMA table_info(user)').fetchall()
            values = {row[1]: 0 if row[2].lower() in ('int', 'real') else '' for row in columns}
            values.update(user_id=100, name='fixture', join_date='0', user_code='123456789',
                          favorite_character=-1, showcase_characters='[-1,-1,-1]')
            connection.execute('INSERT INTO user (' + ','.join(values) + ') VALUES (' +
                               ','.join('?' for _ in values) + ')', list(values.values()))
            connection.execute('INSERT INTO user_item VALUES (100, ?, ?, 2)',
                               ('memory_boost_ticket', 'memory_boost_ticket'))
            connection.commit()
        self.post('scenery_owned')
        response = self.client.get('/user/me', headers={'Authorization': 'Bearer test-token'})
        self.assertTrue(response.get_json()['success'])
        data = response.get_json()['value']
        self.assertIs(data['is_char_uncapped'], False)
        self.assertIs(data['is_char_uncapped_override'], False)
        self.assertEqual(data['world_unlock'], 'scenery_owned')
        self.assertEqual(data['memory_boost_ticket'], 2)

    def test_profile_without_showcase_fields_preserves_existing_selection(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO user(user_id, is_profile_public, custom_banner, showcase_characters) VALUES (100, 0, ?, ?)',
                               ('hidden', '[1,2,3]'))
            connection.commit()
        result = self.client.post('/user/me/profile', data={'is_profile_public': 'true'},
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['showcase_characters'], [1, 2, 3])
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT is_profile_public, custom_banner, showcase_characters FROM user WHERE user_id=100').fetchone(),
                             (1, 'hidden', '[1,2,3]'))
        result = self.client.post('/user/me/profile',
                                  data={'sc_char_1': '-1', 'sc_char_2': '-1', 'sc_char_3': '-1'},
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(result['success'])
        self.assertIs(result['value']['is_profile_public'], True)
        self.assertEqual(result['value']['showcase_characters'], [-1, -1, -1])

    def test_partial_or_invalid_profile_fields_do_not_write(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO user(user_id, is_profile_public, custom_banner, showcase_characters) VALUES (100, 0, ?, ?)',
                               ('hidden', '[1,2,3]'))
            connection.commit()
        for fields in ({'is_profile_public': 'true', 'sc_char_1': '4'},
                       {'is_profile_public': 'true', 'sc_char_1': 'bad', 'sc_char_2': '2', 'sc_char_3': '3'},
                       {'is_profile_public': 'bad', 'banner': ''}):
            result = self.client.post('/user/me/profile', data=fields,
                                      headers={'Authorization': 'Bearer test-token'}).get_json()
            self.assertFalse(result['success'])
            with closing(sqlite3.connect(self.db_path)) as connection:
                self.assertEqual(connection.execute('SELECT is_profile_public, custom_banner, showcase_characters FROM user WHERE user_id=100').fetchone(),
                                 (0, 'hidden', '[1,2,3]'))


class AggregateTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)

    def test_repeated_and_blank_values_survive_and_outer_args_return(self):
        def capture():
            return others.success_return({
                'sid': request.args.getlist('sid'),
                'banner': request.args.get('banner'),
            })

        calls = [{'id': 7, 'endpoint': '/serve/download/me/song?sid=one&sid=two&banner='}]
        with self.app.test_request_context(query_string={'calls': json.dumps(calls)}):
            original = request.args
            with patch.dict(others.map_dict, {'/serve/download/me/song': capture}):
                response = others.aggregate().get_json()
            self.assertIs(request.args, original)
        self.assertEqual(response, {'success': True, 'value': [
            {'id': 7, 'value': {'sid': ['one', 'two'], 'banner': ''}}
        ]})

    def test_error_preserves_id_extra_and_request_state(self):
        def failure():
            return others.jsonify(success=False, error_code=903, extra={'retry_at': 123}), 429

        calls = [{'id': 2, 'endpoint': '/serve/download/me/song?sid=one'}]
        with self.app.test_request_context(query_string={'calls': json.dumps(calls)}):
            original = request.args
            with patch.dict(others.map_dict, {'/serve/download/me/song': failure}):
                result = others.aggregate().get_json()
            self.assertIs(request.args, original)
        self.assertEqual(result, {'success': False, 'error_code': 903, 'id': 2,
                                  'extra': {'retry_at': 123}})

    def test_invalid_calls_return_protocol_error(self):
        invalid = ['bad json', '{}', '[null]', '[{"endpoint": 4}]',
                   '[{"endpoint": "/missing"}]', json.dumps([{}] * 11)]
        for calls in invalid:
            with self.subTest(calls=calls):
                with self.app.test_request_context(query_string={'calls': calls}):
                    original = request.args
                    response = others.aggregate()
                    self.assertIs(request.args, original)
                    self.assertFalse(response[0].get_json()['success'])


if __name__ == '__main__':
    unittest.main()

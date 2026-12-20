import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.character import UserCharacter
from core.constant import Constant
from core.config_manager import Config
from core.error import InputError
from core.item import ItemCore
from core.sql import Connect
from core.util import md5
from core.world import MapParser
from server import auth as auth_routes, score as score_routes


class WorldScoreCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'world-score.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('''INSERT INTO user(user_id, current_map, stamina, max_stamina_ts,
                character_id, is_skill_sealed, insight_state, rating_ptt, world_rank_score)
                VALUES (100, 'fixture', 12, 0, 0, 1, 0, 0, 0)''')
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.execute('''INSERT INTO character VALUES (0, 'fixture', 20,
                50, 50, 50, 50, 50, 50, 50, 50, 50, NULL, 1, 0, NULL, 0, 1)''')
            connection.execute('INSERT INTO user_char VALUES (100, 0, 1, 0, 0, 0, 0)')
            connection.execute("INSERT INTO user_world VALUES (100, 'fixture', 0, 0, 0)")
            connection.commit()
        self.raw = {'chapter': 1, 'stamina_cost': 2, 'steps': [
            {'position': index, 'capture': 1, **({'items': [{'id': 'core_generic', 'type': 'core', 'amount': 2}]} if index == 1 else {})}
            for index in range(6)]}
        self.app = Flask(__name__)
        self.app.register_blueprint(score_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (auth_routes, score_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        for owner, name, value in (
                (MapParser, 'get_world_info', lambda identifier: self.raw),
                (MapParser, 'chapter_info_without_repeatable', {1: ['fixture']}),
                (MapParser, 'world_info', {'fixture': {'step_count': 6}}),
                (UserCharacter, 'database_table_name', 'user_char')):
            replacement = patch.object(owner, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        for target in ('core.download.get_song_file_md5', 'core.score.BGTask', 'core.score.UserPlay.record_score'):
            replacement = patch(target, return_value=None)
            replacement.start()
            self.addCleanup(replacement.stop)

    def start(self, **params):
        with self.app.test_client() as client:
            result = client.get('/score/token/world', query_string={'song_id': 'fixture-song', 'difficulty': 2, **params},
                                headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(result['success'], result)
        return result['value']['token']

    def post(self, token, query=None, **overrides):
        fields = {'song_token': token, 'song_hash': 'fixture-hash', 'song_id': 'fixture-song', 'difficulty': 2,
                  'score': 10000100, 'shiny_perfect_count': 100, 'perfect_count': 100, 'near_count': 0,
                  'miss_count': 0, 'health': 100, 'modifier': 0, 'clear_type': 3, 'beyond_gauge': 0,
                  'highest_health': 100, 'lowest_health': 100, **overrides}
        ordered = ('song_token', 'song_hash', 'song_id', 'difficulty', 'score', 'shiny_perfect_count',
                   'perfect_count', 'near_count', 'miss_count', 'health', 'modifier', 'clear_type')
        fields['submission_hash'] = md5(''.join(str(fields[key]) for key in ordered) + md5('100' + fields['song_hash']))
        with self.app.test_client() as client:
            return client.post('/score/song', data=fields, query_string=query,
                               headers={'Authorization': 'Bearer test-token'}).get_json()

    def state(self):
        tables = ('user', 'songplay_token', 'user_world', 'user_world_map', 'user_item', 'user_char',
                  'user_char_full', 'best_score', 'recent30', 'user_kvdata', 'world_submission', 'world_play_context')
        with closing(sqlite3.connect(self.db_path)) as connection:
            return {table: connection.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                    if connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    else None for table in tables}

    def add_partner(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('''INSERT INTO character VALUES (1, 'second partner', 30,
                100, 100, 100, 100, 100, 100, 100, 100, 100, NULL, 1, 0, 'skill_fatalis', 0, 1)''')
            connection.execute('INSERT INTO user_char VALUES (100, 1, 1, 0, 1, 0, 0)')
            connection.commit()

    def test_normal_score_exposes_reached_steps_and_granted_core_inventory(self):
        result = self.post(self.start())
        self.assertTrue(result['success'], result)
        value = result['value']
        self.assertEqual(value['user_map']['curr_position'], 2)
        self.assertEqual(value['steps'][1]['items'], [{'id': 'core_generic', 'type': 'core', 'amount': 2}])
        self.assertEqual([step['position'] for step in value['steps']], [0, 1, 2])
        self.assertEqual(value['cores'], [{'core_type': 'core_generic', 'amount': 2}])
        self.assertEqual(self.state()['user_item'], [(100, 'core_generic', 'core', 2)])

    def test_lephon_phase_does_not_change_other_map_progress_or_rewards(self):
        for phase in (1, 2, 3):
            for clear_type in (0, 3):
                with self.subTest(phase=phase, clear_type=clear_type):
                    with closing(sqlite3.connect(self.db_path)) as connection:
                        connection.execute('''INSERT INTO user_world_map(user_id, lephon_nell_state)
                            VALUES (100, ?) ON CONFLICT(user_id) DO UPDATE SET lephon_nell_state=excluded.lephon_nell_state''',
                                           (phase,))
                        connection.execute("UPDATE user_world SET curr_position=0, curr_capture=0 WHERE map_id='fixture'")
                        connection.execute('DELETE FROM user_item')
                        connection.commit()
                    result = self.post(self.start(), clear_type=clear_type,
                                       health=0 if clear_type == 0 else 100)
                    self.assertTrue(result['success'], result)
                    value = result['value']
                    self.assertEqual(value['user_map']['curr_position'], 2)
                    self.assertFalse(value['lephon_final'])
                    self.assertFalse(value['lephon_active'])
                    self.assertEqual(value['cores'], [{'core_type': 'core_generic', 'amount': 2}])
                    with closing(sqlite3.connect(self.db_path)) as connection:
                        self.assertEqual(connection.execute('SELECT lephon_nell_state FROM user_world_map WHERE user_id=100').fetchone(),
                                         (phase,))
                        self.assertEqual(connection.execute("SELECT curr_position FROM user_world WHERE map_id='fixture'").fetchone(),
                                         (2,))

    def test_awakened_ilith_world_bonus_requires_unlock_level(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('''INSERT INTO character VALUES (10, 'ilith', 30,
                50, 50, 50, 50, 50, 50, 50, 50, 50,
                'gauge_hard|fail_frag_minus_100', 8, 0, 'ilith_awakened_skill', 0, 1)''')
            connection.execute('INSERT INTO user_char VALUES (100, 10, 7, ?, 1, 0, 0)',
                               (Constant.LEVEL_STEPS[7],))
            connection.commit()
        for level, eligible in ((7, False), (8, True)):
            with self.subTest(level=level), closing(sqlite3.connect(self.db_path)) as connection:
                connection.execute('UPDATE user_char SET level=?, exp=? WHERE character_id=10',
                                   (level, Constant.LEVEL_STEPS[level]))
                connection.execute("UPDATE user_world SET curr_position=0, curr_capture=0 WHERE map_id='fixture'")
                connection.commit()
                with patch.object(Config, 'CHARACTER_FULL_UNLOCK', False), \
                        patch('core.score.UserPlay.get_rating_by_calc', lambda play: setattr(play, 'rating', 2)):
                    result = self.post(self.start(character_id=10, is_skill_sealed='false'))
                self.assertTrue(result['success'], result)
                stats = result['value']['char_stats']
                self.assertEqual(stats['character_id'], 10)
                if eligible:
                    self.assertEqual(stats['prog_skill_increase'], 6)
                else:
                    self.assertNotIn('prog_skill_increase', stats)

    def test_world_start_charges_fatalis_cost_only_when_skill_eligible(self):
        self.add_partner()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE character SET skill_unlock_level=8 WHERE character_id=1')
            connection.commit()
        for level, spent in ((7, 2), (8, 4)):
            with self.subTest(level=level), closing(sqlite3.connect(self.db_path)) as connection:
                connection.execute('UPDATE user_char SET level=?, exp=? WHERE character_id=1',
                                   (level, Constant.LEVEL_STEPS[level]))
                connection.execute('UPDATE user SET stamina=12, max_stamina_ts=0')
                connection.commit()
                self.start(character_id=1, is_skill_sealed='false')
                stamina = connection.execute('SELECT stamina FROM user WHERE user_id=100').fetchone()[0]
                self.assertEqual(stamina, 12 - spent)

    def test_beyond_score_also_exposes_top_level_step_array(self):
        self.raw['is_beyond'] = True
        self.raw['beyond_health'] = 1
        result = self.post(self.start(), beyond_gauge=1)
        self.assertTrue(result['success'], result)
        self.assertIsInstance(result['value']['steps'], list)
        self.assertEqual([step['position'] for step in result['value']['steps']], [0, 1, 2])

    def configure_antiheroism(self, skill=None):
        self.raw.update(is_breached=True, beyond_health=100,
                        new_law='antiheroism', disable_over=True)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('''UPDATE character SET frag1=60, frag20=60, frag30=60,
                prog1=80, prog20=80, prog30=80, overdrive1=100, overdrive20=100,
                overdrive30=100, skill_id=? WHERE character_id=0''', (skill,))
            connection.commit()

    def test_breached_antiheroism_without_skill_grants_reward_and_replays(self):
        self.configure_antiheroism()
        token = self.start(is_skill_sealed='false')
        first = self.post(token, beyond_gauge=1)
        self.assertTrue(first['success'], first)
        self.assertEqual(first['value']['new_law_multiply'], 1.6)
        self.assertEqual(first['value']['char_stats']['overdrive'], 100)
        self.assertNotIn('over_skill_increase', first['value']['char_stats'])
        self.assertEqual(first['value']['cores'], [{'core_type': 'core_generic', 'amount': 2}])
        before = self.state()
        self.assertEqual(self.post(token, beyond_gauge=1), first)
        self.assertEqual(self.state(), before)

    def test_breached_antiheroism_sealed_partner_keeps_neutral_stats(self):
        self.configure_antiheroism('skill_vita')
        result = self.post(self.start(is_skill_sealed='true'), beyond_gauge=1)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['new_law_multiply'], 1)
        self.assertEqual(result['value']['char_stats']['overdrive'], 50)
        self.assertNotIn('over_skill_increase', result['value']['char_stats'])

    def test_breached_antiheroism_over_only_skill_and_late_rollback(self):
        self.configure_antiheroism('skill_vita')
        token = self.start(is_skill_sealed='false')
        before = self.state()
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture late breached response')):
            self.assertFalse(self.post(token, beyond_gauge=1)['success'])
        self.assertEqual(self.state(), before)
        result = self.post(token, beyond_gauge=1)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['over_skill_increase'], 10)
        self.assertAlmostEqual(result['value']['new_law_multiply'], 1.8)

    def test_late_reward_and_response_failures_roll_back_world_score_state(self):
        token = self.start()
        before = self.state()
        with patch.object(ItemCore, 'user_claim_item', side_effect=InputError('fixture failed world reward')):
            self.assertFalse(self.post(token)['success'])
        self.assertEqual(self.state(), before)
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture failed world response')):
            self.assertFalse(self.post(token)['success'])
        self.assertEqual(self.state(), before)

    def test_duplicate_score_returns_world_result_without_any_new_writes(self):
        token = self.start()
        first = self.post(token)
        self.assertTrue(first['success'], first)
        before = self.state()
        self.assertEqual(self.post(token), first)
        self.assertEqual(self.state(), before)
        self.assertFalse(self.post(token, highest_health=99)['success'])
        self.assertEqual(self.state(), before)

    def test_concurrent_duplicate_score_grants_once_and_returns_same_result(self):
        token = self.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post(token), range(2)))
        self.assertTrue(all(result['success'] for result in results), results)
        self.assertEqual(results[0], results[1])
        self.assertEqual(self.state()['user_item'], [(100, 'core_generic', 'core', 2)])
        self.assertEqual(len(self.state()['world_submission']), 1)

    def test_wrong_chart_and_foreign_world_tokens_cannot_upload_scores(self):
        token = self.start()
        before = self.state()
        self.assertFalse(self.post(token, song_id='wrong-chart')['success'])
        self.assertEqual(self.state(), before)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE songplay_token SET user_id=200')
            connection.commit()
        before = self.state()
        self.assertFalse(self.post(token)['success'])
        self.assertEqual(self.state(), before)

    def test_old_world_response_retry_keeps_new_play_token(self):
        token = self.start()
        first = self.post(token)
        self.assertTrue(first['success'], first)
        newer = self.start()
        before = self.state()
        self.assertEqual(self.post(token), first)
        self.assertEqual(self.state(), before)
        self.assertEqual(before['songplay_token'][0][0], newer)

    def test_existing_database_receipt_upgrade_rolls_back_on_failure(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DROP TABLE world_submission')
            connection.commit()
        token = self.start()
        self.assertFalse(self.post(token, song_id='wrong-chart')['success'])
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='world_submission'").fetchone())
        first = self.post(token)
        self.assertTrue(first['success'], first)
        before = self.state()
        self.assertEqual(self.post(token), first)
        self.assertEqual(self.state(), before)

    def test_legacy_ordinary_token_policy_does_not_apply_world_progress(self):
        before = self.state()
        result = self.post('legacy-ordinary-token')
        self.assertTrue(result['success'], result)
        self.assertNotIn('char_stats', result['value'])
        after = self.state()
        for table in ('user_world', 'user_item', 'world_submission'):
            self.assertEqual(after[table], before[table])

    def use_nell_wall(self):
        self.raw['steps'][0]['step_type'] = ['wall_nell']
        self.raw['steps'][5]['step_type'] = ['wall_impossible']
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("UPDATE user SET current_map='lephon_nell'")
            connection.execute("UPDATE user_world SET map_id='lephon_nell'")
            connection.commit()
        for name, value in (
                ('get_lephon_nell_phase', lambda phase: self.raw['steps']),
                ('chapter_info_without_repeatable', {1: ['lephon_nell']}),
                ('world_info', {'lephon_nell': {'step_count': 6}})):
            replacement = patch.object(MapParser, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_explicit_false_does_not_skip_nell_wall(self):
        self.use_nell_wall()
        result = self.post(self.start(), query={'nell_toggle': 'false'})
        self.assertTrue(result['success'], result)
        self.assertTrue(result['value']['lephon_active'])
        self.assertEqual(result['value']['user_map']['curr_position'], 0)
        self.assertEqual(result['value']['user_map']['curr_capture'], 0)

    def test_client_true_skips_nell_wall_once_and_keeps_retry_response(self):
        self.use_nell_wall()
        token = self.start()
        query = {'nell_toggle': 'true'}
        result = self.post(token, query=query)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['user_map']['curr_position'], 4)
        before = self.state()
        self.assertEqual(self.post(token, query=query), result)
        self.assertEqual(self.state(), before)
        self.assertFalse(self.post(token, query={'nell_toggle': 'false'})['success'])
        self.assertEqual(self.state(), before)

    def test_absent_toggle_does_not_skip_nell_wall(self):
        self.use_nell_wall()
        result = self.post(self.start())
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['user_map']['curr_position'], 0)

    def test_invalid_and_duplicate_nell_toggle_preserve_pending_play(self):
        token = self.start()
        before = self.state()
        for query in ({'nell_toggle': value} for value in ('', 'False', '1', '0', 'invalid')):
            with self.subTest(query=query):
                self.assertFalse(self.post(token, query=query)['success'])
                self.assertEqual(self.state(), before)
        query = [('nell_toggle', 'true'), ('nell_toggle', 'false')]
        self.assertFalse(self.post(token, query=query)['success'])
        self.assertEqual(self.state(), before)

    def test_requested_owned_partner_receives_result_without_changing_account_selection(self):
        self.add_partner()
        result = self.post(self.start(character_id=1, is_skill_sealed='true', is_char_uncapped_override='false'))
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['character_id'], 1)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT character_id, is_skill_sealed FROM user').fetchone(), (0, 1))

    def test_pending_play_keeps_original_partner_map_and_sealed_mode(self):
        self.add_partner()
        token = self.start()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("INSERT INTO user_world VALUES (100, 'other', 0, 0, 0)")
            connection.execute("UPDATE user SET current_map='other', character_id=1, is_skill_sealed=0")
            connection.commit()
        result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['character_id'], 0)
        self.assertEqual(result['value']['user_map']['map_id'], 'fixture')
        self.assertEqual(result['value']['char_stats']['prog'], 50)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT current_map, character_id, is_skill_sealed FROM user').fetchone(),
                             ('other', 1, 0))
            self.assertEqual(connection.execute("SELECT curr_position FROM user_world WHERE map_id='other'").fetchone(), (0,))
            self.assertGreater(connection.execute("SELECT curr_position FROM user_world WHERE map_id='fixture'").fetchone()[0], 0)
        before = self.state()
        self.assertEqual(self.post(token), result)
        self.assertEqual(self.state(), before)

    def test_requested_unsealed_mode_controls_fatalis_cost_and_result_lock(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("UPDATE character SET skill_id='skill_fatalis'")
            connection.commit()
        token = self.start(character_id=0, is_skill_sealed='false', is_char_uncapped_override='false')
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT stamina, is_skill_sealed FROM user').fetchone(), (8, 1))
        result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertGreater(result['value']['world_mode_locked_end_ts'], 0)

    def test_requested_sealed_mode_avoids_fatalis_cost_and_lock(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("UPDATE character SET skill_id='skill_fatalis'")
            connection.execute('UPDATE user SET is_skill_sealed=0')
            connection.commit()
        token = self.start(character_id=0, is_skill_sealed='true')
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT stamina, is_skill_sealed FROM user').fetchone(), (10, 0))
        result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['world_mode_locked_end_ts'], -1)

    def test_pending_play_keeps_requested_uncap_override_after_partner_row_changes(self):
        self.add_partner()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE user_char SET is_uncapped_override=1 WHERE character_id=1')
            connection.commit()
        token = self.start(character_id=1, is_skill_sealed='false', is_char_uncapped_override='true')
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT is_uncapped_override FROM user_char WHERE character_id=1').fetchone(), (1,))
            connection.execute('UPDATE user_char SET is_uncapped_override=0 WHERE character_id=1')
            connection.commit()
        result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['character_id'], 1)
        self.assertEqual(result['value']['world_mode_locked_end_ts'], -1)

    def test_unknown_or_unowned_requested_partner_preserves_existing_play(self):
        self.add_partner()
        token = self.start()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DELETE FROM user_char WHERE character_id=1')
            connection.commit()
        before = self.state()
        for identifier in (1, 999):
            with self.app.test_client() as client:
                result = client.get('/score/token/world', query_string={'song_id': 'fixture-song', 'difficulty': 2,
                    'character_id': identifier}, headers={'Authorization': 'Bearer test-token'}).get_json()
            self.assertFalse(result['success'], result)
            self.assertEqual(self.state(), before)
        self.assertTrue(self.post(token)['success'])

    def test_context_table_upgrade_rolls_back_with_failed_start_response(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DROP TABLE IF EXISTS world_play_context')
            connection.commit()
        before = self.state()
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture context response failure')):
            with self.app.test_client() as client:
                result = client.get('/score/token/world', query_string={'song_id': 'fixture-song', 'difficulty': 2},
                    headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertFalse(result['success'])
        self.assertEqual(self.state(), before)
        self.start()
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM world_play_context').fetchone()[0], 1)

    def test_legacy_world_token_without_context_keeps_account_fallback(self):
        self.add_partner()
        token = self.start()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DROP TABLE world_play_context')
            connection.execute('UPDATE user SET character_id=1')
            connection.commit()
        result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['character_id'], 1)

    def test_context_cleanup_keeps_only_current_pending_play(self):
        self.start()
        token = self.start()
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT token FROM world_play_context').fetchall(), [(token,)])
        result = self.post(token)
        self.assertTrue(result['success'], result)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM world_play_context').fetchall(), [])
        self.assertEqual(self.post(token), result)

    def test_full_unlock_context_uses_active_ownership_table(self):
        self.add_partner()
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO user_char_full SELECT * FROM user_char')
            connection.execute('DELETE FROM user_char')
            connection.commit()
        with patch.object(UserCharacter, 'database_table_name', 'user_char_full'):
            token = self.start(character_id=1, is_skill_sealed='false', is_char_uncapped_override='true')
            result = self.post(token)
        self.assertTrue(result['success'], result)
        self.assertEqual(result['value']['char_stats']['character_id'], 1)
        self.assertEqual(self.state()['user_char'], [])
        self.assertEqual(self.state()['world_play_context'], [])

    def test_revoked_partner_or_catalog_preserves_pending_context_and_score_state(self):
        self.add_partner()
        token = self.start(character_id=1, is_skill_sealed='true')
        for table in ('user_char', 'character'):
            with self.subTest(table=table), closing(sqlite3.connect(self.db_path)) as connection:
                row = connection.execute(f'SELECT * FROM {table} WHERE character_id=1').fetchone()
                connection.execute(f'DELETE FROM {table} WHERE character_id=1')
                connection.commit()
                before = self.state()
                self.assertFalse(self.post(token)['success'])
                self.assertEqual(self.state(), before)
                connection.execute(f'INSERT INTO {table} VALUES ({','.join('?' for _ in row)})', row)
                connection.commit()
        self.assertTrue(self.post(token)['success'])

    def test_awakening_during_pending_play_does_not_reduce_persisted_exp(self):
        token = self.start(character_id=0, is_skill_sealed='false')
        exp = Constant.LEVEL_STEPS[25]
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE character SET max_level=30 WHERE character_id=0')
            connection.execute('UPDATE user_char SET level=25, exp=?, is_uncapped=1 WHERE character_id=0', (exp,))
            connection.commit()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', False), \
                patch('core.score.UserPlay.get_rating_by_calc', lambda play: setattr(play, 'rating', 2)):
            result = self.post(token)
        self.assertTrue(result['success'], result)
        with closing(sqlite3.connect(self.db_path)) as connection:
            level, final_exp, uncapped = connection.execute(
                'SELECT level, exp, is_uncapped FROM user_char WHERE character_id=0').fetchone()
        self.assertGreaterEqual(level, 25)
        self.assertEqual(final_exp, exp + 12)
        self.assertEqual(uncapped, 1)
        self.assertEqual(result['value']['level'], level)
        self.assertEqual(result['value']['exp'], final_exp)

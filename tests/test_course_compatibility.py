import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.course import Course
from core.error import InputError
from core.item import CourseBanner
from core.sql import Connect
from core.util import md5
from server import auth as auth_routes, course as course_routes, score as score_routes


class CourseCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'courses.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, stamina, max_stamina_ts) VALUES (100, 12, 0)')
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.execute('INSERT INTO course VALUES (?, NULL, NULL, 0, NULL, 0, 1)', ('fixture',))
            for index in range(4):
                connection.execute('INSERT INTO course_chart VALUES (?, ?, ?, 0, ?)',
                                   ('fixture', f'song{index}', index, index))
            connection.execute('INSERT INTO course_item VALUES (?, ?, ?, 0)', ('fixture', 'fragment', 'fragment'))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(score_routes.bp)
        self.app.register_blueprint(course_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (auth_routes, score_routes, course_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        for target in ('core.download.get_song_file_md5', 'core.score.BGTask', 'core.score.UserPlay.record_score'):
            replacement = patch(target, return_value=None)
            replacement.start()
            self.addCleanup(replacement.stop)

    def query(self, **params):
        with self.app.test_client() as client:
            return client.get('/score/token/course', query_string={'course_id': 'fixture', **params},
                              headers={'Authorization': 'Bearer test-token'}).get_json()

    def change(self, sql, values=()):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql, values)
            connection.commit()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (connection.execute('SELECT stamina, max_stamina_ts FROM user WHERE user_id=100').fetchone(),
                    connection.execute('SELECT * FROM songplay_token ORDER BY token').fetchall(),
                    connection.execute('SELECT * FROM user_item ORDER BY item_id').fetchall())

    def test_catalog_preserves_zero_and_supplies_required_strings_and_charts(self):
        with self.app.test_client() as client:
            row = client.get('/course/me', headers={'Authorization': 'Bearer test-token'}).get_json()['value']['courses'][0]
        self.assertEqual((row['course_name'], row['dan_name'], row['style']), ('', '', 0))
        self.assertEqual(row['rewards'], ['fragment0'])
        self.assertEqual(len(row['songs']), 4)
        self.assertFalse(row['is_completed'])
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            course = Course(cursor)
            course.course_id = 'fixture'
            self.assertEqual(course.to_dict()['songs'], row['songs'])

    def test_catalog_route_preserves_modern_requirement_rows_and_flags(self):
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            Course(cursor).from_dict({'course_id': 'modern',
                'songs': [{'id': f'song{i}', 'difficulty': i} for i in range(4)],
                'is_bypass_purchases_allowed': True, 'requirement_not_met_hidden': True,
                'requirements': [{'value': 'fixture', 'type': 'song', 'is_fullfilled': True},
                                 {'value': 'fixture', 'type': 'course'}]}).insert_all()
        with self.app.test_client() as client:
            response = client.get('/course/me', headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(response['success'])
        row = next(row for row in response['value']['courses'] if row['course_id'] == 'modern')
        self.assertTrue(row['is_bypass_purchases_allowed'])
        self.assertTrue(row['requirement_not_met_hidden'])
        self.assertEqual(row['requirements'], [
            {'value': 'fixture', 'type': 'song', 'is_fullfilled': True},
            {'value': 'fixture', 'type': 'course', 'is_fullfilled': False}])

    def test_failed_stamina_start_leaves_no_token(self):
        self.change('UPDATE user SET stamina=0, max_stamina_ts=9999999999999')
        before = self.state()
        self.assertFalse(self.query()['success'])
        self.assertEqual(self.state(), before)

    def test_failed_ticket_start_leaves_no_token(self):
        before = self.state()
        self.assertFalse(self.query(use_course_skip_purchase='true')['success'])
        self.assertEqual(self.state(), before)

    def test_unknown_course_and_invalid_flag_leave_state_unchanged(self):
        before = self.state()
        for params in ({'course_id': 'unknown'}, {'course_id': ''}, {'use_course_skip_purchase': 'TRUE'}):
            self.assertFalse(self.query(**params)['success'])
        self.assertEqual(self.state(), before)

    def test_late_protocol_error_rolls_back_token_and_stamina(self):
        before = self.state()
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture serialization failure')):
            self.assertFalse(self.query()['success'])
        self.assertEqual(self.state(), before)

    def test_start_rotation_and_completion_return_typed_response_without_second_debit(self):
        first = self.query()['value']
        self.assertEqual((first['status'], first['stamina']), ('created', 8))
        self.assertIsInstance(first['token'], str)
        self.assertIsInstance(first['max_stamina_ts'], int)
        second = self.query(previous_token=first['token'])['value']
        self.assertNotEqual(first['token'], second['token'])
        self.assertEqual(second['stamina'], 8)
        self.change('UPDATE songplay_token SET course_state=4')
        done = self.query(previous_token=second['token'])['value']
        self.assertEqual((done['status'], done['stamina']), ('cleared', 8))
        self.assertEqual(self.state()[1], [])

    def test_unknown_foreign_rotated_and_mismatched_tokens_rejected(self):
        first = self.query()['value']['token']
        second = self.query(previous_token=first)['value']['token']
        before = self.state()
        for params in ({'previous_token': first}, {'previous_token': 'unknown'},
                       {'previous_token': second, 'course_id': 'other'}):
            self.assertFalse(self.query(**params)['success'])
        self.assertEqual(self.state(), before)
        self.change('UPDATE songplay_token SET user_id=200')
        before = self.state()
        self.assertFalse(self.query(previous_token=second)['success'])
        self.assertEqual(self.state(), before)

    def test_one_ticket_cannot_start_two_concurrent_courses(self):
        self.change('INSERT INTO user_item VALUES (100, ?, ?, 1)', ('core_course_skip_purchase', 'core'))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.query(use_course_skip_purchase='true'), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        stamina, tokens, items = self.state()
        self.assertEqual(stamina, (12, 0))
        self.assertEqual(len(tokens), 1)
        self.assertEqual(items, [(100, 'core_course_skip_purchase', 'core', 0)])

    def post_score(self, token, song_index):
        fields = {'song_token': token, 'song_hash': 'fixture-hash',
                  'song_id': f'song{song_index}', 'difficulty': song_index,
                  'score': 10000100, 'shiny_perfect_count': 100,
                  'perfect_count': 100, 'near_count': 0, 'miss_count': 0,
                  'health': 100, 'modifier': 0, 'clear_type': 3, 'beyond_gauge': 0}
        ordered = ('song_token', 'song_hash', 'song_id', 'difficulty', 'score',
                   'shiny_perfect_count', 'perfect_count', 'near_count',
                   'miss_count', 'health', 'modifier', 'clear_type')
        fields['submission_hash'] = md5(''.join(str(fields[key]) for key in ordered) +
                                        md5('100' + fields['song_hash']))
        with self.app.test_client() as client:
            return client.post('/score/song', data=fields,
                               headers={'Authorization': 'Bearer test-token'}).get_json()

    def prepare_last_song(self):
        self.change('INSERT INTO course_item VALUES (?, ?, ?, 2)', ('fixture', 'core_generic', 'core'))
        token = self.query()['value']['token']
        for index in range(3):
            self.assertTrue(self.post_score(token, index)['success'])
            token = self.query(previous_token=token)['value']['token']
        return token

    def score_state(self):
        tables = ('user', 'songplay_token', 'user_course', 'user_item', 'best_score', 'recent30', 'course_submission')
        with closing(sqlite3.connect(self.db_path)) as connection:
            return {table: connection.execute(f'SELECT * FROM {table} ORDER BY 1, 2').fetchall()
                    for table in tables}

    def test_final_score_grants_reward_and_returns_current_core_inventory(self):
        token = self.prepare_last_song()
        result = self.post_score(token, 3)
        self.assertTrue(result['success'])
        value = result['value']
        self.assertEqual(value['cores'], [{'core_type': 'core_generic', 'amount': 2}])
        self.assertIn({'id': 'core_generic', 'type': 'core', 'amount': 2}, value['rewards'])
        self.assertEqual(value['user_course_banners'], [])
        self.assertEqual(self.score_state()['user_course'], [(100, 'fixture', 40000400, 3)])

    def test_late_course_reward_failure_rolls_back_score_progress_and_earlier_reward(self):
        token = self.prepare_last_song()
        self.change('INSERT INTO course_item VALUES (?, ?, ?, 1)', ('fixture', 'zz_failure', 'course_banner'))
        before = self.score_state()
        with patch.object(CourseBanner, 'user_claim_item', side_effect=InputError('fixture late reward failure')):
            self.assertFalse(self.post_score(token, 3)['success'])
        self.assertEqual(self.score_state(), before)
        self.change('DELETE FROM course_item WHERE item_id=?', ('zz_failure',))
        self.assertTrue(self.post_score(token, 3)['success'])
        self.assertEqual(self.state()[2], [(100, 'core_generic', 'core', 2)])

    def test_score_response_failure_rolls_back_final_reward_and_all_score_writes(self):
        token = self.prepare_last_song()
        before = self.score_state()
        with patch.object(score_routes, 'success_return', side_effect=InputError('fixture score response failure')):
            self.assertFalse(self.post_score(token, 3)['success'])
        self.assertEqual(self.score_state(), before)

    def test_duplicate_score_returns_original_response_without_advancing(self):
        token = self.query()['value']['token']
        first = self.post_score(token, 0)
        before = self.score_state()
        self.assertEqual(self.post_score(token, 0), first)
        self.assertEqual(self.score_state(), before)
        self.assertFalse(self.post_score(token, 1)['success'])
        self.assertEqual(self.score_state(), before)

    def test_concurrent_duplicate_score_advances_one_stage(self):
        token = self.query()['value']['token']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post_score(token, 0), range(2)))
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual(results[0], results[1])
        state = self.score_state()
        self.assertEqual(state['songplay_token'][0][5:8], (1, 10000100, 3))
        self.assertEqual(len(state['course_submission']), 1)

    def test_wrong_chart_and_foreign_course_tokens_do_not_write_scores(self):
        token = self.query()['value']['token']
        before = self.score_state()
        self.assertFalse(self.post_score(token, 1)['success'])
        self.assertEqual(self.score_state(), before)
        self.change('UPDATE songplay_token SET user_id=200')
        before = self.score_state()
        self.assertFalse(self.post_score(token, 0)['success'])
        self.assertEqual(self.score_state(), before)

    def test_final_score_retry_survives_rotation_and_grants_only_once(self):
        token = self.prepare_last_song()
        first = self.post_score(token, 3)
        self.assertEqual(self.query(previous_token=token)['value']['status'], 'cleared')
        before = self.score_state()
        self.assertEqual(self.post_score(token, 3), first)
        self.assertEqual(self.score_state(), before)
        self.assertEqual(self.state()[2], [(100, 'core_generic', 'core', 2)])

    def test_existing_database_without_receipt_table_upgrades_on_success(self):
        self.change('DROP TABLE course_submission')
        token = self.query()['value']['token']
        first = self.post_score(token, 0)
        self.assertTrue(first['success'])
        self.assertEqual(self.post_score(token, 0), first)
        self.assertEqual(len(self.score_state()['course_submission']), 1)

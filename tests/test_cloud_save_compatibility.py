import hashlib
import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, urlencode

from flask import Flask

from core.config_manager import Config
from core.error import InputError
from core.sql import Connect, UserKVTable
from server import auth as auth_routes, user as user_routes


class CloudSaveCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'saves.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, name) VALUES (100, ?)', ('fixture',))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(user_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module, name, replacement_value in ((user_routes, 'Connect', factory),
                                               (auth_routes, 'Connect', factory),
                                               (Config, 'SAVE_FULL_UNLOCK', False)):
            replacement = patch.object(module, name, replacement_value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def values(self):
        return {
            'version': {'val': 1},
            'scores': {'': [{'song_id': 'fixture', 'difficulty': 2, 'score': 9876543,
                             'time_played': 1790000000123, 'shiny_perfect_count': 10,
                             'extra': {'preserve': True}}]},
            'clearlamps': {'': [{'song_id': 'fixture', 'difficulty': 2, 'clear_type': 2, 'ct': 1}]},
            'clearedsongs': {'': [{'song_id': 'fixture', 'difficulty': 2, 'grade': 5}]},
            'unlocklist': {'': [{'unlock_key': 'fixture|2|3|other|2', 'complete': 5,
                                'metadata': {'unknown': 'keep'}}]},
            'story': {'': [{'ma': 99, 'mi': 3, 'c': False, 'r': True, 'extra': [1, 2]}]},
            'installid': {'val': 'fixture-install-id'},
            'devicemodelname': {'val': '设备 & model + "quoted"'},
            'finalestate': {'val': 'future-state-kept-verbatim'},
        }

    @staticmethod
    def form(values):
        data = {}
        for name, wrapper in values.items():
            raw = json.dumps(wrapper, ensure_ascii=False, separators=(',', ':'))
            data[name + '_data'] = raw
            data[name + '_checksum'] = hashlib.md5(raw.encode('utf-8')).hexdigest()
        return data

    def post(self, form=None, values=None, authenticated=True, raw_form=False):
        data = form if form is not None else self.form(values if values is not None else self.values())
        if raw_form:
            data = urlencode(data, quote_via=quote).encode('ascii')
        with self.app.test_client() as client:
            return client.post('/user/me/save', data=data,
                               content_type='application/x-www-form-urlencoded',
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def get(self, authenticated=True):
        with self.app.test_client() as client:
            return client.get('/user/me/save',
                              headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (connection.execute('SELECT * FROM user_save ORDER BY user_id').fetchall(),
                    connection.execute('SELECT * FROM user_kvdata WHERE class="save" ORDER BY user_id, key').fetchall())

    def test_round_trip_matches_typed_rows_raw_unicode_and_unknown_metadata(self):
        values = self.values()
        self.assertTrue(self.post(values=values, raw_form=True)['success'])
        result = self.get()
        self.assertTrue(result['success'])
        for name, wrapper in values.items():
            self.assertEqual(result['value'][name], wrapper)
        self.assertIsInstance(result['value']['createdAt'], int)
        self.assertGreater(result['value']['createdAt'], 10**12)
        self.assertIs(result['value']['story'][''][0]['c'], False)

    def test_digest_uses_exact_raw_json_and_lowercase_before_url_encoding(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        form = self.form(self.values())
        form['story_data'] = '{"": [ {"ma":99,"mi":3,"c":false,"r":true,"extra":[1,2]} ]}'
        self.assertFalse(self.post(form=form)['success'])
        self.assertEqual(self.state(), before)
        form['story_checksum'] = hashlib.md5(form['story_data'].encode('utf-8')).hexdigest()
        self.assertTrue(self.post(form=form)['success'])
        form['story_checksum'] = form['story_checksum'].upper()
        before = self.state()
        self.assertFalse(self.post(form=form)['success'])
        self.assertEqual(self.state(), before)

    def test_supplied_versions_validate_checksum_type_bounds_and_future_format(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        for version in (True, '1', 1.0, None, 2**31, -(2**31) - 1):
            with self.subTest(version=version):
                values = self.values()
                values['version']['val'] = version
                self.assertFalse(self.post(values=values)['success'])
                self.assertEqual(self.state(), before)
        values = self.values()
        values['version']['val'] = 2
        self.assertEqual(self.post(values=values), {'success': False, 'error_code': 9908})
        self.assertEqual(self.state(), before)
        form = self.form(self.values())
        form['version_checksum'] = '0' * 32
        self.assertFalse(self.post(form=form)['success'])
        self.assertEqual(self.state(), before)

    def test_lower_version_is_preserved_and_existing_rows_without_metadata_default_to_one(self):
        values = self.values()
        values['version']['val'] = 0
        self.assertTrue(self.post(values=values)['success'])
        self.assertEqual(self.get()['value']['version'], {'val': 0})
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DELETE FROM user_kvdata WHERE class="save"')
            connection.commit()
        self.assertEqual(self.get()['value']['version'], {'val': 1})

    def test_omitted_legacy_fields_preserve_version_finale_without_storing_full_unlock_projection(self):
        values = self.values()
        values['version']['val'] = 0
        self.assertTrue(self.post(values=values)['success'])
        form = self.form(values)
        for name in ('version', 'finalestate'):
            del form[name + '_data']
            del form[name + '_checksum']
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            self.assertTrue(self.post(form=form)['success'])
        result = self.get()['value']
        self.assertEqual(result['version'], values['version'])
        self.assertEqual(result['finalestate'], values['finalestate'])
        self.assertEqual(result['installid'], values['installid'])
        self.assertEqual(result['story'], values['story'])
        self.assertEqual(result['unlocklist'], values['unlocklist'])
        values['finalestate']['val'] = ''
        self.assertTrue(self.post(values=values)['success'])
        self.assertEqual(self.get()['value']['finalestate'], {'val': ''})

    def test_missing_blank_and_unpaired_fields_preserve_existing_save(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        valid = self.form(self.values())
        for name in self.values():
            for suffix in ('_data', '_checksum'):
                with self.subTest(name=name, suffix=suffix):
                    form = valid.copy()
                    del form[name + suffix]
                    self.assertFalse(self.post(form=form)['success'])
                    self.assertEqual(self.state(), before)
            form = valid.copy()
            form[name + '_data'] = ''
            form[name + '_checksum'] = hashlib.md5(b'').hexdigest()
            self.assertFalse(self.post(form=form)['success'])
            self.assertEqual(self.state(), before)

    def test_bad_json_wrappers_nonfinite_numbers_and_arrays_never_replace_save(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        for raw in ('', '{bad}', 'null', '[]', '{"val":[]}', '{"":null}', '{"":{}}',
                    '{"": [NaN]}', '{"": [Infinity]}', '{"": [{"extra":1e400}]}'):
            with self.subTest(raw=raw):
                form = self.form(self.values())
                form['story_data'] = raw
                form['story_checksum'] = hashlib.md5(raw.encode('utf-8')).hexdigest()
                self.assertFalse(self.post(form=form)['success'])
                self.assertEqual(self.state(), before)

    def test_client_required_fields_and_integer_boolean_distinction(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        fields = {
            'scores': ('song_id', 'difficulty', 'score', 'time_played'),
            'clearlamps': ('song_id', 'difficulty', 'clear_type'),
            'clearedsongs': ('song_id', 'difficulty', 'grade'),
            'unlocklist': ('unlock_key', 'complete'),
            'story': ('ma', 'mi', 'c', 'r'),
        }
        for name, required in fields.items():
            values = self.values()
            values[name][''] = [None]
            self.assertFalse(self.post(values=values)['success'])
            self.assertEqual(self.state(), before)
            for field in required:
                for invalid in ('missing', 'wrong_type'):
                    with self.subTest(name=name, field=field, invalid=invalid):
                        values = self.values()
                        row = values[name][''][0]
                        if invalid == 'missing':
                            del row[field]
                        else:
                            row[field] = 1 if type(row[field]) is bool else (
                                True if type(row[field]) is int else None)
                        self.assertFalse(self.post(values=values)['success'])
                        self.assertEqual(self.state(), before)
        for name in ('installid', 'devicemodelname', 'finalestate'):
            values = self.values()
            values[name]['val'] = None
            self.assertFalse(self.post(values=values)['success'])
            self.assertEqual(self.state(), before)

    def test_optional_client_fields_and_conditional_public_score_branch(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        for name, field, invalid in (('scores', 'perfect_count', 1.5), ('scores', 'health', None),
                                     ('scores', 'rank', '1'), ('clearlamps', 'ct', True)):
            values = self.values()
            values[name][''][0][field] = invalid
            self.assertFalse(self.post(values=values)['success'])
            self.assertEqual(self.state(), before)
        values = self.values()
        row = values['scores'][''][0]
        row.update(user_id=100, name='fixture', character=0, rating=123.45,
                   is_skill_sealed=False, is_char_uncapped=True, user_code='123456789')
        self.assertTrue(self.post(values=values)['success'])
        before = self.state()
        for field, invalid in (('name', None), ('character', '0'), ('user_id', False),
                               ('rating', '100'), ('is_skill_sealed', 0)):
            broken = deepcopy(values)
            broken['scores'][''][0][field] = invalid
            self.assertFalse(self.post(values=broken)['success'])
            self.assertEqual(self.state(), before)

    def test_empty_arrays_and_int_boundaries_round_trip(self):
        values = self.values()
        for name in ('scores', 'clearlamps', 'clearedsongs', 'unlocklist', 'story'):
            values[name][''] = []
        self.assertTrue(self.post(values=values)['success'])
        for name in ('scores', 'clearlamps', 'clearedsongs', 'unlocklist', 'story'):
            self.assertEqual(self.get()['value'][name], {'': []})
        values = self.values()
        values['scores'][''][0]['time_played'] = 2**63 - 1
        values['unlocklist'][''][0]['complete'] = -(2**31)
        self.assertTrue(self.post(values=values)['success'])
        before = self.state()
        values['scores'][''][0]['time_played'] = 2**63
        self.assertFalse(self.post(values=values)['success'])
        self.assertEqual(self.state(), before)

    def test_missing_save_uses_402_except_synthetic_full_unlock_and_requires_auth(self):
        self.assertEqual(self.get(), {'success': False, 'error_code': 402})
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            result = self.get()
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['version'], {'val': 1})
        self.assertTrue(result['value']['story'][''])
        self.assertEqual(self.state(), ([], []))
        self.assertFalse(self.post(authenticated=False)['success'])
        self.assertFalse(self.get(authenticated=False)['success'])
        self.assertEqual(self.state(), ([], []))

    def test_late_version_metadata_failure_rolls_back_entire_save(self):
        self.assertTrue(self.post()['success'])
        before = self.state()
        write = UserKVTable.__setitem__

        def fail_after_metadata(table, key, value):
            write(table, key, value)
            if table.class_name == 'save':
                raise InputError('fixture late metadata failure')

        values = self.values()
        values['version']['val'] = 0
        values['scores'][''][0]['score'] = 10000000
        with patch.object(UserKVTable, '__setitem__', fail_after_metadata):
            self.assertFalse(self.post(values=values)['success'])
        self.assertEqual(self.state(), before)

    def test_concurrent_legacy_upload_cannot_erase_other_upload_finale_or_version(self):
        self.assertTrue(self.post()['success'])
        values = self.values()
        values['version']['val'] = 0
        values['finalestate']['val'] = 'new-state'
        complete = self.form(values)
        legacy = self.form(self.values())
        for name in ('version', 'finalestate'):
            del legacy[name + '_data']
            del legacy[name + '_checksum']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda data: self.post(form=data), (complete, legacy)))
        self.assertTrue(all(result['success'] for result in results))
        result = self.get()['value']
        self.assertEqual(result['finalestate'], {'val': 'new-state'})
        self.assertEqual(result['version'], {'val': 0})

    def test_version_one_client_timestamp_round_trips_without_changing_storage_or_metadata(self):
        values = self.values()
        row = values['scores'][''][0]
        row.update(version=1, time_played=1790000000, ct=0)
        for _ in range(3):
            self.assertTrue(self.post(values=values)['success'])
            stored = json.loads(self.state()[0][0][1])[''][0]
            self.assertEqual(stored, row)
            fetched = self.get()['value']['scores'][''][0]
            self.assertEqual(fetched, {**row, 'time_played': 1790000000000})
            values['scores'][''][0] = {**fetched, 'time_played': fetched['time_played'] // 1000}
        before = self.state()
        values['scores'][''][0]['time_played'] = 1790000000000
        self.assertFalse(self.post(values=values)['success'])
        self.assertEqual(self.state(), before)

    def test_unknown_score_versions_keep_timestamp_and_invalid_version_types_fail(self):
        values = self.values()
        values['scores'][''][0]['version'] = 2
        self.assertTrue(self.post(values=values)['success'])
        self.assertEqual(self.get()['value']['scores'], values['scores'])
        before = self.state()
        for version in (True, '1', 1.0):
            values['scores'][''][0]['version'] = version
            self.assertFalse(self.post(values=values)['success'])
            self.assertEqual(self.state(), before)


if __name__ == '__main__':
    unittest.main()

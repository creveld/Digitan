import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.error import InputError
from core.sql import Connect
from core.user import UserLogin, UserRegister
from server import user as user_routes


class RegistrationCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'registration.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            for character in (0, 1):
                connection.execute('''INSERT INTO character VALUES (?, 'fixture', 20,
                    50, 50, 50, 50, 50, 50, 50, 50, 50, NULL, 1, 0, NULL, 0, 0)''', (character,))
            connection.commit()
        self.app = Flask(__name__)
        self.app.add_url_rule('/account', view_func=user_routes.register, methods=['POST'])
        self.app.add_url_rule('/user', endpoint='legacy_register', view_func=user_routes.register,
                              methods=['POST'])
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        patches = [patch.object(user_routes, 'Connect', factory)]
        patches += [patch.object(limiter, 'hit', return_value=True) for limiter in
                    (UserRegister.limiter_device, UserRegister.limiter_ip, UserLogin.limiter)]
        for replacement in patches:
            replacement.start()
            self.addCleanup(replacement.stop)

    def fields(self, name='fixture'):
        return {'name': name, 'password': 'fixture:password\u00e9',
                'email': name + '@example.test', 'device_id': 'fixture-device',
                'platform': 'ios', 'is_allow_marketing_email': 'true'}

    def register(self, fields=None, path='/account'):
        return self.app.test_client().post(path, data=self.fields() if fields is None else fields)

    def counts(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return tuple(connection.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                         for table in ('user', 'user_char', 'user_char_full', 'login'))

    def test_success_has_nested_token_and_persists_account_partners_and_session(self):
        response = self.register()
        result = response.get_json()
        self.assertTrue(result['success'])
        self.assertNotIn('access_token', result)
        self.assertIsInstance(result['value']['access_token'], str)
        self.assertEqual(self.counts(), (1, 2, 2, 1))
        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute('''SELECT u.user_id, u.name, u.email,
                u.is_allow_marketing_email, l.login_device FROM user u JOIN login l
                ON u.user_id=l.user_id WHERE l.access_token=?''',
                                     (result['value']['access_token'],)).fetchone()
        self.assertEqual(row, (result['value']['user_id'], 'fixture', 'fixture@example.test', 1,
                               'fixture-device'))

    def test_late_login_error_rolls_back_account_partners_and_issued_session(self):
        original = UserLogin.login

        def fail_after_login(user, *args, **kwargs):
            original(user, *args, **kwargs)
            raise InputError('fixture late login failure')

        with patch.object(UserLogin, 'login', fail_after_login):
            self.assertFalse(self.register().get_json()['success'])
        self.assertEqual(self.counts(), (0, 0, 0, 0))
        self.assertTrue(self.register().get_json()['success'])

    def test_response_error_rolls_back_then_legacy_alias_retry_succeeds(self):
        with patch.object(user_routes, 'success_return', side_effect=InputError('fixture response failure')):
            self.assertFalse(self.register().get_json()['success'])
        self.assertEqual(self.counts(), (0, 0, 0, 0))
        self.assertTrue(self.register(path='/user').get_json()['success'])

    def test_required_fields_and_marketing_boolean_validate_before_database_access(self):
        cases = []
        for field in ('name', 'password', 'email'):
            fields = self.fields()
            del fields[field]
            cases.append(fields)
        fields = self.fields()
        fields['is_allow_marketing_email'] = 'invalid'
        cases.append(fields)
        for fields in cases:
            with self.subTest(fields=fields), patch.object(user_routes, 'Connect') as connect:
                response = self.register(fields)
                self.assertEqual(response.get_json(), {'success': False, 'error_code': 108})
                connect.assert_not_called()

    def test_competing_same_name_creates_one_complete_account(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.register().get_json(), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual([result['error_code'] for result in results if not result['success']], [101])
        self.assertEqual(self.counts(), (1, 2, 2, 1))


if __name__ == '__main__':
    unittest.main()

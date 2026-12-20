import base64
import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask, request

from core.sql import Connect
from core.user import UserLogin
from server import auth as auth_routes


class AuthCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'auth.db')
        self.password = 'fixture:password\u00e9'
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, name, password) VALUES (100, ?, ?)',
                               ('fixture', hashlib.sha256(self.password.encode('utf-8')).hexdigest()))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.add_url_rule('/auth/login', view_func=auth_routes.login, methods=['POST'])

        @self.app.route('/probe')
        @auth_routes.auth_required(request)
        def probe(user_id):
            return {'success': True, 'user_id': user_id}

        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        replacement = patch.object(auth_routes, 'Connect', factory)
        replacement.start()
        self.addCleanup(replacement.stop)
        replacement = patch.object(UserLogin.limiter, 'hit', return_value=True)
        replacement.start()
        self.addCleanup(replacement.stop)

    def authorization(self, password=None):
        credentials = 'fixture:' + (self.password if password is None else password)
        return 'Basic ' + base64.b64encode(credentials.encode('utf-8')).decode('ascii')

    def token_count(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('SELECT count(*) FROM login').fetchone()[0]

    def login(self, authorization, fields=None):
        headers = {'DeviceId': 'fixture-device'}
        if authorization is not None:
            headers['Authorization'] = authorization
        return self.app.test_client().post('/auth/login', headers=headers,
                                          data={'grant_type': 'client_credentials'} if fields is None else fields)

    def test_valid_client_basic_preserves_colon_unicode_password_and_top_level_token(self):
        response = self.login(self.authorization())
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertTrue(result['success'])
        self.assertEqual(result['user_id'], 100)
        self.assertEqual(result['token_type'], 'Bearer')
        self.assertIsInstance(result['access_token'], str)
        self.assertNotIn('value', result)
        with closing(sqlite3.connect(self.db_path)) as connection:
            row = connection.execute('SELECT user_id, login_device FROM login WHERE access_token=?',
                                     (result['access_token'],)).fetchone()
        self.assertEqual(row, (100, 'fixture-device'))

    def test_missing_or_unsupported_grant_returns_json_before_database_access(self):
        for fields in ({}, {'grant_type': ''}, {'grant_type': 'password'}):
            with self.subTest(fields=fields), patch.object(auth_routes, 'Connect') as connect:
                response = self.login(self.authorization(), fields)
                self.assertEqual(response.get_json(), {'success': False, 'error_code': 108})
                self.assertEqual(response.status_code, 200)
                connect.assert_not_called()

    def test_malformed_basic_returns_credential_error_before_database_access(self):
        encoded = lambda raw: base64.b64encode(raw).decode('ascii')
        headers = [None, '', 'Bearer test-token', 'Basic', 'Basic !!!!',
                   'Basic Zm9v', 'Basic ' + encoded(b'fixture'),
                   'Basic ' + encoded(b'\xff:password'),
                   'Basic ' + encoded(b':password'), 'Basic ' + encoded(b'fixture:'),
                   self.authorization() + '!']
        for header in headers:
            with self.subTest(header=header), patch.object(auth_routes, 'Connect') as connect:
                response = self.login(header)
                self.assertEqual(response.get_json(), {'success': False, 'error_code': 104})
                self.assertEqual(response.status_code, 403)
                connect.assert_not_called()

    def test_wrong_password_retains_client_error_and_creates_no_session(self):
        before = self.token_count()
        response = self.login(self.authorization('wrong'))
        self.assertEqual(response.get_json(), {'success': False, 'error_code': 104})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.token_count(), before)

    def test_invalid_bearer_scheme_cannot_authenticate_known_token(self):
        for header in (None, '', 'Garbag test-token', 'Basic  test-token',
                       'Bearer', 'Bearer ', 'Bearer test-token extra'):
            with self.subTest(header=header), patch.object(auth_routes, 'Connect') as connect:
                response = self.app.test_client().get('/probe', headers={
                    'Authorization': header} if header is not None else {})
                self.assertEqual(response.get_json(), {'success': False, 'error_code': -4})
                self.assertEqual(response.status_code, 403)
                connect.assert_not_called()

    def test_auth_schemes_case_insensitive_and_valid_bearer_uses_stored_session(self):
        response = self.login(self.authorization().replace('Basic ', 'bAsIc '))
        login = response.get_json()
        self.assertTrue(login['success'])
        for scheme in ('Bearer', 'bearer', 'bEaReR'):
            result = self.app.test_client().get('/probe', headers={
                'Authorization': scheme + ' ' + login['access_token']}).get_json()
            self.assertEqual(result, {'success': True, 'user_id': 100})


if __name__ == '__main__':
    unittest.main()

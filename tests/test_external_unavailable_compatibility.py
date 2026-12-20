import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.config_manager import Config
from core.sql import Connect
from server import auth as auth_routes, purchase as purchase_routes, user as user_routes


class ExternalUnavailableCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db_path = str(Path(temporary.name) / 'external.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, name, ticket) VALUES (100, ?, 123)', ('fixture',))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('fixture-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(user_routes.bp)
        self.app.register_blueprint(user_routes.bp2)
        self.app.register_blueprint(purchase_routes.bp)
        if hasattr(auth_routes, 'oauth_login'):
            self.app.add_url_rule('/auth/login/oauth/<provider>', view_func=auth_routes.oauth_login,
                                  methods=['POST'])
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        replacement = patch.object(auth_routes, 'Connect', factory)
        replacement.start()
        self.addCleanup(replacement.stop)
        replacement = patch.object(Config, 'ALLOW_APPVERSION', [])
        replacement.start()
        self.addCleanup(replacement.stop)

    def snapshot(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return '\n'.join(connection.iterdump())

    def assert_unavailable(self, response):
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(silent=True), {'success': False, 'error_code': 151})

    def test_oauth_failure_does_not_issue_tokens_or_touch_database(self):
        before = self.snapshot()
        paths = ['/account/oauth'] + [f'/auth/login/oauth/{provider}'
                                     for provider in ('google', 'apple', 'facebook', 'facebook-limited')]
        with patch.object(auth_routes, 'Connect') as auth_connect, patch.object(user_routes, 'Connect') as user_connect:
            for path in paths:
                with self.subTest(path=path):
                    response = self.app.test_client().post(path, data={
                        'access_token': 'unverified-provider-token',
                        'username': 'fixture-new', 'username_token': 'unverified-username-token',
                        'is_allow_marketing_email': 'true',
                    })
                    self.assert_unavailable(response)
                    self.assertNotIn('access_token', response.get_json())
            auth_connect.assert_not_called()
            user_connect.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_authenticated_receipts_checkout_and_migration_do_not_grant_rewards(self):
        before = self.snapshot()
        cases = [
            ('POST', '/purchase/me/ticket', {'version': '3', 'platform': 'ios',
                                           'sku': 'fixture-sku', 'iosTransactionId': 'fixture-id',
                                           'receiptCipheredPayload': 'Zm9yZ2Vk'}),
            ('POST', '/purchase/me/ticket/restore', {'version': '3', 'platform_1': 'android',
                                                   'sku_1': 'fixture-sku', 'receiptCipheredPayload_1': 'forged'}),
            ('GET', '/purchase/paymentlink', {}),
            ('GET', '/user/me/migration_code?fragment=999999', {}),
        ]
        for method, path, data in cases:
            with self.subTest(path=path):
                response = self.app.test_client().open(path, method=method, data=data,
                                                      headers={'Authorization': 'Bearer fixture-token'})
                self.assert_unavailable(response)
                self.assertNotIn('value', response.get_json())
                self.assertEqual(self.snapshot(), before)

    def test_protected_routes_reject_missing_or_invalid_bearer(self):
        for path, method in (('/purchase/me/ticket', 'POST'), ('/purchase/me/ticket/restore', 'POST'),
                             ('/purchase/paymentlink', 'GET'), ('/user/me/migration_code', 'GET')):
            for authorization in (None, 'Basic fixture-token', 'Bearer unknown-token'):
                with self.subTest(path=path, authorization=authorization):
                    headers = {} if authorization is None else {'Authorization': authorization}
                    response = self.app.test_client().open(path, method=method, headers=headers)
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.get_json(silent=True), {'success': False, 'error_code': -4})

    def test_header_checks_precede_unavailable_and_database_access(self):
        with patch.object(Config, 'ALLOW_APPVERSION', ['fixture-version']), patch.object(auth_routes, 'Connect') as connect:
            for path, method in (('/account/oauth', 'POST'), ('/auth/login/oauth/apple', 'POST'),
                                 ('/purchase/me/ticket', 'POST'), ('/user/me/migration_code', 'GET')):
                with self.subTest(path=path):
                    response = self.app.test_client().open(path, method=method,
                                                          headers={'Authorization': 'Bearer fixture-token'})
                    self.assertEqual(response.status_code, 403)
                    self.assertEqual(response.get_json(silent=True), {'success': False, 'error_code': 5})
            connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from time import sleep
from unittest.mock import patch

from flask import Flask

from core.error import InputError
from core.item import ItemCore
from core.redeem import Redeem, UserRedeem
from core.sql import Connect
from server import auth as auth_routes, purchase as purchase_routes


class RedeemCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'redeem.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            for user_id in (100, 101):
                connection.execute('INSERT INTO user(user_id, name, ticket) VALUES (?, ?, 10)',
                                   (user_id, 'fixture' + str(user_id)))
                connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, ?)',
                                   ('token' + str(user_id), user_id))
            connection.commit()
        self.app = Flask(__name__)
        self.app.add_url_rule('/purchase/me/redeem', view_func=purchase_routes.redeem,
                              methods=['POST'])
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (purchase_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)

    def code(self, name='fixture', kind=0,
             items=(('memory', 'memory', 5), ('fragment', 'fragment', 125))):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO redeem VALUES (?, ?)', (name, kind))
            connection.executemany('INSERT INTO redeem_item VALUES (?, ?, ?, ?)',
                                   [(name, *item) for item in items])
            connection.commit()

    def request(self, user_id=100, code='fixture', authenticated=True, fields=None):
        with self.app.test_client() as client:
            return client.post('/purchase/me/redeem', data={'code': code} if fields is None else fields,
                               headers={'Authorization': 'Bearer token' + str(user_id)}
                               if authenticated else {}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return tuple(connection.execute(sql).fetchall() for sql in (
                'SELECT user_id, ticket FROM user ORDER BY user_id',
                'SELECT * FROM user_redeem ORDER BY user_id, code',
                'SELECT * FROM user_item ORDER BY user_id, item_id, type'))

    def test_mixed_rewards_return_local_fragment_coupon_and_grant_server_items(self):
        self.code(items=(('memory', 'memory', 5), ('fragment', 'fragment', 125),
                         ('core_generic', 'core', 3)))
        self.assertEqual(self.request(), {'success': True, 'value': {'coupon': 'fragment125'}})
        self.assertEqual(self.state(), ([(100, 15), (101, 10)], [(100, 'fixture')],
                                        [(100, 'core_generic', 'core', 3)]))

    def test_global_and_per_user_replays_keep_existing_error_policy(self):
        self.code()
        self.assertTrue(self.request()['success'])
        before = self.state()
        for user_id in (100, 101):
            self.assertEqual(self.request(user_id)['error_code'], 505)
            self.assertEqual(self.state(), before)
        self.code('per-user', kind=1)
        for user_id in (100, 101):
            self.assertTrue(self.request(user_id, 'per-user')['success'])
            before = self.state()
            self.assertEqual(self.request(user_id, 'per-user')['error_code'], 506)
            self.assertEqual(self.state(), before)

    def test_competing_global_and_per_user_claims_grant_once(self):
        insert_claim = UserRedeem.insert_user_redeem

        def delayed_insert(redeem):
            sleep(0.05)
            insert_claim(redeem)

        for name, kind, users, error in (('global', 0, (100, 101), 505),
                                          ('per-user', 1, (100, 100), 506)):
            with self.subTest(kind=kind):
                self.code(name, kind=kind)
                start = Barrier(2)

                def claim(user_id):
                    start.wait(timeout=5)
                    return self.request(user_id, name)

                with patch.object(UserRedeem, 'insert_user_redeem', delayed_insert), \
                        ThreadPoolExecutor(max_workers=2) as executor:
                    results = list(executor.map(claim, users))
                self.assertEqual(sum(result['success'] for result in results), 1)
                self.assertEqual([result['error_code'] for result in results if not result['success']],
                                 [error])
        self.assertEqual(sum(ticket for _, ticket in self.state()[0]), 30)
        self.assertEqual(len(self.state()[1]), 2)

    def test_late_reward_error_restores_claim_and_earlier_rewards_then_retry_succeeds(self):
        self.code(items=(('memory', 'memory', 5), ('core_generic', 'core', 3)))
        before = self.state()
        select_items = Redeem.select_items

        def ordered_items(redeem):
            select_items(redeem)
            redeem.items.sort(key=lambda item: item.item_type != 'memory')

        with patch.object(Redeem, 'select_items', ordered_items), \
                patch.object(ItemCore, 'user_claim_item', side_effect=InputError('fixture late failure')):
            self.assertFalse(self.request()['success'])
        self.assertEqual(self.state(), before)
        self.assertTrue(self.request()['success'])

    def test_response_error_restores_claim_and_all_rewards_then_retry_succeeds(self):
        self.code()
        before = self.state()
        with patch.object(purchase_routes, 'success_return', side_effect=InputError('fixture response failure')):
            self.assertFalse(self.request()['success'])
        self.assertEqual(self.state(), before)
        self.assertTrue(self.request()['success'])

    def test_missing_unknown_empty_and_unauthenticated_requests_preserve_state(self):
        self.code()
        before = self.state()
        self.assertEqual(self.request(code='unknown')['error_code'], 504)
        for fields in ({}, {'code': ''}):
            self.assertEqual(self.request(fields=fields), {'success': False, 'error_code': 108})
        self.assertFalse(self.request(authenticated=False)['success'])
        self.assertEqual(self.state(), before)

    def test_explicit_zero_is_preserved_and_null_defaults_to_one(self):
        self.code(items=(('memory', 'memory', 0), ('fragment', 'fragment', 0),
                         ('core_generic', 'core', None)))
        self.assertEqual(self.request(), {'success': True, 'value': {'coupon': ''}})
        self.assertEqual(self.state(), ([(100, 10), (101, 10)], [(100, 'fixture')],
                                        [(100, 'core_generic', 'core', 1)]))


if __name__ == '__main__':
    unittest.main()

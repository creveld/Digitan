import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.constant import Constant
from core.sql import Connect
from server import auth as auth_routes, friend as friend_routes, purchase as purchase_routes


class FriendCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'friends.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            columns = connection.execute('PRAGMA table_info(user)').fetchall()
            for user_id in (100, 101, 102):
                values = {row[1]: 0 if row[2].lower() in ('int', 'real') else '' for row in columns}
                values.update(user_id=user_id, name=f'fixture-{user_id}', user_code=str(123456000+user_id),
                              join_date='0', favorite_character=-1, showcase_characters='[-1,-1,-1]')
                connection.execute('INSERT INTO user (' + ','.join(values) + ') VALUES (' +
                                   ','.join('?' for _ in values) + ')', list(values.values()))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(friend_routes.bp)
        self.app.register_blueprint(purchase_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (friend_routes, purchase_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch.object(Constant, 'MAX_FRIEND_COUNT', 1)
        replacement.start()
        self.addCleanup(replacement.stop)

    def post(self, path, **fields):
        with self.app.test_client() as client:
            return client.post(path, data=fields, headers={'Authorization': 'Bearer test-token'}).get_json()

    def add(self, user_id):
        return self.post('/friend/me/add', friend_code=str(123456000+user_id))

    def stored(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return [row[0] for row in connection.execute('SELECT user_id_other FROM friend WHERE user_id_me=100 ORDER BY user_id_other')]

    def test_full_list_uses_client_error_and_slot_purchase_expands_capacity(self):
        self.assertTrue(self.add(101)['success'])
        self.assertEqual(self.add(102), {'success': False, 'error_code': 601})
        self.assertEqual(self.stored(), [101])
        self.assertEqual(self.post('/purchase/me/friend/fragment')['value']['max_friend'], 2)
        result = self.add(102)
        self.assertTrue(result['success'])
        self.assertEqual(self.stored(), [101, 102])
        for friend in result['value']['friends']:
            self.assertIs(type(friend['is_char_uncapped']), bool)
            self.assertIs(type(friend['is_char_uncapped_override']), bool)

    def test_duplicate_self_and_delete_keep_capacity_consistent(self):
        self.assertEqual(self.add(100), {'success': False, 'error_code': 604})
        self.assertTrue(self.add(101)['success'])
        self.assertEqual(self.add(101), {'success': False, 'error_code': 602})
        self.assertTrue(self.post('/friend/me/delete', friend_id='101')['success'])
        self.assertTrue(self.add(102)['success'])
        self.assertEqual(self.stored(), [102])

    def test_concurrent_additions_cannot_exceed_capacity(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.add, (101, 102)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual([result['error_code'] for result in results if not result['success']], [601])
        self.assertEqual(len(self.stored()), 1)

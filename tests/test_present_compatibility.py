import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from time import time
from unittest.mock import patch

from flask import Flask

from core.sql import Connect
from server import auth as auth_routes, present as present_routes


class PresentCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'presents.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, name, ticket) VALUES (100, ?, 10)', ('fixture',))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(present_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (present_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)

    def gift(self, name='gift', items=(('memory', 'memory', 5),), expired=False, assigned=True):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO present VALUES (?, ?, NULL)',
                               (name, int(time() * 1000) + (-100000 if expired else 100000)))
            if assigned:
                connection.execute('INSERT INTO user_present VALUES (100, ?)', (name,))
            for item_id, kind, amount in items:
                connection.execute('INSERT INTO present_item VALUES (?, ?, ?, ?)', (name, item_id, kind, amount))
            connection.commit()

    def request(self, name='gift', authenticated=True):
        with self.app.test_client() as client:
            return client.post('/present/me/claim/' + name,
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (connection.execute('SELECT ticket FROM user WHERE user_id=100').fetchone()[0],
                    connection.execute('SELECT * FROM user_present ORDER BY present_id').fetchall(),
                    connection.execute('SELECT * FROM user_item ORDER BY item_id').fetchall())

    def test_catalog_normalizes_description_preserves_zero_and_omits_empty_expired_gifts(self):
        self.gift(items=(('core_generic', 'core', 0),))
        self.gift('empty', items=())
        self.gift('expired', expired=True)
        with self.app.test_client() as client:
            result = client.get('/present/me', headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(result['success'])
        self.assertEqual(len(result['value']), 1)
        gift = result['value'][0]
        self.assertEqual(gift['present_id'], 'gift')
        self.assertIsInstance(gift['expire_ts'], int)
        self.assertGreater(gift['expire_ts'], 10**12)
        self.assertEqual(gift['description'], '')
        self.assertEqual(gift['items'], [{'id': 'core_generic', 'type': 'core', 'amount': 0}])

    def test_success_consumes_assignment_and_grants_entire_batch_once(self):
        self.gift(items=(('memory', 'memory', 5), ('core_generic', 'core', 3)))
        self.assertEqual(self.request(), {'success': True})
        self.assertEqual(self.state(), (15, [], [(100, 'core_generic', 'core', 3)]))
        self.assertFalse(self.request()['success'])
        self.assertEqual(self.state(), (15, [], [(100, 'core_generic', 'core', 3)]))

    def test_concurrent_claims_grant_once(self):
        self.gift()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request(), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(self.state(), (15, [], []))

    def test_late_protocol_failure_restores_assignment_and_earlier_rewards(self):
        from core.error import InputError
        from core.item import ItemCore
        self.gift(items=(('memory', 'memory', 5), ('core_generic', 'core', 3)))
        before = self.state()
        from core.present import Present
        select_items = Present.select_items

        def ordered_items(present):
            select_items(present)
            present.items.sort(key=lambda item: item.item_type != 'memory')

        with patch.object(Present, 'select_items', ordered_items), \
                patch.object(ItemCore, 'user_claim_item', side_effect=InputError('fixture reward failure')):
            self.assertFalse(self.request()['success'])
        self.assertEqual(self.state(), before)
        self.assertTrue(self.request()['success'])

    def test_expired_empty_unassigned_and_unauthenticated_claims_preserve_state(self):
        self.gift('expired', expired=True)
        self.gift('empty', items=())
        self.gift('unassigned', assigned=False)
        self.gift()
        before = self.state()
        for name in ('expired', 'empty', 'unassigned', 'missing'):
            self.assertFalse(self.request(name)['success'])
            self.assertEqual(self.state(), before)
        self.assertFalse(self.request(authenticated=False)['success'])
        self.assertEqual(self.state(), before)


if __name__ == '__main__':
    unittest.main()

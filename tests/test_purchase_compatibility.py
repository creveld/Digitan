import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.sql import Connect
from server import auth as auth_routes, purchase as purchase_routes


class PurchaseCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'purchases.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            connection.execute('INSERT INTO user(user_id, name, ticket) VALUES (100, ?, 100)', ('fixture',))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            for name, available in [('fixture-one', 1), ('fixture-two', 1), ('disabled', 0)]:
                connection.execute('INSERT INTO item VALUES (?, ?, ?)', (name, 'single', available))
                connection.execute('INSERT INTO purchase VALUES (?, 70, 70, -1, -1, ?)', (name, ''))
                connection.execute('INSERT INTO purchase_item VALUES (?, ?, ?, 1)', (name, name, 'single'))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(purchase_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (purchase_routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)

    def initialize_fragment_stamina(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('''UPDATE user SET stamina=12, max_stamina_ts=0,
                next_fragstam_ts=0, world_mode_locked_end_ts=123 WHERE user_id=100''')
            connection.commit()

    def request_fragment_stamina(self, authenticated=True, kind='fragment'):
        with self.app.test_client() as client:
            return client.post('/purchase/me/stamina/' + kind,
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def fragment_stamina_state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('''SELECT stamina, max_stamina_ts,
                next_fragstam_ts, world_mode_locked_end_ts, ticket FROM user WHERE user_id=100''').fetchone()

    def test_fragment_stamina_success_cooldown_retry_and_client_types(self):
        from core.constant import Constant
        self.initialize_fragment_stamina()
        with patch.object(purchase_routes, 'time', return_value=1000):
            result = self.request_fragment_stamina()
            self.assertTrue(result['success'])
            value = result['value']
            self.assertEqual(value['stamina'], 18)
            self.assertEqual(value['next_fragstam_ts'], 1000000 + Constant.FRAGSTAM_RECOVER_TICK)
            self.assertEqual(value['world_mode_locked_end_ts'], -1)
            for field in ('stamina', 'max_stamina_ts', 'next_fragstam_ts'):
                self.assertIs(type(value[field]), int)
            before = self.fragment_stamina_state()
            result = self.request_fragment_stamina()
            self.assertEqual(result['error_code'], 905)
            self.assertEqual(self.fragment_stamina_state(), before)

    def test_fragment_stamina_reward_failure_rolls_back_cooldown_and_reward(self):
        from core.error import InputError
        from core.item import Stamina6
        self.initialize_fragment_stamina()
        before = self.fragment_stamina_state()
        grant = Stamina6.user_claim_item

        def fail_after_reward(item, user):
            grant(item, user)
            raise InputError('fixture failed fragment stamina reward')

        with patch.object(Stamina6, 'user_claim_item', fail_after_reward):
            self.assertFalse(self.request_fragment_stamina()['success'])
        self.assertEqual(self.fragment_stamina_state(), before)

    def test_fragment_stamina_response_failure_rolls_back_all_writes(self):
        from core.error import InputError
        self.initialize_fragment_stamina()
        before = self.fragment_stamina_state()
        with patch.object(purchase_routes, 'success_return', side_effect=InputError('fixture failed stamina response')):
            self.assertFalse(self.request_fragment_stamina()['success'])
        self.assertEqual(self.fragment_stamina_state(), before)

    def test_fragment_stamina_concurrent_claims_and_invalid_requests(self):
        self.initialize_fragment_stamina()
        before = self.fragment_stamina_state()
        self.assertFalse(self.request_fragment_stamina(authenticated=False)['success'])
        self.assertFalse(self.request_fragment_stamina(kind='unknown')['success'])
        self.assertEqual(self.fragment_stamina_state(), before)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request_fragment_stamina(), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(next(result['error_code'] for result in results if not result['success']), 905)
        value = next(result['value'] for result in results if result['success'])
        self.assertEqual(self.fragment_stamina_state(),
                         (18, value['max_stamina_ts'], value['next_fragstam_ts'], -1, 100))

    def prepare_pick_tickets(self, amount=1, end=2000000, price=70):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("INSERT INTO user_item VALUES (100, 'pick_ticket', 'pick_ticket', ?)", (amount,))
            connection.execute("UPDATE purchase SET discount_from=1, discount_to=?, discount_reason='pick_ticket', price=? WHERE purchase_name IN ('fixture-one', 'fixture-two')",
                               (end, price))
            connection.commit()

    def test_single_ticket_request_consumes_coupon_even_when_catalog_price_zero(self):
        self.prepare_pick_tickets(amount=2, price=0)
        with patch('core.purchase.time', return_value=1000):
            result = self.request_buy('fixture-one', ticket_used='true')
        self.assertTrue(result['success'])
        self.assertEqual(self.state(), (100, [('fixture-one', 'single', 1), ('pick_ticket', 'pick_ticket', 1)]))

    def test_single_ticket_no_coupon_never_falls_back_to_memories(self):
        self.prepare_pick_tickets(amount=0)
        before = self.state()
        with patch('core.purchase.time', return_value=1000):
            self.assertFalse(self.request_buy('fixture-one', ticket_used='true')['success'])
        self.assertEqual(self.state(), before)

    def test_single_ticket_ineligible_and_malformed_requests_preserve_state(self):
        self.prepare_pick_tickets()
        before = self.state()
        with patch('core.purchase.time', return_value=1000):
            self.assertFalse(self.request_buy('fixture-one', ticket_used='TRUE')['success'])
            with self.app.test_client() as client:
                result = client.post('/purchase/me/pack', data={'pack_id': 'fixture-one', 'ticket_used': 'true'},
                                     headers={'Authorization': 'Bearer test-token'}).get_json()
            self.assertFalse(result['success'])
        self.assertEqual(self.state(), before)
        with patch('core.purchase.time', return_value=3000):
            self.assertFalse(self.request_buy('fixture-one', ticket_used='true')['success'])
        self.assertEqual(self.state(), before)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute("UPDATE purchase SET discount_reason='' WHERE purchase_name='fixture-one'")
            connection.commit()
        with patch('core.purchase.time', return_value=1000):
            self.assertFalse(self.request_buy('fixture-one', ticket_used='true')['success'])
        self.assertEqual(self.state(), before)

    def test_single_ticket_late_response_failure_rolls_back_coupon_and_reward(self):
        from core.error import InputError
        self.prepare_pick_tickets()
        before = self.state()
        with patch('core.purchase.time', return_value=1000), \
                patch.object(purchase_routes, 'success_return', side_effect=InputError('fixture single response')):
            self.assertFalse(self.request_buy('fixture-one', ticket_used='true')['success'])
        self.assertEqual(self.state(), before)

    def test_single_ticket_concurrent_distinct_songs_cannot_spend_coupon_twice(self):
        self.prepare_pick_tickets()
        with patch('core.purchase.time', return_value=1000):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda name: self.request_buy(name, ticket_used='true'),
                                        ['fixture-one', 'fixture-two']))
        self.assertEqual(sum(result['success'] for result in results), 1)
        balance, items = self.state()
        self.assertEqual(balance, 100)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[-1], ('pick_ticket', 'pick_ticket', 0))

    def test_single_ticket_open_ended_offer_survives_catalog_and_purchase(self):
        self.prepare_pick_tickets(end=-1)
        with patch('core.purchase.time', return_value=1000):
            with self.app.test_client() as client:
                result = client.get('/purchase/bundle/single', headers={'Authorization': 'Bearer test-token'}).get_json()
            row = next(row for row in result['value'] if row['name'] == 'fixture-one')
            self.assertEqual((row['price'], row['discount_to'], row['discount_reason']), (0, -1, 'pick_ticket'))
            self.assertTrue(self.request_buy('fixture-one', ticket_used='true')['success'])
        self.assertEqual(self.state(), (100, [('fixture-one', 'single', 1), ('pick_ticket', 'pick_ticket', 0)]))

    def request_buy(self, name, authenticated=True, **fields):
        with self.app.test_client() as client:
            return client.post('/purchase/me/pack', data={'single_id': name, **fields},
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            balance = connection.execute('SELECT ticket FROM user WHERE user_id=100').fetchone()[0]
            items = connection.execute('SELECT item_id, type, amount FROM user_item ORDER BY item_id').fetchall()
            return balance, items

    def request_special(self, item_id, **fields):
        with self.app.test_client() as client:
            return client.post('/purchase/me/item', data={'item_id': item_id, **fields},
                               headers={'Authorization': 'Bearer test-token'}).get_json()

    def grant_boost_tickets(self, amount=1):
        from core.item import ItemFactory
        from core.user import UserOnline
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            item = ItemFactory.from_dict({'type': 'memory_boost_ticket', 'amount': amount}, cursor)
            item.user_claim_item(UserOnline(cursor, 100))

    def test_boost_coupon_consumes_one_without_debit_and_survives_refresh(self):
        from core.user import UserOnline
        self.grant_boost_tickets(2)
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE user SET ticket=0 WHERE user_id=100')
            connection.commit()
        result = self.request_special('prog_boost_300', ticket_used='true')
        self.assertTrue(result['success'])
        self.assertEqual((result['value']['ticket'], result['value']['memory_boost_ticket']), (0, 1))
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            self.assertEqual(UserOnline(cursor, 100).memory_boost_ticket, 1)
            self.assertEqual(cursor.execute('SELECT prog_boost FROM user WHERE user_id=100').fetchone()[0], 300)

    def test_no_coupon_never_falls_back_to_charging_memories(self):
        result = self.request_special('prog_boost_300', ticket_used='true')
        self.assertFalse(result['success'])
        self.assertEqual(self.state(), (100, []))

    def test_coupon_payment_failure_rolls_back_consumption(self):
        from core.item import ProgBoost
        from core.error import InputError
        self.grant_boost_tickets()
        before = self.state()
        with patch.object(ProgBoost, 'user_claim_item', side_effect=InputError('fixture reward failure')):
            self.assertFalse(self.request_special('prog_boost_300', ticket_used='true')['success'])
        self.assertEqual(self.state(), before)

    def test_concurrent_coupon_purchases_cannot_spend_one_ticket_twice(self):
        self.grant_boost_tickets()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request_special('prog_boost_300', ticket_used='true'), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(self.state(), (100, [('memory_boost_ticket', 'memory_boost_ticket', 0)]))

    def test_false_coupon_flag_charges_memories_and_preserves_coupon(self):
        self.grant_boost_tickets()
        result = self.request_special('prog_boost_300', ticket_used='false')
        self.assertTrue(result['success'])
        self.assertEqual((result['value']['ticket'], result['value']['memory_boost_ticket']), (50, 1))
        for item_id, flag in [('stamina6', 'true'), ('prog_boost_300', 'TRUE')]:
            self.assertFalse(self.request_special(item_id, ticket_used=flag)['success'])
        self.assertEqual(self.state(), (50, [('memory_boost_ticket', 'memory_boost_ticket', 1)]))

    def test_fixed_price_stamina_and_boost_do_not_require_catalog_rows(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE user SET max_stamina_ts=0, world_mode_locked_end_ts=123 WHERE user_id=100')
            connection.commit()
        stamina = self.request_special('stamina6')
        self.assertTrue(stamina['success'])
        self.assertEqual(stamina['value']['ticket'], 50)
        self.assertEqual(stamina['value']['stamina'], 18)
        self.assertEqual(stamina['value']['world_mode_locked_end_ts'], -1)
        boost = self.request_special('prog_boost_300')
        self.assertTrue(boost['success'])
        self.assertEqual(boost['value']['ticket'], 0)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                'SELECT prog_boost, world_mode_locked_end_ts FROM user WHERE user_id=100').fetchone(), (300, -1))

    def test_special_purchase_insufficient_balance_and_invalid_item_do_not_mutate(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE user SET ticket=49, prog_boost=0, max_stamina_ts=123 WHERE user_id=100')
            connection.commit()
        for item_id in ('stamina6', 'prog_boost_300', 'memory'):
            self.assertFalse(self.request_special(item_id)['success'])
        self.assertEqual(self.state(), (49, []))
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute(
                'SELECT prog_boost, max_stamina_ts FROM user WHERE user_id=100').fetchone(), (0, 123))

    def test_special_purchase_reward_failure_rolls_back_debit(self):
        from core.item import Stamina6
        from core.error import InputError

        def fail_after_reward(item, user):
            user.update_user_one_column('world_mode_locked_end_ts', 123)
            raise InputError('fixture reward failure')

        with patch.object(Stamina6, 'user_claim_item', fail_after_reward):
            self.assertFalse(self.request_special('stamina6')['success'])
        self.assertEqual(self.state(), (100, []))
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertIsNone(connection.execute(
                'SELECT world_mode_locked_end_ts FROM user WHERE user_id=100').fetchone()[0])

    def test_catalog_exposes_database_availability_as_client_boolean(self):
        with self.app.test_client() as client:
            response = client.get('/purchase/bundle/single',
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(response['success'])
        catalog = {row['name']: row for row in response['value']}
        for name, expected in [('fixture-one', True), ('fixture-two', True), ('disabled', False)]:
            first = catalog[name]['items'][0]
            self.assertEqual((first['id'], first['type']), (name, 'single'))
            self.assertIs(first['is_available'], expected)
            self.assertIs(type(catalog[name]['price']), int)
        self.assertEqual(self.state(), (100, []))

    def test_disabled_and_missing_catalog_items_cannot_be_bought(self):
        self.assertFalse(self.request_buy('disabled')['success'])
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('DELETE FROM item WHERE item_id=?', ('fixture-one',))
            connection.commit()
        self.assertFalse(self.request_buy('fixture-one')['success'])
        self.assertEqual(self.state(), (100, []))

    def test_late_reward_failure_rolls_back_balance_and_prior_rewards(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO item VALUES (?, ?, 1)', ('missing-core', 'core'))
            connection.execute('INSERT INTO purchase_item VALUES (?, ?, ?, -2)',
                               ('fixture-one', 'missing-core', 'core'))
            connection.commit()
        result = self.request_buy('fixture-one')
        self.assertFalse(result['success'])
        self.assertEqual(self.state(), (100, []))

    def test_concurrent_distinct_purchases_cannot_overspend(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.request_buy, ['fixture-one', 'fixture-two']))
        self.assertEqual(sum(result['success'] for result in results), 1)
        balance, items = self.state()
        self.assertEqual(balance, 30)
        self.assertEqual(len(items), 1)
        self.assertIn(items[0], [('fixture-one', 'single', 1), ('fixture-two', 'single', 1)])

    def test_unauthenticated_purchase_does_not_debit_or_grant(self):
        self.assertEqual(self.request_buy('fixture-one', authenticated=False),
                         {'success': False, 'error_code': -4})
        self.assertEqual(self.state(), (100, []))

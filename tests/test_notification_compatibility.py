import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.config_manager import Config
from core.error import InputError
from core.notification import RoomInviteNotification
from core.sql import Connect
from core.linkplay import RemoteMultiPlayer
from server import auth as auth_routes, multiplayer as multiplayer_routes, others as routes


class NotificationCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'notifications.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.executescript('''CREATE TABLE notification(
                user_id int, id int, type text, content text, sender_user_id int,
                sender_name text, timestamp int, PRIMARY KEY(user_id, id));''')
            connection.execute("INSERT INTO user(user_id, name) VALUES (100, 'fixture')")
            connection.execute("INSERT INTO login(access_token, user_id) VALUES ('fixture-token', 100)")
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)

        def factory(**kwargs):
            kwargs.pop('in_memory', None)
            return Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)

        for module in (routes, auth_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)
        replacement = patch('core.notification.time', return_value=1000)
        replacement.start()
        self.addCleanup(replacement.stop)

    def enqueue(self, id, token, user_id=100, timestamp=1000000, kind='room_inv'):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('INSERT INTO notification VALUES (?, ?, ?, ?, 101, ?, ?)',
                               (user_id, id, kind, token, 'sender-' + token, timestamp))
            connection.commit()

    def queue(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('SELECT * FROM notification ORDER BY user_id, id').fetchall()

    def request(self, authenticated=True):
        with self.app.test_client() as client:
            return client.get('/notification/me',
                              headers={'Authorization': 'Bearer fixture-token'} if authenticated else {}).get_json()

    def test_client_first_row_poll_preserves_later_and_other_users_invitations(self):
        self.enqueue(0, 'first')
        self.enqueue(1, 'second')
        self.enqueue(0, 'other', user_id=102)
        first = self.request()
        self.assertEqual(first, {'success': True, 'value': [{
            'sender': 'sender-first', 'type': 'room_inv',
            'shareToken': 'first', 'sendTs': 1000000}]})
        self.assertEqual([(row[0], row[3]) for row in self.queue()], [(100, 'second'), (102, 'other')])
        self.assertEqual(self.request()['value'][0]['shareToken'], 'second')
        self.assertEqual(self.request(), {'success': True, 'value': []})
        self.assertEqual(self.queue()[0][0], 102)

    def test_expired_unknown_and_ordering_keep_exact_expiry_boundary(self):
        boundary = 1000000 - Config.NOTIFICATION_EXPIRE_TIME
        self.enqueue(0, 'expired', timestamp=boundary - 1)
        self.enqueue(1, 'unknown', kind='unknown')
        self.enqueue(2, 'later', timestamp=1000000)
        self.enqueue(3, 'boundary', timestamp=boundary)
        result = self.request()
        self.assertEqual(len(result['value']), 1)
        self.assertEqual(result['value'][0]['shareToken'], 'boundary')
        self.assertEqual([row[3] for row in self.queue()], ['later'])

    def test_model_protocol_error_preserves_entire_claim_for_retry(self):
        self.enqueue(0, 'expired', timestamp=0)
        self.enqueue(1, 'first')
        self.enqueue(2, 'second')
        before = self.queue()
        with patch.object(RoomInviteNotification, 'to_dict', side_effect=InputError('fixture notification model')):
            self.assertFalse(self.request()['success'])
        self.assertEqual(self.queue(), before)
        self.assertEqual(self.request()['value'][0]['shareToken'], 'first')

    def test_response_protocol_error_preserves_queue_and_unauthenticated_poll(self):
        self.enqueue(0, 'first')
        before = self.queue()
        self.assertFalse(self.request(authenticated=False)['success'])
        self.assertEqual(self.queue(), before)
        with patch.object(routes, 'success_return', side_effect=InputError('fixture notification response')):
            self.assertFalse(self.request()['success'])
        self.assertEqual(self.queue(), before)

    def test_concurrent_polls_deliver_each_invitation_once(self):
        self.enqueue(0, 'first')
        self.enqueue(1, 'second')
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request(), range(2)))
        self.assertTrue(all(result['success'] for result in results))
        self.assertTrue(all(len(result['value']) == 1 for result in results))
        self.assertEqual(sorted(result['value'][0]['shareToken'] for result in results), ['first', 'second'])
        self.assertEqual(self.queue(), [])

    def test_real_shared_cache_concurrent_invites_and_polls_use_same_queue_lock(self):
        uri = 'file:notification-fixture-' + uuid.uuid4().hex + '?mode=memory&cache=shared'
        anchor = sqlite3.connect(uri, uri=True)
        self.addCleanup(anchor.close)
        anchor.execute('''CREATE TABLE notification(user_id int, id int, type text,
            content text, sender_user_id int, sender_name text, timestamp int,
            PRIMARY KEY(user_id, id))''')
        anchor.commit()

        class SharedConnect(Connect):
            def __enter__(connection):
                connection.conn = sqlite3.connect(uri, uri=True, timeout=10)
                connection.c = connection.conn.cursor()
                if connection.begin_mode:
                    connection.c.execute('begin ' + connection.begin_mode)
                return connection.c

        def factory(**kwargs):
            if kwargs.pop('in_memory', False):
                return SharedConnect(logger=self.app.logger, **kwargs)
            return Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)

        self.app.register_blueprint(multiplayer_routes.bp)

        def invite():
            with self.app.test_client() as client:
                return client.post('/multiplayer/me/room/ABCDEF/invite', data={'to': '100'},
                                   headers={'Authorization': 'Bearer fixture-token'}).get_json()

        with patch.object(routes, 'Connect', factory), \
                patch.object(multiplayer_routes, 'Connect', factory), \
                patch.object(Config, 'LINKPLAY_HOST', 'fixture'), \
                patch.object(RemoteMultiPlayer, 'select_room', return_value={'share_token': 'fixture-share'}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                invitations = list(pool.map(lambda _: invite(), range(2)))
            self.assertTrue(all(result['success'] for result in invitations))
            self.assertEqual(anchor.execute('SELECT id FROM notification ORDER BY id').fetchall(), [(0,), (1,)])
            with ThreadPoolExecutor(max_workers=2) as pool:
                deliveries = list(pool.map(lambda _: self.request(), range(2)))
            self.assertTrue(all(result['success'] and len(result['value']) == 1 for result in deliveries))
            self.assertTrue(all(result['value'][0]['shareToken'] == 'fixture-share' for result in deliveries))
            self.assertEqual(anchor.execute('SELECT * FROM notification').fetchall(), [])


if __name__ == '__main__':
    unittest.main()

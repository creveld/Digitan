import socket
import sqlite3
import tempfile
import unittest
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.config_manager import Config
from core.constant import Constant
from core.error import ArcError, InputError, Timeout
from core.linkplay import MatchStore, Player, RemoteMultiPlayer, get_song_unlock
from core.sql import Connect
from core.util import aes_gcm_128_encrypt
from linkplay_server.store import Store, TCPRouter
from server import auth as auth_routes, multiplayer as routes


class MultiplayerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'multiplayer.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            for user_id in (100, 101, 102):
                connection.execute('INSERT INTO user(user_id, name, rating_ptt) VALUES (?, ?, 9.0)',
                                   (user_id, 'fixture' + str(user_id)))
                connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, ?)',
                                   ('fixture' + str(user_id), user_id))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        replacements = [(routes, 'Connect', factory), (auth_routes, 'Connect', factory),
                        (Config, 'LINKPLAY_HOST', 'fixture'), (Config, 'LINKPLAY_DISPLAY_HOST', 'fixture'),
                        (Constant, 'LINKPLAY_MATCH_UNLOCK_MIN', [1]),
                        (MatchStore, 'player_queue', {}), (MatchStore, 'room_cache', []),
                        (MatchStore, 'last_get_rooms_timestamp', 0),
                        (MatchStore, 'last_memory_clean_timestamp', 0), (TCPRouter, 'clean_timer', 0)]
        replacements += [(Store, name, {}) for name in ('link_play_data', 'room_id_dict',
                         'room_code_dict', 'player_dict', 'share_token_dict')]
        for owner, name, value in replacements:
            replacement = patch.object(owner, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)

        def data_swap(remote, data):
            remote.data_recv = TCPRouter(data).handle()
            if remote.data_recv['code']:
                raise ArcError('fixture backend error', remote.data_recv['code'], status=400)
            return remote.data_recv

        self.local_data_swap = data_swap
        replacement = patch.object(RemoteMultiPlayer, 'data_swap', data_swap)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.body = {'protocolVersion': 1, 'clientSongMap': {'0': [True] * 5}}

    def request(self, path, user_id=100, body=None, authenticated=True, **kwargs):
        with self.app.test_client() as client:
            response = client.post('/multiplayer/me/' + path,
                json=body if body is not None else self.body,
                headers={'Authorization': 'Bearer fixture' + str(user_id)} if authenticated else {}, **kwargs)
            return response.status_code, response.get_json()

    def assert_room(self, value):
        for field in ('roomId', 'playerId', 'token'):
            self.assertIs(type(value[field]), str)
            self.assertTrue(0 < int(value[field]) < (1 << 64))
        for field in ('roomCode', 'shareToken', 'key', 'endPoint', 'orderedAllowedSongs'):
            self.assertIs(type(value[field]), str)
        self.assertEqual(len(b64decode(value['key'])), 16)
        self.assertEqual(len(b64decode(value['orderedAllowedSongs'])), 1024)
        self.assertIs(type(value['port']), int)
        self.assertEqual(value['shareToken'], Store.room_code_dict[value['roomCode']].share_token)

    def test_room_lifecycle_returns_real_share_token_and_common_chart_intersection(self):
        status, result = self.request('room/create')
        self.assertEqual(status, 200)
        self.assertTrue(result['success'])
        created = result['value']
        self.assert_room(created)
        self.assertNotEqual(created['shareToken'], 'abcde12345')
        status, result = self.request('room/join/' + created['roomCode'], 101,
            {'protocolVersion': 1, 'clientSongMap': {'0': [True, False, True, False, False]}})
        joined = result['value']
        self.assert_room(joined)
        self.assertEqual(joined['shareToken'], created['shareToken'])
        self.assertEqual(b64decode(joined['orderedAllowedSongs'])[0], 5)
        _, updated = self.request('update', 101, {'protocolVersion': 1, 'token': joined['token']})
        self.assertTrue(updated['success'])
        self.assert_room(updated['value'])
        self.assertEqual(updated['value']['token'], joined['token'])
        with self.app.test_client() as client:
            response = client.post('/multiplayer/me/room/status',
                data={'protocolVersion': 1, 'shareToken': created['shareToken']},
                headers={'Authorization': 'Bearer fixture100'})
        self.assertEqual(response.get_json()['value']['roomId'], created['roomCode'])

    def test_legacy_backend_resolves_share_token_through_existing_select_endpoint(self):
        def legacy_data_swap(remote, data):
            result = self.local_data_swap(remote, data)
            if data['endpoint'] in ('create_room', 'join_room', 'update_room'):
                result['data'].pop('share_token')
            return result

        with patch.object(RemoteMultiPlayer, 'data_swap', legacy_data_swap):
            _, result = self.request('room/create')
            created = result['value']
            self.assert_room(created)
            _, result = self.request('room/join/' + created['roomCode'], 101)
            self.assert_room(result['value'])
            _, result = self.request('update', 101, {'token': result['value']['token']})
            self.assert_room(result['value'])

    def test_matchmaking_join_preserves_match_until_status_poll(self):
        for user_id in (100, 101):
            _, result = self.request('matchmaking/join/', user_id)
            self.assertEqual(result, {'success': True, 'value': {'userId': user_id, 'status': 2}})
        self.assertFalse(Store.room_id_dict)
        _, first = self.request('matchmaking/status/')
        _, second = self.request('matchmaking/status/', 101)
        self.assert_room(first['value'])
        self.assert_room(second['value'])
        self.assertEqual(first['value']['roomId'], second['value']['roomId'])
        self.assertNotEqual(first['value']['token'], second['value']['token'])
        self.assertFalse(MatchStore.player_queue)
        _, missing = self.request('matchmaking/status/')
        self.assertEqual(missing, {'success': False, 'error_code': 999})

    def test_pending_poll_and_leave_are_status_only_and_idempotent(self):
        self.request('matchmaking/join/')
        _, result = self.request('matchmaking/status/')
        self.assertEqual(result['value']['status'], 0)
        self.assertNotIn('roomCode', result['value'])
        for _ in range(2):
            _, result = self.request('matchmaking/leave/')
            self.assertTrue(result['success'])
        self.assertFalse(MatchStore.player_queue)

    def test_concurrent_polls_cannot_create_two_rooms_for_same_queue_entry(self):
        self.request('matchmaking/join/')
        self.request('matchmaking/join/', 101)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request('matchmaking/status/')[1], range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(len(Store.room_id_dict), 1)
        self.assertEqual(len(Store.player_dict), 1)

    def test_reserved_partner_cannot_be_assigned_to_second_new_room(self):
        for user_id in (100, 101, 102):
            self.request('matchmaking/join/', user_id)
        _, first = self.request('matchmaking/status/')
        _, waiting = self.request('matchmaking/status/', 102)
        self.assertEqual(waiting['value']['status'], 0)
        _, second = self.request('matchmaking/status/', 101)
        self.assertEqual(first['value']['roomId'], second['value']['roomId'])
        self.assertEqual(len(Store.room_id_dict), 1)

    def test_queue_cleanup_uses_player_values_and_preserves_unexpired_entries(self):
        self.request('matchmaking/join/')
        self.request('matchmaking/join/', 101)
        now = MatchStore.player_queue[101].last_match_timestamp
        MatchStore.player_queue[100].last_match_timestamp = now - Constant.LINKPLAY_MATCH_TIMEOUT - 1
        with patch('core.linkplay.time', return_value=now + Constant.LINKPLAY_MATCH_MEMORY_CLEAN_INTERVAL):
            MatchStore.player_queue[101].last_match_timestamp = now + Constant.LINKPLAY_MATCH_MEMORY_CLEAN_INTERVAL
            MatchStore().memory_clean()
        self.assertEqual(set(MatchStore.player_queue), {101})

    def test_missing_invalid_song_maps_and_tokens_never_create_backend_or_queue_state(self):
        invalid = [None, [], {'0': []}, {'-1': [True] * 5}, {'x': [True] * 5},
                   {'0': [1] * 5}, {'0': [True] * 6}, {'2147483648': [True] * 5},
                   {'9' * 5000: [True] * 5}]
        for value in invalid:
            with self.assertRaises(InputError):
                get_song_unlock(value)
            _, result = self.request('room/create', body={'clientSongMap': value})
            self.assertFalse(result['success'])
        for token in (None, 1, True, '-1', 'bad', str(1 << 64), '１２', '9' * 5000):
            _, result = self.request('update', body={'token': token})
            self.assertFalse(result['success'])
        for protocol in (None, True, '1', 1 << 31):
            _, result = self.request('matchmaking/join/', body={**self.body, 'protocolVersion': protocol})
            self.assertFalse(result['success'])
        for body in ([], 'text'):
            _, result = self.request('room/create', body=body)
            self.assertFalse(result['success'])
        self.assertFalse(Store.room_id_dict)

    def test_room_join_errors_use_http_error_branch_consumed_by_shared_client_reader(self):
        for room_code, expected in (('NONE00', 1202), ('NEWEYE', 1299)):
            status, result = self.request('room/join/' + room_code)
            self.assertEqual(status, 400 if expected == 1202 else 404)
            self.assertEqual(result, {'success': False, 'error_code': expected})
        self.assertFalse(Store.room_id_dict)
        self.assertFalse(MatchStore.player_queue)

    def test_song_mask_layout_and_capacity_boundary_match_five_difficulties(self):
        result = get_song_unlock({'0': [True, False, False, False, True],
                                  '1': [False, True, False, False, False],
                                  '1638': [True] * 5, '1639': [True] * 5})
        self.assertEqual(len(result), 1024)
        self.assertEqual(result[0], 0x51)
        self.assertEqual(result[-1], 0xC0)

    def test_unauthenticated_and_disabled_linkplay_do_not_mutate(self):
        _, result = self.request('room/create', authenticated=False)
        self.assertFalse(result['success'])
        with patch.object(Config, 'LINKPLAY_HOST', ''):
            status, result = self.request('room/create')
            self.assertEqual(status, 404)
            self.assertEqual(result['error_code'], 151)
        self.assertFalse(Store.room_id_dict)


class FragmentedSocket:
    def __init__(self, data, chunk_size=3, failure=None):
        self.data = bytearray(data)
        self.chunk_size = chunk_size
        self.failure = failure
        self.sent = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def connect(self, address):
        pass

    def sendall(self, data):
        self.sent = data

    def recv(self, size):
        if self.failure:
            raise self.failure
        count = min(size, self.chunk_size)
        data = bytes(self.data[:count])
        del self.data[:count]
        return data


class MultiplayerTransportTests(unittest.TestCase):
    def frame(self, plaintext=b'{"code":0,"data":{}}'):
        iv, ciphertext, tag = aes_gcm_128_encrypt(RemoteMultiPlayer.TCP_AES_KEY, plaintext, b'')
        return len(ciphertext).to_bytes(8, 'little') + iv + tag + ciphertext

    def test_partial_tcp_reads_reassemble_complete_encrypted_frame(self):
        for chunk_size in (1, 3, 7):
            sock = FragmentedSocket(self.frame(), chunk_size)
            with patch('core.linkplay.socket.socket', return_value=sock):
                self.assertEqual(RemoteMultiPlayer.tcp(b'fixture'), b'{"code":0,"data":{}}')
            self.assertEqual(sock.sent, b'fixture')

    def test_truncated_oversized_and_timeout_frames_return_protocol_errors(self):
        frame = self.frame()
        for data in (frame[:3], frame[:12], frame[:-1],
                     (Constant.LINKPLAY_TCP_MAX_LENGTH + 1).to_bytes(8, 'little')):
            with patch('core.linkplay.socket.socket', return_value=FragmentedSocket(data)):
                with self.assertRaises(ArcError) as context:
                    RemoteMultiPlayer.tcp(b'fixture')
                self.assertEqual(context.exception.status, 400)
        with patch('core.linkplay.socket.socket',
                   return_value=FragmentedSocket(b'', failure=socket.timeout())):
            with self.assertRaises(Timeout):
                RemoteMultiPlayer.tcp(b'fixture')


if __name__ == '__main__':
    unittest.main()

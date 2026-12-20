import sqlite3
import tempfile
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.rank import RankList
from core.sql import Connect
from server import auth as auth_routes, score as score_routes


class LeaderboardCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'leaderboards.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            columns = connection.execute('PRAGMA table_info(user)').fetchall()
            for rank in range(1, 25):
                user_id = 100 + rank
                fields = {row[1]: 0 if row[2].lower() in ('int', 'real') else '' for row in columns}
                fields.update(user_id=user_id, name=f'fixture-{user_id}', user_code=str(123456000 + user_id),
                              join_date='0', favorite_character=-1, showcase_characters='[-1,-1,-1]')
                connection.execute('INSERT INTO user (' + ','.join(fields) + ') VALUES (' +
                                   ','.join('?' for _ in fields) + ')', list(fields.values()))
                connection.execute('''INSERT INTO best_score VALUES
                    (?, 'fixture-song', 2, ?, 100, 100, 0, 0, 100, 0, ?, 3, 3, 10.5, 0)''',
                                   (user_id, 10000000 - rank, 1700000000 + rank))
                if user_id != 112:
                    connection.execute('INSERT INTO friend VALUES (112, ?)', (user_id,))
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 112)', ('test-token',))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(score_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module in (auth_routes, score_routes):
            replacement = patch.object(module, 'Connect', factory)
            replacement.start()
            self.addCleanup(replacement.stop)

    def get(self, suffix='', authenticated=True, **query):
        headers = {'Authorization': 'Bearer test-token'} if authenticated else {}
        with self.app.test_client() as client:
            return client.get('/score/song' + suffix,
                              query_string={'song_id': 'fixture-song', 'difficulty': 2, **query},
                              headers=headers).get_json()

    def ranks(self, result):
        self.assertTrue(result['success'], result)
        return [row['rank'] for row in result['value']]

    def test_top_slice_keeps_absolute_ranks_and_client_score_types(self):
        result = self.get(start=4, limit=3)
        self.assertEqual(self.ranks(result), [5, 6, 7])
        row = result['value'][0]
        self.assertEqual(row['time_played'], 1700000005000)
        self.assertEqual(row['song_id'], 'fixture-song')
        self.assertIs(type(row['character']), int)
        self.assertIs(type(row['is_skill_sealed']), bool)
        self.assertIs(type(row['is_char_uncapped']), bool)
        self.assertEqual(len(self.get()['value']), 20)
        self.assertEqual(self.get(start=24, limit=3)['value'], [])

    def test_friend_slice_honors_requested_limit_and_offset(self):
        self.assertEqual(self.ranks(self.get('/friend', start=0, limit=5)), [1, 2, 3, 4, 5])
        self.assertEqual(self.ranks(self.get('/friend', start=10, limit=3)), [11, 12, 13])

    def test_personal_start_is_number_of_rows_before_player(self):
        result = self.get('/me', start=4, limit=9)
        self.assertEqual(self.ranks(result), list(range(8, 17)))
        self.assertEqual(result['value'][4]['user_id'], 112)
        result = self.get('/me', start=0, limit=3)
        self.assertEqual(self.ranks(result), [12, 13, 14])
        self.assertEqual(self.ranks(self.get('/me', start=4, limit=1)), [12])

    def test_personal_window_near_end_and_hidden_rank_single_row(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute('UPDATE login SET user_id=124')
            connection.commit()
        self.assertEqual(self.ranks(self.get('/me', start=4, limit=9)), list(range(16, 25)))
        calculate_window = partial(RankList.get_my_rank_parameter, max_global_position=10)
        with patch.object(RankList, 'get_my_rank_parameter', wraps=calculate_window):
            result = self.get('/me', start=4, limit=1)
        self.assertEqual(self.ranks(result), [-1])
        self.assertEqual(result['value'][0]['user_id'], 124)

    def test_invalid_slice_uses_protocol_envelope_and_auth_required(self):
        for suffix in ('', '/me', '/friend'):
            for query in ({'limit': 0}, {'limit': -1}, {'limit': 'bad'},
                          {'start': -1}, {'start': 'bad'}, {'limit': 2147483648}):
                self.assertFalse(self.get(suffix, **query)['success'])
            self.assertFalse(self.get(suffix, authenticated=False)['success'])


if __name__ == '__main__':
    unittest.main()

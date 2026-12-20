import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import PropertyMock, patch

from flask import Flask

from core.config_manager import Config
from core.constant import Constant
from core.download import DownloadList, SongFileCache, SonglistParser
from core.sql import Connect
from server import auth as auth_routes, others as download_routes, score as score_routes


class CourseDownloadCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db_path = str(self.root / 'account.db')
        self.link_path = str(self.root / 'links.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('INSERT INTO user(user_id, stamina, max_stamina_ts) VALUES (100, 12, 0)')
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            connection.execute('INSERT INTO course VALUES (?, ?, ?, 0, NULL, 0, 1)', ('fixture', '', ''))
            for index in range(4):
                connection.execute('INSERT INTO course_chart VALUES (?, ?, ?, 0, ?)',
                                   ('fixture', f'song{index % 2}', index, index))
            connection.commit()
        with closing(sqlite3.connect(self.link_path)) as connection:
            connection.execute('CREATE TABLE download_token ('
                               'user_id INTEGER, song_id TEXT, file_name TEXT, token TEXT, time INTEGER)')
            connection.commit()
        for song in ('song0', 'song1', 'unrelated', 'free'):
            folder = self.root / 'songs' / song
            folder.mkdir(parents=True)
            (folder / 'base.ogg').write_bytes(song.encode())
            (folder / '2.aff').write_bytes(b'fixture-chart')
        self.app = Flask(__name__)
        self.app.register_blueprint(download_routes.bp)
        self.app.register_blueprint(score_routes.bp)

        def factory(in_memory=False, **kwargs):
            return Connect(file_path=self.link_path if in_memory else self.db_path,
                           logger=self.app.logger, **kwargs)

        replacements = [patch.object(module, 'Connect', factory)
                        for module in (auth_routes, download_routes, score_routes)]
        for target, name, value in (
                (Config, 'SQLITE_DATABASE_PATH', self.db_path),
                (Config, 'DOWNLOAD_FORBID_WHEN_NO_ITEM', True),
                (Config, 'SONG_FILE_HASH_PRE_CALCULATE', False),
                (Config, 'WORLD_SONG_FULL_UNLOCK', False),
                (Constant, 'SONG_FILE_FOLDER_PATH', str(self.root / 'songs')),
                (Constant, 'DOWNLOAD_LINK_PREFIX', 'https://private.invalid/songs'),
                (SongFileCache, '_local', threading.local()),
                (SonglistParser, 'has_songlist', True),
                (SonglistParser, 'songs', {}),
                (SonglistParser, 'pack_info', {'paid': {'song0', 'song1', 'unrelated'}}),
                (SonglistParser, 'free_songs', {'free'}),
                (SonglistParser, 'world_songs', set()),
                (SonglistParser, 'additional_file_requirements', {})):
            replacements.append(patch.object(target, name, value))
        replacements.append(patch.object(DownloadList, 'is_limited', new_callable=PropertyMock,
                                         return_value=False))
        for replacement in replacements:
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addCleanup(self.close_file_cache)

    def close_file_cache(self):
        connection = getattr(SongFileCache._local, 'conn', None)
        if connection is not None:
            connection.close()

    def change(self, sql, values=()):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql, values)
            connection.commit()

    def start(self, **params):
        with self.app.test_client() as client:
            response = client.get('/score/token/course', query_string={'course_id': 'fixture', **params},
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(response['success'], response)
        return response['value']['token']

    def download(self, token=None, songs=None, urls=True):
        query = [('url', 'true' if urls else 'false')]
        if token is not None:
            query.append(('token', token))
        query.extend(('sid', song) for song in songs or [])
        with self.app.test_client() as client:
            response = client.get('/serve/download/me/song', query_string=query,
                                  headers={'Authorization': 'Bearer test-token'}).get_json()
        self.assertTrue(response['success'], response)
        return response['value']

    def test_skip_ticket_start_downloads_only_course_and_owned_songs(self):
        self.change('INSERT INTO user_item VALUES (100, ?, ?, 1)', ('core_course_skip_purchase', 'core'))
        token = self.start(use_course_skip_purchase='true')
        result = self.download(token, ['song0', 'song1', 'unrelated', 'free'])
        self.assertEqual(set(result), {'song0', 'song1', 'free'})
        for song, row in result.items():
            self.assertEqual(len(row['audio']['checksum']), 32)
            self.assertIn(f'/{song}/base.ogg?t=', row['audio']['url'])
        with closing(sqlite3.connect(self.link_path)) as connection:
            self.assertEqual({row[0] for row in connection.execute('SELECT song_id FROM download_token')},
                             {'song0', 'song1', 'free'})
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT stamina FROM user').fetchone(), (12,))
            self.assertEqual(connection.execute('SELECT amount FROM user_item').fetchone(), (0,))

    def test_no_token_empty_token_and_unknown_token_keep_ordinary_filter(self):
        for token in (None, '', 'unknown', "' OR 1=1 --"):
            with self.subTest(token=token):
                self.assertEqual(set(self.download(token)), {'free'})

    def test_foreign_world_and_terminal_course_tokens_do_not_grant(self):
        token = self.start()
        for sql in ('UPDATE songplay_token SET user_id=200',
                    "UPDATE songplay_token SET user_id=100, course_id='', course_state=-1",
                    "UPDATE songplay_token SET course_id='fixture', course_state=4",
                    'UPDATE songplay_token SET course_state=5'):
            with self.subTest(sql=sql):
                self.change(sql)
                self.assertEqual(set(self.download(token)), {'free'})

    def test_rotated_token_loses_grant_new_token_keeps_course_scope(self):
        old = self.start()
        current = self.start(previous_token=old)
        self.assertEqual(set(self.download(old)), {'free'})
        self.assertEqual(set(self.download(current)), {'song0', 'song1', 'free'})

    def test_removed_catalog_or_chart_cannot_grant_stale_song(self):
        token = self.start()
        self.change("DELETE FROM course_chart WHERE song_id='song1'")
        self.assertEqual(set(self.download(token)), {'song0', 'free'})
        self.change('DELETE FROM course')
        self.assertEqual(set(self.download(token)), {'free'})

    def test_metadata_all_song_query_respects_course_scope_without_links(self):
        token = self.start()
        result = self.download(token, urls=False)
        self.assertEqual(set(result), {'song0', 'song1', 'free'})
        self.assertTrue(all('url' not in row['audio'] for row in result.values()))
        with closing(sqlite3.connect(self.link_path)) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM download_token').fetchone(), (0,))


if __name__ == '__main__':
    unittest.main()

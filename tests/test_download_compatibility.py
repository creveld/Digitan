import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

from flask import Flask

from core.bundle import BundleParser, ContentBundle
from core.config_manager import Config
from core.constant import Constant
from core.download import DownloadList, SongFileCache, SonglistParser, UserDownload
from core.util import get_file_md5
from core.error import InputError
from core.sql import Connect
from server import others as other_routes


class DownloadCompatibilityTests(unittest.TestCase):
    def setUp(self):
        for name, value in (('songs', {}), ('additional_file_requirements', {}),
                            ('pack_info', {}), ('free_songs', set()), ('world_songs', set()),
                            ('has_songlist', False)):
            replacement = patch.object(SonglistParser, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.songlist = Path(directory.name) / 'songlist'

    def load(self, additional):
        self.songlist.write_text(json.dumps({'songs': [{'id': 'fixture', 'remote_dl': True,
            'difficulties': [{'ratingClass': 2}], 'additional_files': additional}]}), encoding='utf-8')
        return SonglistParser(str(self.songlist))

    def catalog(self, urls):
        downloads = DownloadList(None, SimpleNamespace(user_id=100))
        downloads.url_flag = urls
        with patch.object(DownloadList, 'get_one_song_file_names', return_value=[
                'base.ogg', '2.aff', 'video_720.mp4', 'video_1080.mp4', 'video_audio.ogg']), \
             patch.object(UserDownload, 'hash', new_callable=PropertyMock, return_value='fixture-md5'), \
             patch.object(UserDownload, 'url', new_callable=PropertyMock, return_value='https://private.invalid/file'):
            downloads.add_one_song('fixture')
        return downloads.urls['fixture']

    def test_requirements_survive_metadata_and_url_responses(self):
        self.load([{'file_name': 'video_720.mp4', 'requirement': 'low_res'},
                   {'file_name': 'video_1080.mp4', 'requirement': 'hi_res'},
                   {'file_name': 'video_audio.ogg', 'requirement': 'required'}])
        for urls in (False, True):
            catalog = self.catalog(urls)
            self.assertEqual([row['requirement'] for row in catalog['additional_files']],
                             ['low_res', 'hi_res', 'required'])
            for row in [catalog['audio'], catalog['chart']['2'], *catalog['additional_files']]:
                self.assertEqual(row['checksum'], 'fixture-md5')
                self.assertEqual('url' in row, urls)

    def test_reloaded_song_does_not_keep_removed_or_invalid_requirements(self):
        self.load([{'file_name': 'video_720.mp4', 'requirement': 'low_res'}])
        self.load([{'file_name': 'video_720.mp4'},
                   {'file_name': 'video_1080.mp4', 'requirement': {'unexpected': True}}])
        self.assertTrue(all('requirement' not in row for row in self.catalog(False)['additional_files']))

    def test_string_additional_file_matches_native_catalog_form(self):
        self.load(['video.mp4'])
        self.assertTrue(SonglistParser.is_available_file(
            'fixture', 'video.mp4'))
        self.assertEqual(
            SonglistParser.additional_file_requirements['fixture'], {})

    def test_difficulty_world_unlock_uses_existing_item_id_layout(self):
        self.songlist.write_text(json.dumps({'songs': [{
            'id': 'fixture', 'set': 'paid', 'purchase': 'paid',
            'difficulties': [
                {'ratingClass': 2, 'world_unlock': True},
                {'ratingClass': 3, 'world_unlock': True},
            ],
        }]}), encoding='utf-8')
        SonglistParser(str(self.songlist))
        self.assertEqual(
            SonglistParser.world_songs, {'fixture', 'fixture3'})

    def test_loaded_catalog_enables_shared_download_ownership_filter(self):
        self.songlist.write_text(json.dumps({'songs': [
            {'id': 'owned', 'set': 'paid', 'purchase': 'paid', 'remote_dl': True, 'difficulties': []},
            {'id': 'locked', 'set': 'other', 'purchase': 'other', 'remote_dl': True, 'difficulties': []},
        ]}), encoding='utf-8')
        parser = SonglistParser(str(self.songlist))
        self.assertTrue(SonglistParser.has_songlist)
        self.assertNotIn('has_songlist', vars(parser))
        user = SimpleNamespace(packs=['paid'], singles=[], world_songs=[])
        for selection in (['owned', 'locked'], None):
            with self.subTest(selection=selection), \
                 patch.object(Config, 'DOWNLOAD_FORBID_WHEN_NO_ITEM', True), \
                 patch.object(DownloadList, 'get_all_song_ids', return_value=['owned', 'locked']), \
                 patch('core.download.os.path.isdir', return_value=True), \
                 patch.object(DownloadList, 'add_one_song') as advertise:
                DownloadList(None, user).add_songs(selection)
                self.assertEqual(advertise.call_args_list, [unittest.mock.call('owned')])


class DownloadFileRaceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.sequence = 0
        for target, name, value in (
                (Config, 'SQLITE_DATABASE_PATH', str(self.root / 'account.db')),
                (Config, 'DOWNLOAD_FORBID_WHEN_NO_ITEM', False),
                (Config, 'SONG_FILE_HASH_PRE_CALCULATE', False),
                (Constant, 'SONG_FILE_FOLDER_PATH', str(self.root / 'songs')),
                (Constant, 'DOWNLOAD_LINK_PREFIX', 'https://private.invalid/songs'),
                (SongFileCache, '_local', threading.local()),
                (SonglistParser, 'songs', {}),
                (SonglistParser, 'additional_file_requirements', {})):
            replacement = patch.object(target, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addCleanup(self.close_file_cache)
        self.tokens = sqlite3.connect(':memory:')
        self.addCleanup(self.tokens.close)
        self.tokens.execute('CREATE TABLE download_token ('
                            'user_id INTEGER, song_id TEXT, file_name TEXT, token TEXT, time INTEGER)')

    def close_file_cache(self):
        connection = getattr(SongFileCache._local, 'conn', None)
        if connection is not None:
            connection.close()

    def song(self, names):
        self.sequence += 1
        song_id = f'fixture{self.sequence}'
        directory = self.root / 'songs' / song_id
        directory.mkdir(parents=True)
        for name in names:
            (directory / name).write_bytes(name.encode())
        return song_id, directory

    def download(self, song_id, urls):
        result = DownloadList(self.tokens, SimpleNamespace(user_id=100))
        result.url_flag = urls
        result.add_songs([song_id])
        return result

    def assert_files(self, result, song_id, directory, expected, urls):
        self.assertEqual({row.file_name for row in result.downloads}, set(expected))
        serialized = result.urls[song_id]
        file_rows = []
        if 'audio' in serialized:
            if 'checksum' in serialized['audio']:
                file_rows.append(('base.ogg', serialized['audio']))
            if '3' in serialized['audio']:
                file_rows.append(('3.ogg', serialized['audio']['3']))
        file_rows.extend((f'{difficulty}.aff', row) for difficulty, row in serialized.get('chart', {}).items())
        file_rows.extend((row['file_name'], row) for row in serialized.get('additional_files', []))
        self.assertEqual({name for name, row in file_rows}, set(expected))
        for name, row in file_rows:
            self.assertEqual(row['checksum'], get_file_md5(str(directory / name)))
            self.assertEqual('url' in row, urls)
            if urls:
                self.assertTrue(row['url'].startswith(f'https://private.invalid/songs/{song_id}/{name}?t='))
        issued = self.tokens.execute('SELECT file_name, token FROM download_token WHERE song_id=?',
                                     (song_id,)).fetchall()
        self.assertEqual({name for name, token in issued}, set(expected) if urls else set())
        self.assertTrue(all(isinstance(token, str) and token for name, token in issued))

    def test_file_removed_after_scan_is_not_advertised_or_tokenized(self):
        names = {'base.ogg', '3.ogg', '2.aff', 'video.mp4'}
        original = DownloadList.get_one_song_file_names
        for urls in (False, True):
            for removed in sorted(names):
                with self.subTest(urls=urls, removed=removed):
                    song_id, directory = self.song(names)

                    def scan_then_remove(current_song_id):
                        listed = original(current_song_id)
                        (directory / removed).unlink()
                        return listed

                    with patch.object(DownloadList, 'get_one_song_file_names', side_effect=scan_then_remove):
                        result = self.download(song_id, urls)
                    self.assert_files(result, song_id, directory, names - {removed}, urls)

    def test_file_removed_during_hash_is_not_advertised_or_tokenized(self):
        for urls in (False, True):
            with self.subTest(urls=urls):
                song_id, directory = self.song({'base.ogg', '2.aff'})

                def hash_then_remove(path):
                    if Path(path).name == 'base.ogg':
                        Path(path).unlink()
                    return get_file_md5(path)

                with patch('core.download.get_file_md5', side_effect=hash_then_remove):
                    result = self.download(song_id, urls)
                self.assert_files(result, song_id, directory, {'2.aff'}, urls)

    def test_local_song_with_beyond_audio_override_needs_no_remote_base_audio(self):
        for urls in (False, True):
            with self.subTest(urls=urls):
                song_id, directory = self.song({'base.ogg', '3.ogg', '3.aff'})
                SonglistParser.songs.update(SonglistParser.__new__(SonglistParser).parse_one({
                    'id': song_id, 'remote_dl': False,
                    'difficulties': [{'ratingClass': 3, 'audioOverride': True}]}))
                result = self.download(song_id, urls)
                self.assertNotIn('url', result.urls[song_id]['audio'])
                self.assertNotIn('checksum', result.urls[song_id]['audio'])
                self.assert_files(result, song_id, directory, {'3.aff', '3.ogg'}, urls)


class ContentBundleCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.folder = self.root / 'bundles'
        self.folder.mkdir()
        self.db = self.root / 'tokens.db'
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute('CREATE TABLE bundle_download_token ('
                               'token TEXT PRIMARY KEY, file_path TEXT, time REAL, device_id TEXT)')
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(other_routes.bp)
        class FixtureConnect(Connect):
            def __exit__(self, exc_type, exc_val, exc_tb):
                self.c.close()
                return super().__exit__(exc_type, exc_val, exc_tb)
        factory = lambda **kwargs: FixtureConnect(file_path=str(self.db), logger=self.app.logger)
        for target, name, value in (
                (BundleParser, 'bundles', {}), (BundleParser, 'max_bundle_version', {}),
                (BundleParser, 'next_versions', {}), (BundleParser, 'version_tuple_bundles', {}),
                (Constant, 'CONTENT_BUNDLE_FOLDER_PATH', str(self.folder)),
                (Constant, 'BUNDLE_DOWNLOAD_LINK_PREFIX', 'https://private.invalid/bundles'),
                (Config, 'BUNDLE_STRICT_MODE', False), (other_routes, 'Connect', factory)):
            replacement = patch.object(target, name, value)
            replacement.start()
            self.addCleanup(replacement.stop)
        BundleParser.get_bundles.cache_clear()
        self.addCleanup(BundleParser.get_bundles.cache_clear)

    def bundle(self, stem, app, version, previous='0.0.0', parts=1):
        metadata = {'versionNumber': version, 'previousVersionNumber': previous,
                    'applicationVersionNumber': app, 'uuid': stem, 'totalPartitions': parts}
        (self.folder / f'{stem}.json').write_text(json.dumps(metadata), encoding='utf-8')
        for index in range(parts):
            name = f'{stem}.cb' if parts == 1 else f'{stem}_{index}.cb'
            (self.folder / name).write_bytes(f'synthetic part {stem}:{index}'.encode())

    def request(self, app, bundle='0.0.0', device='device'):
        with self.app.test_client() as client:
            result = client.get('/game/content_bundle', headers={
                'AppVersion': app, 'ContentBundle': bundle, 'DeviceId': device})
            self.assertIsNotNone(result.get_json())
            return result.status_code, result.get_json()

    def tokens(self):
        with closing(sqlite3.connect(self.db)) as connection:
            return {row[0]: row[1:] for row in connection.execute(
                'SELECT token, file_path, device_id, time FROM bundle_download_token')}

    def assert_response_files(self, value, app, expected, device):
        self.assertEqual([row['appVersion'] for row in value['orderedResults']], [app] * len(expected))
        tokens = self.tokens()
        paths = []
        for row in value['orderedResults']:
            self.assertIs(type(row['jsonSize']), int)
            token = row['jsonUrl'].rsplit('/', 1)[-1]
            path, owner, _ = tokens[token]
            self.assertEqual(owner, device)
            self.assertEqual(row['jsonSize'], (self.folder / path).stat().st_size)
            paths.append(path)
            for part in row['bundleParts']:
                token = part['bundleUrl'].rsplit('/', 1)[-1]
                part_path, owner, _ = tokens[token]
                self.assertEqual(owner, device)
                self.assertEqual(part['bundleSize'], (self.folder / part_path).stat().st_size)
        self.assertEqual(paths, expected)

    def test_bundle_paths_keep_app_versions_separate_with_same_release_numbers(self):
        for app, prefix in (('6.0.0', 'a'), ('7.0.0', 'b')):
            self.bundle(prefix + '1', app, '1.0.0')
            self.bundle(prefix + '2', app, '2.0.0', '1.0.0')
        BundleParser().re_init()
        for app, prefix in (('6.0.0', 'a'), ('7.0.0', 'b')):
            with self.subTest(app=app):
                status, response = self.request(app, device=prefix)
                self.assertEqual(status, 200)
                self.assertTrue(response['success'])
                self.assert_response_files(response['value'], app, [prefix + '1.json', prefix + '2.json'], prefix)

    def test_bundle_path_cannot_bridge_through_another_app_release(self):
        self.bundle('a2', '6.0.0', '2.0.0', '1.0.0')
        self.bundle('b1', '7.0.0', '1.0.0')
        BundleParser().re_init()
        status, response = self.request('6.0.0')
        self.assertEqual(status, 404)
        self.assertFalse(response['success'])
        self.assertEqual(self.tokens(), {})

    def test_bundle_strict_mode_and_current_version_preserve_wire_metadata(self):
        self.bundle('a1', '6.0.0', '1.0.0', parts=2)
        self.bundle('b1', '7.0.0', '1.0.0')
        BundleParser().re_init()
        with patch.object(Config, 'BUNDLE_STRICT_MODE', True):
            BundleParser.get_bundles.cache_clear()
            _, response = self.request('6.0.0')
            self.assert_response_files(response['value'], '6.0.0', ['a1.json'], 'device')
            self.assertEqual(len(response['value']['orderedResults'][0]['bundleParts']), 2)
            before = self.tokens()
            _, current = self.request('6.0.0', '1.0.0')
            self.assertEqual(current['value'], {'orderedResults': []})
            self.assertEqual(self.tokens(), before)

    def test_bundle_download_does_not_put_request_urls_in_cached_catalog(self):
        self.bundle('a1', '6.0.0', '1.0.0', parts=2)
        BundleParser().re_init()
        catalog = BundleParser.bundles['6.0.0'][0]
        _, first = self.request('6.0.0', device='first')
        _, second = self.request('6.0.0', device='second')
        self.assert_response_files(first['value'], '6.0.0', ['a1.json'], 'first')
        self.assert_response_files(second['value'], '6.0.0', ['a1.json'], 'second')
        self.assertNotEqual(first['value'], second['value'])
        self.assertIsNone(catalog.json_url)
        self.assertTrue(all(part.url is None for part in catalog.bundle_parts))

    def test_bundle_concurrent_responses_use_each_request_devices_tokens(self):
        self.bundle('a1', '6.0.0', '1.0.0', parts=2)
        BundleParser().re_init()
        barrier = threading.Barrier(2)
        serialize = ContentBundle.to_dict
        def overlap(bundle):
            barrier.wait(timeout=5)
            return serialize(bundle)
        with patch.object(ContentBundle, 'to_dict', overlap), ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda device: self.request('6.0.0', device=device), ('first', 'second')))
        for device, (status, response) in zip(('first', 'second'), responses):
            with self.subTest(device=device):
                self.assertEqual(status, 200)
                self.assertTrue(response['success'])
                self.assert_response_files(response['value'], '6.0.0', ['a1.json'], device)

    def test_bundle_protocol_failure_rolls_back_tokens_and_expiry_cleanup(self):
        self.bundle('a1', '6.0.0', '1.0.0')
        BundleParser().re_init()
        with closing(sqlite3.connect(self.db)) as connection:
            connection.execute('INSERT INTO bundle_download_token VALUES (?, ?, ?, ?)',
                               ('expired', 'old.json', 0, 'old-device'))
            connection.commit()
        before = self.tokens()
        with patch.object(other_routes, 'success_return', side_effect=InputError('fixture bundle response')):
            _, failed = self.request('6.0.0')
        self.assertFalse(failed['success'])
        self.assertEqual(self.tokens(), before)
        _, retry = self.request('6.0.0')
        self.assertTrue(retry['success'])
        self.assert_response_files(retry['value'], '6.0.0', ['a1.json'], 'device')


if __name__ == '__main__':
    unittest.main()

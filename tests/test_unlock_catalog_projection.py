import copy
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.config_manager import Config
from core.error import InputError
from core.save import SaveData


class UnlockCatalogProjectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.catalog = Path(temporary.name) / 'unlocks'
        self.connection = sqlite3.connect(':memory:')
        self.connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
        self.addCleanup(self.connection.close)
        self.cursor = self.connection.cursor()
        self.user = SimpleNamespace(user_id=100)
        self.write_catalog([{'songId': 'fixture_chart', 'ratingClass': 2, 'conditions': [
            {'type': 0, 'credit': 120},
            {'type': 4, 'conditions': [
                {'type': 3, 'song_id': 'fixture_required', 'song_difficulty': 1,
                 'grade': 2, 'times': 17},
                {'type': 102, 'name': 'fixture_stage'},
                {'type': 109, 'index': 0},
            ]},
        ]}])
        for replacement in (patch.object(Config, 'SAVE_FULL_UNLOCK', True),
                            patch.object(Config, 'SAVE_UNLOCK_CATALOG_PATH', str(self.catalog), create=True)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def write_catalog(self, rows):
        self.catalog.write_text(json.dumps({'unlocks': rows}), encoding='utf-8')

    def test_fresh_download_uses_asset_counts_and_never_fabricates_scores_or_stages(self):
        before = '\n'.join(self.connection.iterdump())
        save = SaveData(self.cursor)
        self.assertFalse(save.select_all(self.user))
        values = {row['unlock_key']: row['complete'] for row in save.unlocklist_data}
        self.assertEqual(values.get('fixture_chart|2|0'), 1)
        self.assertEqual(values.get('fixture_chart|2|3|fixture_required|1'), 17)
        self.assertFalse(any('fixture_stage' in key or key.startswith('fixture_chart|2|109') for key in values))
        self.assertEqual(save.scores_data, [])
        self.assertEqual(save.clearlamps_data, [])
        self.assertEqual(save.clearedsongs_data, [])
        self.assertEqual('\n'.join(self.connection.iterdump()), before)

    def test_existing_progress_metadata_and_repeated_projection_survive(self):
        stored = SaveData(self.cursor)
        stored.unlocklist_data = [
            {'unlock_key': 'fixture_chart|2|3|fixture_required|1', 'complete': 4},
            {'unlock_key': 'fixture_chart|2|3|fixture_required|1', 'complete': 25, 'extra': 'keep'},
            {'unlock_key': 'fixture_stage_challenge|0|102', 'complete': 0},
        ]
        stored.update_all(self.user)
        projected = SaveData(self.cursor)
        projected.select_all(self.user)
        rows = [row for row in projected.unlocklist_data if row['unlock_key'] == 'fixture_chart|2|3|fixture_required|1']
        self.assertEqual(rows, [{'unlock_key': 'fixture_chart|2|3|fixture_required|1', 'complete': 25, 'extra': 'keep'}])
        first = copy.deepcopy(projected.unlocklist_data)
        self.assertIn({'unlock_key': 'fixture_chart|2|0', 'complete': 1}, first)
        self.assertIn({'unlock_key': 'fixture_stage_challenge|0|102', 'complete': 0}, first)
        projected.update_all(self.user)
        projected.select_all(self.user)
        self.assertEqual(projected.unlocklist_data, first)

    def test_duplicate_key_targets_take_greatest_asset_requirement(self):
        condition = {'type': 3, 'song_id': 'same', 'song_difficulty': 4, 'grade': 1, 'times': 7}
        self.write_catalog([{'songId': 'chart', 'ratingClass': 4, 'conditions': [condition, dict(condition, times=23)]}])
        save = SaveData(self.cursor)
        save.select_all(self.user)
        rows = [row for row in save.unlocklist_data if row['unlock_key'] == 'chart|4|3|same|4']
        self.assertEqual(rows, [{'unlock_key': 'chart|4|3|same|4', 'complete': 23}])

    def test_disabled_projection_and_newer_save_do_not_read_catalog(self):
        self.catalog.unlink()
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            save = SaveData(self.cursor)
            self.assertFalse(save.select_all(self.user))
            self.assertEqual(save.unlocklist_data, [])
        save.version_data = 2
        save.update_all(self.user)
        newer = SaveData(self.cursor)
        newer.select_all(self.user)
        self.assertEqual(newer.version_data, 2)
        self.assertEqual(newer.unlocklist_data, [])

    def test_changed_catalog_is_used_on_next_download(self):
        first = SaveData(self.cursor)
        first.select_all(self.user)
        self.write_catalog([{'songId': 'replacement', 'ratingClass': 0, 'conditions': [{'type': 0, 'credit': 1}]}])
        second = SaveData(self.cursor)
        second.select_all(self.user)
        values = {row['unlock_key']: row['complete'] for row in second.unlocklist_data}
        self.assertIn('replacement|0|0', values)
        self.assertNotIn('fixture_chart|2|0', values)

    def test_empty_override_discovers_unlocks_beside_songlist(self):
        songlist = self.catalog.with_name('songlist')
        with patch.object(Config, 'SAVE_UNLOCK_CATALOG_PATH', ''), \
                patch.object(Config, 'SONGLIST_FILE_PATH', str(songlist)):
            save = SaveData(self.cursor)
            save.select_all(self.user)
        values = {row['unlock_key']: row['complete'] for row in save.unlocklist_data}
        self.assertEqual(values['fixture_chart|2|0'], 1)
        self.assertEqual(
            values['fixture_chart|2|3|fixture_required|1'], 17)

    def test_malformed_configured_catalog_rejects_without_database_writes(self):
        bad = [
            {'unlocks': [{'songId': 'chart', 'ratingClass': True, 'conditions': []}]},
            {'unlocks': [{'songId': 'chart|injected', 'ratingClass': 0, 'conditions': []}]},
            {'unlocks': [{'songId': 'chart', 'ratingClass': 5, 'conditions': []}]},
            {'unlocks': [{'songId': 'chart', 'ratingClass': 0, 'conditions': [{'type': 3, 'times': 3}]}]},
            {'unlocks': [{'songId': 'chart', 'ratingClass': 0, 'conditions': [{'type': 0, 'credit': True}]}]},
            {'unlocks': [{'songId': 'chart', 'ratingClass': 0, 'conditions': [{'type': 4, 'conditions': {}}]}]},
            {'unlocks': 'invalid'},
        ]
        before = '\n'.join(self.connection.iterdump())
        for document in bad:
            with self.subTest(document=document):
                self.catalog.write_text(json.dumps(document), encoding='utf-8')
                with self.assertRaises(InputError):
                    SaveData(self.cursor).select_all(self.user)
                self.assertEqual('\n'.join(self.connection.iterdump()), before)


if __name__ == '__main__':
    unittest.main()

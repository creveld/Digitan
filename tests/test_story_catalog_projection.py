import copy
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.character import UserCharacterList
from core.config_manager import Config
from core.error import InputError
from core.save import SaveData
from tools.import_story_catalog import extract


class StoryCatalogProjectionTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
        self.addCleanup(self.connection.close)
        self.cursor = self.connection.cursor()
        self.user = SimpleNamespace(user_id=100)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.catalog = self.root / 'story.json'
        self.catalog.write_bytes(Path('database/init/story.json').read_bytes())
        for replacement in (patch.object(Config, 'SAVE_FULL_UNLOCK', True),
                            patch.object(Config, 'SAVE_UNLOCK_CATALOG_PATH', ''),
                            patch.object(Config, 'SAVE_STORY_CATALOG_PATH', str(self.catalog))):
            replacement.start()
            self.addCleanup(replacement.stop)

    def project(self):
        save = SaveData(self.cursor)
        save.select_all(self.user)
        return save

    def test_fresh_catalog_projects_legacy_ids_without_scores_or_event_sentinels(self):
        before = '\n'.join(self.connection.iterdump())
        save = self.project()
        keys = {(row['ma'], row['mi']) for row in save.story_data}
        self.assertEqual(len(keys), 194)
        self.assertEqual(len(save.story_data), 194)
        for key in ((0, 1), (1, 1), (3, 13), (100, 5), (101, 8), (103, 2), (24, 9)):
            self.assertIn(key, keys)
        self.assertNotIn((100, 1), keys)
        self.assertNotIn((24, 10), keys)
        self.assertTrue(all(row['c'] is True and row['r'] is True for row in save.story_data))
        self.assertEqual(save.scores_data, [])
        self.assertEqual(save.clearlamps_data, [])
        self.assertEqual(save.clearedsongs_data, [])
        self.assertEqual('\n'.join(self.connection.iterdump()), before)

    def test_uploaded_metadata_unknown_ids_and_completed_sentinels_round_trip(self):
        stored = SaveData(self.cursor)
        stored.story_data = [
            {'ma': 24, 'mi': 9, 'c': False, 'r': False, 'metadata': {'keep': 1}},
            {'ma': 777, 'mi': 999, 'c': True, 'r': False, 'future': True},
            {'ma': 100, 'mi': 1, 'c': True, 'r': True, 'seen': True},
            {'ma': 24, 'mi': 10, 'c': True, 'r': True},
        ]
        stored.unlocklist_data = [{'unlock_key': 'future_challenge|4|102', 'complete': 0}]
        stored.update_all(self.user)
        before = '\n'.join(self.connection.iterdump())
        first = self.project()
        self.assertEqual(first.story_data[0], {**stored.story_data[0], 'c': True, 'r': True})
        self.assertEqual(first.story_data[1], {**stored.story_data[1], 'r': True})
        self.assertEqual(first.story_data[2:4], stored.story_data[2:4])
        self.assertEqual(len(first.story_data), 197)
        self.assertEqual('\n'.join(self.connection.iterdump()), before)
        self.assertIn({'unlock_key': 'future_challenge|4|102', 'complete': 0}, first.unlocklist_data)
        expected = copy.deepcopy(first.story_data)
        first.update_all(self.user)
        self.assertEqual(self.project().story_data, expected)

    def test_owned_partner98_unread_recovery_survives_catalog_projection(self):
        self.cursor.execute('INSERT INTO character(character_id) VALUES (98)')
        self.cursor.execute('INSERT INTO user_char(user_id, character_id) VALUES (100, 98)')
        stored = SaveData(self.cursor)
        stored.story_data = [{'ma': 24, 'mi': 10, 'c': False, 'r': False, 'extra': 'keep'}]
        stored.update_all(self.user)
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project()
        self.assertEqual(result.story_data[0], {'ma': 24, 'mi': 10, 'c': True, 'r': False, 'extra': 'keep'})
        self.assertEqual(sum((row['ma'], row['mi']) == (24, 10) for row in result.story_data), 1)
        self.assertEqual(len(result.story_data), 195)

    def test_disabled_newer_and_empty_catalog_modes_preserve_existing_policy(self):
        self.catalog.unlink()
        with patch.object(Config, 'SAVE_FULL_UNLOCK', False):
            self.assertEqual(self.project().story_data, [])
        newer = SaveData(self.cursor)
        newer.version_data = 2
        newer.select_all(self.user)
        self.assertEqual(newer.story_data, [])
        with patch.object(Config, 'SAVE_STORY_CATALOG_PATH', ''):
            self.assertEqual(len(self.project().story_data), 15)

    def test_invalid_catalog_rejects_without_database_changes(self):
        before = '\n'.join(self.connection.iterdump())
        invalid = [None, {}, {'schema': True, 'entries': []},
                   {'schema': 1, 'entries': [{'ma': True, 'mi': 1}]},
                   {'schema': 1, 'entries': [{'ma': 1, 'mi': 1 << 31}]},
                   {'schema': 1, 'entries': [{'ma': -1, 'mi': 1}]}]
        for value in invalid:
            with self.subTest(value=value):
                self.catalog.write_text(json.dumps(value), encoding='utf-8')
                with self.assertRaises(InputError):
                    self.project()
                self.assertEqual('\n'.join(self.connection.iterdump()), before)
        self.catalog.unlink()
        with self.assertRaises(InputError):
            self.project()

    def test_catalog_replacement_with_same_timestamp_and_duplicate_ids(self):
        self.catalog.write_text(json.dumps({'schema': 1, 'entries': [{'ma': 900, 'mi': 1}]}, indent=2))
        original_stat = self.catalog.stat()
        self.assertIn({'ma': 900, 'mi': 1, 'c': True, 'r': True}, self.project().story_data)
        self.catalog.write_text(json.dumps({'schema': 1, 'entries': [{'ma': 900, 'mi': 2}]}, indent=2))
        os.utime(self.catalog, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        result = self.project()
        self.assertIn({'ma': 900, 'mi': 2, 'c': True, 'r': True}, result.story_data)
        self.assertNotIn({'ma': 900, 'mi': 1, 'c': True, 'r': True}, result.story_data)
        self.catalog.write_text(json.dumps({'schema': 1, 'entries': [{'ma': 900, 'mi': 2}] * 2}))
        self.assertEqual(sum(row['ma'] == 900 for row in self.project().story_data), 1)

    def test_asset_import_binds_aliases_to_legacy_ids_and_checks_all_nodes(self):
        root = self.root / 'AppData'
        story = root / 'app-data/story'
        (story / 'main').mkdir(parents=True)
        (story / 'side').mkdir()
        ordering = root / 'app-data/story2/ordering'
        ordering.parent.mkdir()
        paths = [{'storyType': 5, 'main': 24, 'act': 4},
                 {'storyType': 3, 'main': 18, 'act': 3}]
        (story / 'paths').write_text(json.dumps({'paths': paths}))
        (story / 'main/entries_24').write_text(json.dumps({'entries': [
            {'minor': 9, 'storyType': 'nvl', 'alternatePrefix': 'C'}]}))
        (story / 'side/entries_18').write_text(json.dumps({'entries': [
            {'minor': 8, 'storyType': 'nvl', 'alternateSuffix': 'A'}]}))
        group = {'act': 4, 'paths': [{'path': 999, 'type': 'main', 'nodes': ['C-9', '18-A']}]}
        ordering.write_text(json.dumps({'ordering': [group]}))
        catalog, evidence = extract(root)
        self.assertEqual(catalog['entries'], [{'ma': 24, 'mi': 9}, {'ma': 18, 'mi': 8}])
        self.assertEqual(evidence['groups'][0]['path'], 999)
        self.assertEqual(evidence['groups'][0]['bindings'][0], {'node': 'C-9', 'ma': 24, 'mi': 9})
        group['paths'][0]['nodes'].append('missing')
        ordering.write_text(json.dumps({'ordering': [group]}))
        with self.assertRaisesRegex(ValueError, 'Unresolved Story2 node'):
            extract(root)


if __name__ == '__main__':
    unittest.main()

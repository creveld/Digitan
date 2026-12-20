import copy
import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.config_manager import Config
from core.character import UserCharacterList
from core.save import SaveData


class InsightCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.connection.executescript(Path('database/init/tables.sql').read_text())
        self.addCleanup(self.connection.close)
        self.cursor = self.connection.cursor()
        self.user = SimpleNamespace(user_id=100)
        self.song_codes = {
            'balor': 1,
            'dreadarea': 2,
            'un': 3,
            'rivenpilgrim': 4,
            'cataclysmcry': 5,
            'arghena': 6,
        }

    def project(self, rows, enabled=True):
        save = SaveData(self.cursor)
        save.unlocklist_data = copy.deepcopy(rows)
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', enabled):
            result = SaveData(self.cursor)
            result.select_all(self.user)
        return result

    def assert_client_chain(self, rows, difficulty):
        cloud = {row['unlock_key']: row['complete'] for row in rows}
        songs = {code: song for song, code in self.song_codes.items()}
        resolved = {
            slot: songs.get(cloud.get(
                f'deinosphaineinChallenge{slot}_challenge|{difficulty}|102'), '')
            for slot in range(1, 7)
        }
        self.assertEqual(sum(bool(song) for song in resolved.values()), 6)
        self.assertEqual(len(set(resolved.values())), 6)

    def test_fresh_cloud_chain_passes_both_client_checks_and_round_trips(self):
        result = self.project([])
        for difficulty in range(4):
            self.assert_client_chain(result.unlocklist_data, difficulty)
        first = copy.deepcopy(result.unlocklist_data)
        result.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            result.select_all(self.user)
        self.assertEqual(result.unlocklist_data, first)

    def test_partial_chain_keeps_assignments_metadata_scores_and_repairs_duplicates(self):
        rows = [
            {'unlock_key': 'deinosphaineinChallenge1_challenge|3|102', 'complete': 5, 'custom': 'keep'},
            {'unlock_key': 'deinosphaineinChallenge2_challenge|3|102', 'complete': 5, 'custom': 'duplicate'},
            {'unlock_key': 'deinosphaineinChallenge4_challenge|3|102', 'complete': 2},
        ]
        result = self.project(rows)
        self.assert_client_chain(result.unlocklist_data, 3)
        cloud = {row['unlock_key']: row for row in result.unlocklist_data}
        self.assertEqual(cloud[rows[0]['unlock_key']], rows[0])
        self.assertEqual(cloud[rows[2]['unlock_key']], rows[2])
        self.assertEqual(cloud[rows[1]['unlock_key']]['custom'], 'duplicate')
        result.scores_data = [{'song_id': 'balor', 'score': 9876543}]
        result.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
            result.select_all(self.user)
        self.assertEqual(result.scores_data, [{'song_id': 'balor', 'score': 9876543}])
        self.assert_client_chain(result.unlocklist_data, 3)

    def test_unrelated_staged_challenges_are_not_advanced(self):
        rows = [{'unlock_key': f'{song}_challenge|0|102', 'complete': stage, 'custom': song}
                for song, stage in [('designant', 0), ('astralquant', 0), ('unknown', 999)]]
        rows.append({'unlock_key': 'arghena_challenge|0', 'complete': 0})
        result = self.project(rows)
        self.assertEqual(result.unlocklist_data[:len(rows)], rows)

    def test_unknown_song_codes_and_legacy_aliases_leave_difficulty_untouched(self):
        for row in [
            {'unlock_key': 'deinosphaineinChallenge2_challenge|3|102', 'complete': 100},
            {'unlock_key': 'deinosphaineinChallenge2_challenge|3', 'complete': 2},
        ]:
            with self.subTest(row=row):
                zero = {'unlock_key': 'deinosphaineinChallenge1_challenge|3|102', 'complete': 0}
                result = self.project([row, zero])
                self.assertEqual(result.unlocklist_data[:2], [row, zero])
                difficulty_rows = [x for x in result.unlocklist_data
                                   if x['unlock_key'].startswith('deinosphaineinChallenge')
                                   and x['unlock_key'].split('|')[1] == '3']
                self.assertEqual(difficulty_rows, [row, zero])
                self.assert_client_chain(result.unlocklist_data, 2)

    def test_disabled_mode_preserves_partial_and_unknown_chain(self):
        rows = [{'unlock_key': 'deinosphaineinChallenge1_challenge|3|102', 'complete': 0},
                {'unlock_key': 'designant_challenge|0|102', 'complete': 2}]
        self.assertEqual(self.project(rows, enabled=False).unlocklist_data, rows)

    def add_konzetsu_partner(self, table='user_char', catalog=True):
        if catalog:
            self.cursor.execute('''INSERT INTO character VALUES
                (98, 'fixture98', 20, 50, 50, 50, 60, 60, 60, 60, 60, 60,
                 'skill_insight_konzetsu', 0, 0, '', 0, 1)''')
        self.cursor.execute(f'INSERT INTO {table} VALUES (100, 98, 20, 10000, 0, 0, 0)')

    def project_konzetsu_story(self, stories, enabled=True):
        save = SaveData(self.cursor)
        save.story_data = copy.deepcopy(stories)
        save.update_all(self.user)
        with patch.object(Config, 'SAVE_FULL_UNLOCK', enabled):
            result = SaveData(self.cursor)
            result.select_all(self.user)
        return result

    def test_owned_konzetsu_cloud_keeps_recovery_sentinel_unread(self):
        self.add_konzetsu_partner()
        stories = [{'ma': 24, 'mi': 10, 'c': False, 'r': False, 'metadata': 'keep'},
                   {'ma': 24, 'mi': 9, 'c': False, 'r': False}]
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project_konzetsu_story(stories)
        cloud = {(row['ma'], row['mi']): row for row in result.to_dict()['story']['']}
        self.assertIs(cloud[24, 10]['r'], False)
        self.assertIs(cloud[24, 10]['c'], True)
        self.assertEqual(cloud[24, 10]['metadata'], 'keep')
        self.assertIs(cloud[24, 9]['r'], True)
        stored = json.loads(self.cursor.execute(
            'SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0])['']
        self.assertEqual(stored, stories)

    def test_konzetsu_recovery_completion_survives_upload_and_later_projection(self):
        self.add_konzetsu_partner()
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project_konzetsu_story([{'ma': 24, 'mi': 10, 'c': False, 'r': False}])
            sentinel = next(row for row in result.story_data if (row['ma'], row['mi']) == (24, 10))
            self.assertIs(sentinel['r'], False)
            sentinel['c'] = sentinel['r'] = True
            result.update_all(self.user)
            with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
                result.select_all(self.user)
        self.assertEqual(sentinel, {'ma': 24, 'mi': 10, 'c': True, 'r': True})
        self.assertIs(next(row for row in result.story_data if (row['ma'], row['mi']) == (24, 10))['r'], True)

    def test_konzetsu_recovery_deferral_survives_future_ownership_in_either_table(self):
        self.add_konzetsu_partner(table='user_char_full')
        stories = [{'ma': 24, 'mi': 10, 'c': False, 'r': False}]
        with patch.object(UserCharacterList, 'database_table_name', 'user_char_full'):
            result = self.project_konzetsu_story(stories)
        self.assertIs(result.story_data[0]['r'], False)
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project_konzetsu_story(stories)
        self.assertIs(result.story_data[0]['r'], False)

    def test_missing_partner_catalog_does_not_defer_story_projection(self):
        self.add_konzetsu_partner(catalog=False)
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project_konzetsu_story([{'ma': 24, 'mi': 10, 'c': False, 'r': False}])
        self.assertIs(result.story_data[0]['r'], True)

    def test_konzetsu_disabled_projection_preserves_story_and_scores(self):
        self.add_konzetsu_partner()
        stories = [{'ma': 24, 'mi': 10, 'c': False, 'r': False, 'metadata': {'keep': True}}]
        with patch.object(UserCharacterList, 'database_table_name', 'user_char'):
            result = self.project_konzetsu_story(stories, enabled=False)
        self.assertEqual(result.story_data, stories)

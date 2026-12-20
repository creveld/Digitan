import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.world import MapParser, UserMap


class WorldCatalogCompatibilityTests(unittest.TestCase):
    def map_from(self, **fields):
        raw = {'chapter': 1, 'require_type': 'pack', 'require_id': 'fixture',
               'steps': [{'position': 0, 'capture': 3}]}
        raw.update(fields)
        result = UserMap(map_id='fixture', user=SimpleNamespace(user_id=100))
        result.from_dict(raw)
        result.curr_position, result.curr_capture, result.is_locked = 0, 0, True
        return result

    def assert_catalog_types(self, row):
        for key in ('step_count', 'curr_position', 'chapter'):
            self.assertIs(type(row[key]), int, key)
        for key in ('map_id', 'coordinate'):
            self.assertIs(type(row[key]), str, key)
        for key in ('is_locked', 'is_repeatable'):
            self.assertIs(type(row[key]), bool, key)
        for key in ('available_from', 'available_to'):
            self.assertIs(type(row[key]), int, key)
        for key in ('requires', 'requires_any', 'rewards', 'steps'):
            if key in row:
                self.assertIs(type(row[key]), list, key)
        for key in ('stamina_cost', 'beyond_health'):
            if key in row:
                self.assertIs(type(row[key]), int, key)

    def test_legacy_map_omits_absent_typed_fields_and_retains_requirement(self):
        row = self.map_from().to_dict(has_map_info=True, has_rewards=True)
        self.assert_catalog_types(row)
        self.assertNotIn('requires', row)
        self.assertNotIn('beyond_health', row)
        self.assertEqual((row['require_type'], row['require_id']), ('pack', 'fixture'))
        self.assertEqual(row['stamina_cost'], 2)
        self.assertEqual(row['rewards'], [])

    def test_linkplay_catalog_retains_steps_for_direct_client_loading(self):
        row = self.map_from(is_linkplay_allowed=True).to_dict(has_map_info=True, has_rewards=True)
        self.assert_catalog_types(row)
        self.assertIs(row['is_linkplay_allowed'], True)
        self.assertEqual(row['steps'], [{'position': 0, 'capture': 3}])
        normal = self.map_from().to_dict(has_map_info=True, has_rewards=True)
        self.assertNotIn('steps', normal)

    def test_empty_map_rewards_are_array(self):
        row = self.map_from(steps=[]).to_dict(has_map_info=True, has_rewards=True)
        self.assert_catalog_types(row)
        self.assertEqual((row['step_count'], row['rewards']), (0, []))

    def test_packaged_lephon_catalog_keeps_typed_requirements_and_zero_cost(self):
        raw = json.loads(Path('database/map/lephon_nell.json').read_text(encoding='utf-8'))
        row = self.map_from(**raw).to_dict(has_map_info=True, has_rewards=True)
        self.assert_catalog_types(row)
        self.assertEqual(row['requires'], [{'type': 'pack', 'id': 'lephon'}])
        self.assertEqual(row['stamina_cost'], 0)
        self.assertNotIn('steps_modified', row)
        self.assertEqual(row['require_localunlock_challengeid'], 'lamentrain')

    def test_lephon_flags_are_specific_to_lephon_map(self):
        raw = {'chapter': 1, 'steps': [{'position': 0, 'capture': 3}]}
        with closing(sqlite3.connect(':memory:')) as connection:
            connection.execute('''CREATE TABLE user_world
                (user_id INTEGER, map_id TEXT, curr_position INTEGER, curr_capture REAL, is_locked INTEGER)''')
            connection.executemany('INSERT INTO user_world VALUES (100, ?, 0, 0, 0)',
                                   [('fixture',), ('lephon_nell',)])
            with patch.object(MapParser, 'get_world_info', return_value=raw), \
                    patch.object(MapParser, 'get_lephon_nell_phase', return_value=raw['steps']) as get_phase:
                for phase in range(4):
                    with self.subTest(phase=phase):
                        user = SimpleNamespace(user_id=100, lephon_nell_state=phase)
                        ordinary = UserMap(connection.cursor(), 'fixture', user)
                        ordinary.select()
                        row = ordinary.to_dict(has_map_info=True, has_rewards=True)
                        self.assertFalse(row['lephon_final'])
                        self.assertFalse(row['lephon_active'])
                        self.assertIsNone(ordinary.overwrite_steps)
                get_phase.assert_not_called()
                lephon = UserMap(connection.cursor(), 'lephon_nell',
                                 SimpleNamespace(user_id=100, lephon_nell_state=3))
                lephon.select()
                self.assertTrue(lephon.lephon_final)
                self.assertTrue(lephon.lephon_active)
                get_phase.assert_called_once_with(3)

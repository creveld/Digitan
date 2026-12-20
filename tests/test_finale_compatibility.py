import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.config_manager import Config
from core.constant import Constant
from core.save import full_unlock_finale_state, SaveData


class FinaleCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pairs = Constant.FINALE_SWITCH[:64]
        cls.flags = Constant.FINALE_SWITCH[64:71] + [
            tuple(reversed(Constant.FINALE_SWITCH[71]))]

    def fixture(self):
        parts = ['2', '37'] + [str(pair[0]) for pair in self.pairs]
        parts += [str(pair[i % 2]) for i, pair in enumerate(self.flags)] + ['1337']
        return '|'.join(parts)

    def decode(self, value):
        parts = value.split('|')
        self.assertEqual(len(parts), 75)
        numbers = [int(part) & 0xffffffff for part in parts[2:-1]]
        return [pair.index(number) for pair, number in zip(self.pairs + self.flags, numbers)]

    def test_projected_state_matches_client_tables_and_preserves_other_flags(self):
        original = self.fixture()
        projected = full_unlock_finale_state(original)
        bits = self.decode(projected)
        self.assertEqual(bits[:64], [1] * 64)
        self.assertEqual(bits[66], 1)
        old = original.split('|')
        new = projected.split('|')
        self.assertEqual(new[0], old[0])
        self.assertEqual(new[1], '100')
        self.assertEqual(new[66:68] + new[69:], old[66:68] + old[69:])
        self.assertEqual(full_unlock_finale_state(projected), projected)

    def test_fresh_state_has_valid_client_encoding_and_completion_flag(self):
        bits = self.decode(full_unlock_finale_state(''))
        self.assertEqual(bits[:64], [1] * 64)
        self.assertEqual(bits[66], 1)

    def test_unknown_or_invalid_formats_are_preserved(self):
        original = self.fixture()
        parts = original.split('|')
        parts[10] = '42'
        for value in ('future|format', original + '|new_field', '|'.join(parts),
                      original.replace('1337', 'unknown'), original.replace('2|37|', '2|bad|', 1)):
            with self.subTest(value=value):
                self.assertEqual(full_unlock_finale_state(value), value)

    def test_signed_int32_flag_encoding_is_accepted(self):
        parts = self.fixture().split('|')
        parts[-2] = str(self.flags[-1][0] - (1 << 32))
        projected = full_unlock_finale_state('|'.join(parts))
        self.assertEqual(self.decode(projected)[66], 1)
        self.assertEqual(projected.split('|')[-2], parts[-2])

    def test_sqlite_projection_preserves_unknown_state_and_disabled_mode(self):
        with sqlite3.connect(':memory:') as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            user = SimpleNamespace(user_id=100)
            for value in (self.fixture(), 'future|format'):
                save = SaveData(connection.cursor())
                save.finalestate_data = value
                save.update_all(user)
                for enabled in (False, True):
                    with patch.object(Config, 'SAVE_FULL_UNLOCK', enabled):
                        projected = SaveData(connection.cursor())
                        projected.select_all(user)
                    expected = full_unlock_finale_state(value) if enabled else value
                    self.assertEqual(projected.finalestate_data, expected)

    def test_fresh_save_supplies_seals_needed_by_finale_story_gate(self):
        with sqlite3.connect(':memory:') as connection:
            connection.executescript(Path('database/init/tables.sql').read_text())
            with patch.object(Config, 'SAVE_FULL_UNLOCK', True):
                projected = SaveData(connection.cursor())
                projected.select_all(SimpleNamespace(user_id=100))
            rows = {row['unlock_key']: row['complete'] for row in projected.unlocklist_data}
            for song in ('infinitestrife', 'worldender', 'pentiment', 'arcanaeden', 'testify'):
                for difficulty in range(4):
                    value = rows[f'{song}|{difficulty}|101']
                    self.assertGreaterEqual(min(value / 100.0, 1.0), 1.0)

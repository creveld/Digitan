import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask

from core.character import Character, UserCharacter, UserCharacterList
from core.config_manager import Config
from core.constant import Constant
from core.init import DatabaseInit
from core.save import SaveData
from core.sql import Connect
from core.user import UserOnline
from database.init.arc_data import InitData
from server import auth as auth_routes, others as other_routes, user as user_routes


class CharacterCatalogCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.addCleanup(self.connection.close)
        self.connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
        self.cursor = self.connection.cursor()
        initializer = DatabaseInit(db_path=':memory:')
        initializer.c = self.cursor
        initializer.init_data = InitData
        initializer.character_init()
        self.catalog = [
            {
                'character_id': character_id,
                'base_frag': InitData.frag1[character_id],
                'base_prog': InitData.prog1[character_id],
                'base_over': InitData.overdrive1[character_id],
                'max_frag': InitData.frag20[character_id],
                'max_prog': InitData.prog20[character_id],
                'max_over': InitData.overdrive20[character_id],
                'skill_id': InitData.skill_id[character_id],
                'skill_unlock_level': InitData.skill_unlock_level[character_id],
                'char_type': InitData.char_type[character_id],
                **({'base_character_id': Constant.CHARACTER_BASE_IDS[character_id]}
                   if character_id in Constant.CHARACTER_BASE_IDS else {}),
            }
            for character_id, name in enumerate(InitData.char) if name
        ]

    def test_initializer_matches_supplied_character_catalog_scalars(self):
        fields = {'frag1': 'base_frag', 'prog1': 'base_prog', 'overdrive1': 'base_over',
                  'frag20': 'max_frag', 'prog20': 'max_prog', 'overdrive20': 'max_over',
                  'skill_id': 'skill_id', 'skill_unlock_level': 'skill_unlock_level',
                  'char_type': 'char_type'}
        self.assertEqual(self.cursor.execute('SELECT count(*) FROM character').fetchone()[0], 100)
        for row in self.catalog:
            with self.subTest(character_id=row['character_id']):
                actual = self.cursor.execute('SELECT ' + ','.join(fields) +
                                             ' FROM character WHERE character_id=?',
                                             (row['character_id'],)).fetchone()
                self.assertEqual(actual, tuple(row.get(key, '') for key in fields.values()))

    def test_owned_character_wire_uses_supplied_base_ids_and_omits_absent_ids(self):
        self.cursor.execute('INSERT INTO user(user_id, insight_state) VALUES (100, 4)')
        self.cursor.executemany('INSERT INTO user_char VALUES (100, ?, 20, 10000, 0, 0, 0)',
                                [(row['character_id'],) for row in self.catalog])
        with patch.object(UserCharacter, 'database_table_name', 'user_char'), \
             patch.object(Config, 'CHARACTER_FULL_UNLOCK', False):
            user = UserOnline(self.cursor, 100)
            for row in self.catalog:
                with self.subTest(character_id=row['character_id']):
                    actual = UserCharacter(self.cursor, row['character_id'], user).to_dict()
                    self.assertEqual(actual['char_type'], row['char_type'])
                    if 'base_character_id' in row:
                        self.assertEqual(actual.get('base_character_id'), row['base_character_id'])
                    else:
                        self.assertNotIn('base_character_id', actual)

    def test_full_roster_modern_partners_keep_stats_and_do_not_invent_counter(self):
        self.cursor.execute('INSERT INTO user(user_id, insight_state) VALUES (100, 4)')
        self.cursor.executemany('INSERT INTO user_char_full VALUES (100, ?, 20, 10000, 0, 0, 0)',
                                [(identifier,) for identifier in (97, 98, 99)])
        with patch.object(UserCharacter, 'database_table_name', 'user_char_full'), \
             patch.object(Config, 'CHARACTER_FULL_UNLOCK', True):
            user = UserOnline(self.cursor, 100)
            for row in self.catalog:
                if row['character_id'] not in (97, 98, 99):
                    continue
                with self.subTest(character_id=row['character_id']):
                    actual = UserCharacter(self.cursor, row['character_id'], user).to_dict()
                    self.assertEqual(actual['char_type'], row['char_type'])
                    for field, catalog_field in (('frag', 'max_frag'), ('prog', 'max_prog'), ('overdrive', 'max_over')):
                        self.assertEqual(actual[field], row[catalog_field])
                    self.assertNotIn('skill_state', actual)
            self.assertEqual(self.cursor.execute('SELECT count(*) FROM user_char').fetchone()[0], 0)


class CharacterSkillEligibilityTests(unittest.TestCase):
    def test_empty_catalog_skills_serialize_as_strings(self):
        character = Character()
        value = character.to_dict()
        self.assertEqual(value['skill_id'], '')
        self.assertEqual(value['skill_id_uncap'], '')

    def test_skill_selection_requires_level_and_effective_awakening(self):
        cases = (
            (7, False, False, False, 'awakened', None),
            (7, True, False, False, 'awakened', None),
            (8, False, False, False, 'awakened', 'base'),
            (8, True, False, False, 'awakened', 'awakened'),
            (8, True, True, False, 'awakened', 'base'),
            (8, False, False, True, 'awakened', None),
            (8, True, True, True, 'awakened', None),
            (8, True, False, True, 'awakened', 'awakened'),
            (8, True, False, True, '', 'base'),
            (8, False, False, True, '', None),
        )
        for level, uncapped, override, requires_uncap, alternate, expected in cases:
            with self.subTest(level=level, uncapped=uncapped, override=override,
                              requires_uncap=requires_uncap, alternate=alternate):
                character = UserCharacter(None)
                character.level.level = level
                character.is_uncapped = uncapped
                character.is_uncapped_override = override
                character.skill.skill_id = 'base'
                character.skill.skill_id_uncap = alternate
                character.skill.skill_unlock_level = 8
                character.skill.skill_requires_uncap = requires_uncap
                self.assertEqual(character.skill_id_displayed, expected)


class CharacterCompatibilityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = str(Path(directory.name) / 'characters.db')
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
            connection.execute('''INSERT INTO user(user_id, name, character_id,
                is_char_uncapped_override, insight_state, is_char_uncapped) VALUES (100, 'fixture', 0, 0, 3, 0)''')
            connection.execute('''UPDATE user SET join_date='0', user_code='123456789',
                favorite_character=-1, showcase_characters='[-1,-1,-1]', rating_ptt=0,
                ticket=0, stamina=12, max_stamina_ts=0, next_fragstam_ts=0,
                world_mode_locked_end_ts=0 WHERE user_id=100''')
            connection.execute('INSERT INTO login(access_token, user_id) VALUES (?, 100)', ('test-token',))
            for character_id in (0, 1, 72):
                connection.execute('INSERT INTO character VALUES (?, ?, 30, 50, 50, 50, 60, 60, 60, 70, 70, 70, ?, 1, 0, ?, 0, 1)',
                                   (character_id, 'fixture' + str(character_id), 'skill_fixture', 'skill_awakened'))
                connection.execute('INSERT INTO user_char VALUES (100, ?, 1, 0, 0, 0, 0)', (character_id,))
            connection.execute('INSERT INTO char_item VALUES (0, ?, ?, 2)', ('fixture-core', 'core'))
            connection.execute('INSERT INTO user_item VALUES (100, ?, ?, 2)', ('fixture-core', 'core'))
            connection.execute('INSERT INTO user_item VALUES (100, ?, ?, 1)', ('core_generic', 'core'))
            connection.commit()
        self.app = Flask(__name__)
        self.app.register_blueprint(user_routes.bp)
        self.app.register_blueprint(other_routes.bp)
        factory = lambda **kwargs: Connect(file_path=self.db_path, logger=self.app.logger, **kwargs)
        for module, name, replacement_value in (
                (user_routes, 'Connect', factory), (other_routes, 'Connect', factory), (auth_routes, 'Connect', factory),
                (Config, 'CHARACTER_FULL_UNLOCK', False), (UserCharacter, 'database_table_name', 'user_char'),
                (UserCharacterList, 'database_table_name', 'user_char')):
            replacement = patch.object(module, name, replacement_value)
            replacement.start()
            self.addCleanup(replacement.stop)

    def request(self, suffix='exp', character_id=0, authenticated=True, **fields):
        with self.app.test_client() as client:
            return client.post(f'/user/me/character/{character_id}/{suffix}', data=fields,
                               headers={'Authorization': 'Bearer test-token'} if authenticated else {}).get_json()

    def write(self, sql, params=()):
        with closing(sqlite3.connect(self.db_path)) as connection:
            connection.execute(sql, params)
            connection.commit()

    def post(self, path, **fields):
        with self.app.test_client() as client:
            response = client.post(path, data=fields, headers={'Authorization': 'Bearer test-token'})
            self.assertIsNotNone(response.get_json(), response.data)
            return response.get_json()

    def selection_state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('''SELECT character_id, is_skill_sealed,
                is_char_uncapped, is_char_uncapped_override, favorite_character,
                insight_state FROM user WHERE user_id=100''').fetchone()

    def test_null_owned_skill_columns_serialize_as_empty_strings(self):
        self.write('UPDATE character SET skill_id=NULL, skill_id_uncap=NULL WHERE character_id=0')
        result = self.request(amount=1)
        self.assertTrue(result['success'], result)
        character = result['value']['character'][0]
        self.assertEqual(character['skill_id'], '')
        self.assertEqual(character['skill_id_uncap'], '')

    def test_selection_rejects_unowned_or_unknown_catalog_and_malformed_forms(self):
        self.write('DELETE FROM user_char WHERE character_id=1')
        self.write('INSERT INTO user_char VALUES (100, 999, 1, 0, 0, 0, 0)')
        before = self.selection_state()
        for fields in ({}, {'character': '0'}, {'character': 'bad', 'skill_sealed': 'true'},
                       {'character': '-1', 'skill_sealed': 'true'},
                       {'character': '2147483648', 'skill_sealed': 'true'},
                       {'character': '0', 'skill_sealed': 'yes'},
                       {'character': '1', 'skill_sealed': 'true'},
                       {'character': '999', 'skill_sealed': 'true'}):
            self.assertFalse(self.post('/user/me/character', **fields)['success'])
            self.assertEqual(self.selection_state(), before)

    def test_selection_restores_owned_flags_without_insight_progress_side_effect(self):
        self.write('UPDATE user_char SET is_uncapped=1, is_uncapped_override=1 WHERE character_id=1')
        result = self.post('/user/me/character', character='1', skill_sealed='true')
        self.assertTrue(result['success'])
        self.assertEqual(result['value'], {'user_id': 100, 'character': 1})
        self.assertEqual(self.selection_state()[:4], (1, 1, 1, 1))
        self.write('UPDATE user_char SET level=30 WHERE character_id=72')
        self.assertTrue(self.post('/user/me/character', character='72', skill_sealed='false')['success'])
        self.assertEqual(self.selection_state()[-1], 3)

    def test_favorite_ownership_validation_and_explicit_reset(self):
        self.write('DELETE FROM user_char WHERE character_id=1')
        self.write('INSERT INTO user_char VALUES (100, 999, 1, 0, 0, 0, 0)')
        before = self.selection_state()
        for fields in ({}, {'value': 'bad'}, {'value': '-2'}, {'value': '2147483648'},
                       {'value': '1'}, {'value': '999'}):
            self.assertFalse(self.post('/user/me/setting/favorite_character', **fields)['success'])
            self.assertEqual(self.selection_state(), before)
        self.write('DELETE FROM user_char WHERE character_id=999')
        result = self.post('/user/me/setting/favorite_character', value='72')
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['settings']['favorite_character'], 72)
        result = self.post('/user/me/setting/favorite_character', value='-1')
        self.assertTrue(result['success'])
        self.assertEqual(result['value']['settings']['favorite_character'], -1)
        self.assertEqual(self.selection_state()[4], -1)

    def test_full_unlock_selection_uses_full_ownership_table(self):
        self.write('DELETE FROM user_char WHERE character_id=1')
        self.write('INSERT INTO user_char_full VALUES (100, 1, 30, 25000, 1, 0, 0)')
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(UserCharacter, 'database_table_name', 'user_char_full'):
            self.assertTrue(self.post('/user/me/character', character='1', skill_sealed='false')['success'])
        self.assertEqual(self.selection_state()[:4], (1, 0, 1, 0))

    def test_concurrent_selection_and_awakening_keep_selected_flags_consistent(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.post, '/user/me/character', character='0', skill_sealed='false'),
                       pool.submit(self.request, 'uncap')]
            results = [future.result() for future in futures]
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual(self.selection_state()[2:4], (1, 0))

    def test_insight_completion_replays_preserve_stage_and_invasion_choice(self):
        for state in range(7):
            for pack, target in (('eden_append_1', 1), ('lephon', 3)):
                self.write('UPDATE user SET insight_state=? WHERE user_id=100', (state,))
                result = self.post('/insight/me/complete/' + pack)
                self.assertTrue(result['success'])
                self.assertIs(type(result['value']['insight_state']), int)
                self.assertEqual(result['value']['insight_state'], max(state, target))
                self.assertEqual(self.selection_state()[-1], max(state, target))
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT lephon_nell_state FROM user_world_map WHERE user_id=100').fetchone(), (4,))
            self.assertEqual(connection.execute('SELECT count(*) FROM user_char WHERE character_id=72').fetchone(), (1,))

    def test_insight_grant_and_state_roll_back_on_late_protocol_failure(self):
        from core.error import InputError
        from core.item import ItemCharacter
        self.write('DELETE FROM user_char WHERE character_id=72')
        self.write('UPDATE user SET insight_state=0 WHERE user_id=100')
        before = self.state()
        grant = ItemCharacter.user_claim_item

        def fail_after_grant(item, user):
            grant(item, user)
            raise InputError('fixture failed Insight grant')

        with patch.object(ItemCharacter, 'user_claim_item', fail_after_grant):
            self.assertFalse(self.post('/insight/me/complete/eden_append_1')['success'])
        self.assertEqual(self.state(), before)

    def test_insight_lephon_row_rolls_back_with_state_on_protocol_failure(self):
        from core.error import InputError
        from core.user import UserOnline
        read = UserOnline.select_user_one_column
        calls = []

        def fail_second_read(user, *args):
            calls.append(1)
            read(user, *args)
            if len(calls) == 2:
                raise InputError('fixture failed Insight response read')

        before = self.state()
        with patch.object(UserOnline, 'select_user_one_column', fail_second_read):
            self.assertFalse(self.post('/insight/me/complete/lephon')['success'])
        self.assertEqual(self.state(), before)
        with closing(sqlite3.connect(self.db_path)) as connection:
            self.assertEqual(connection.execute('SELECT * FROM user_world_map').fetchall(), [])

    def test_insight_concurrent_completion_and_toggle_preserve_progress(self):
        self.write('UPDATE user SET insight_state=5 WHERE user_id=100')
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.post, '/insight/me/complete/lephon'),
                       pool.submit(self.post, '/user/me/toggle_invasion')]
            results = [future.result() for future in futures]
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual(self.selection_state()[-1], 6)

    def test_insight_toggle_pairs_and_concurrent_toggles_cancel(self):
        for start, expected in ((0, 0), (1, 1), (2, 2), (3, 4), (4, 3), (5, 6), (6, 5)):
            self.write('UPDATE user SET insight_state=? WHERE user_id=100', (start,))
            result = self.post('/user/me/toggle_invasion')
            self.assertTrue(result['success'])
            self.assertEqual(result['value']['insight_state'], expected)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post('/user/me/toggle_invasion'), range(2)))
        self.assertEqual(sorted(result['value']['insight_state'] for result in results), [5, 6])
        self.assertEqual(self.selection_state()[-1], 5)

    def test_invalid_or_unauthenticated_insight_completion_preserves_state(self):
        before = self.state()
        self.assertFalse(self.post('/insight/me/complete/unknown')['success'])
        with self.app.test_client() as client:
            self.assertFalse(client.post('/insight/me/complete/eden_append_1').get_json()['success'])
        self.assertEqual(self.state(), before)

    def state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return (connection.execute('SELECT * FROM user_item ORDER BY item_id').fetchall(),
                    connection.execute('SELECT * FROM user_char ORDER BY character_id').fetchall(),
                    connection.execute('SELECT is_char_uncapped_override, insight_state, is_char_uncapped FROM user WHERE user_id=100').fetchone())

    def test_exp_success_returns_array_models_and_persists_debit_and_exp(self):
        result = self.request(amount=1)
        self.assertTrue(result['success'])
        self.assertEqual(len(result['value']['character']), 1)
        character = result['value']['character'][0]
        self.assertEqual((character['character_id'], character['level'], character['exp']), (0, 5, Constant.CORE_EXP))
        self.assertEqual(character['uncap_cores'], [{'core_type': 'fixture-core', 'amount': 2}])
        self.assertEqual(sorted(result['value']['cores'], key=lambda item: item['core_type']),
                         [{'core_type': 'core_generic', 'amount': 0}, {'core_type': 'fixture-core', 'amount': 2}])
        self.assertEqual(self.state()[1][0][2:4], (5, Constant.CORE_EXP))

    def test_full_unlock_rejection_never_debits_ether_drops(self):
        before = self.state()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True):
            self.assertFalse(self.request(amount=1)['success'])
        self.assertEqual(self.state(), before)

    def test_exp_late_protocol_failure_rolls_back_debit_and_level(self):
        from core.error import InputError
        upgrade = UserCharacter.upgrade

        def fail_after_upgrade(character, *args):
            upgrade(character, *args)
            raise InputError('fixture late upgrade failure')

        before = self.state()
        with patch.object(UserCharacter, 'upgrade', fail_after_upgrade):
            self.assertFalse(self.request(amount=1)['success'])
        self.assertEqual(self.state(), before)

    def test_concurrent_exp_requests_cannot_spend_one_drop_twice(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request(amount=1), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        self.assertEqual(self.state()[1][0][3], Constant.CORE_EXP)

    def test_invalid_missing_unowned_and_unauthenticated_exp_preserve_state(self):
        self.write('DELETE FROM user_char WHERE character_id=1')
        before = self.state()
        for amount in ('0', '-1', 'bad', '2'):
            self.assertFalse(self.request(amount=amount)['success'])
            self.assertEqual(self.state(), before)
        self.assertFalse(self.request()['success'])
        self.assertFalse(self.request(character_id=1, amount=1)['success'])
        self.assertFalse(self.request(amount=1, authenticated=False)['success'])
        self.assertEqual(self.state(), before)

    def test_awakening_concurrent_requests_charge_once_and_return_models(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request('uncap'), range(2)))
        self.assertEqual(sum(result['success'] for result in results), 1)
        result = next(result for result in results if result['success'])
        self.assertTrue(result['value']['character'][0]['is_uncapped'])
        self.assertEqual(self.state()[0][1][-1], 0)
        self.assertEqual(self.state()[1][0][4:6], (1, 0))
        self.assertEqual(self.state()[2][2], 1)
        before = self.state()
        self.assertFalse(self.request('uncap')['success'])
        self.assertEqual(self.state(), before)

    def test_awakening_late_protocol_failure_rolls_back_prior_core_debits(self):
        from core.error import InputError
        from core.item import ItemCore
        self.write('INSERT INTO char_item VALUES (0, ?, ?, 1)', ('other-core', 'core'))
        self.write('INSERT INTO user_item VALUES (100, ?, ?, 1)', ('other-core', 'core'))
        claim = ItemCore.user_claim_item

        def fail_second_core(core, *args, **kwargs):
            claim(core, *args, **kwargs)
            if core.item_id == 'other-core':
                raise InputError('fixture late awakening failure')

        before = self.state()
        with patch.object(ItemCore, 'user_claim_item', fail_second_core):
            self.assertFalse(self.request('uncap')['success'])
        self.assertEqual(self.state(), before)

    def test_toggle_other_character_preserves_selected_flag_and_concurrent_toggles_cancel(self):
        self.write('UPDATE user_char SET is_uncapped=1 WHERE character_id IN (0, 1)')
        result = self.request('toggle_uncap', character_id=1)
        self.assertTrue(result['success'])
        self.assertTrue(result['value']['character'][0]['is_uncapped_override'])
        self.assertEqual(self.state()[2][0], 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.request('toggle_uncap'), range(2)))
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual(self.state()[1][0][5], 0)
        self.assertEqual(self.state()[2][0], 0)
        self.assertTrue(self.request('toggle_uncap')['success'])
        self.assertEqual(self.state()[2][0], 1)

    def test_insight_exp_and_toggle_load_persistent_state(self):
        self.write('UPDATE user_char SET level=19, exp=9750 WHERE character_id=72')
        result = self.request(character_id=72, amount=1)
        self.assertTrue(result['success'])
        self.assertEqual(self.state()[2][1], 5)
        self.write('UPDATE user_char SET level=30, exp=25000, is_uncapped=1 WHERE character_id=72')
        self.assertTrue(self.request('toggle_uncap', character_id=72)['success'])

    def test_reverse_core_amount_restored_after_failed_debit(self):
        from core.error import ArcError
        from core.item import ItemCore
        from core.user import UserOnline
        with Connect(file_path=self.db_path, logger=self.app.logger) as cursor:
            core = ItemCore(cursor, 'fixture-core', 3)
            with self.assertRaises(ArcError):
                core.user_claim_item(UserOnline(cursor, 100), reverse=True)
            self.assertEqual(core.amount, 3)

    def add_finale_catalog(self):
        for character_id in (5, 55):
            self.write('''INSERT INTO character VALUES
                (?, ?, 30, 50, 50, 50, 60, 60, 60, 70, 70, 70,
                 'skill_fixture', 1, 0, 'skill_awakened', 0, 1)''',
                       (character_id, 'fixture' + str(character_id)))

    def test_finale_missing_catalog_rejects_without_orphan_ownership(self):
        before = self.state()
        for suffix in ('start', 'end'):
            self.assertFalse(self.post('/finale/finale_' + suffix, token='fixture')['success'])
            self.assertEqual(self.state(), before)

    def test_finale_grants_and_retries_preserve_partner_progress(self):
        self.add_finale_catalog()
        for suffix, character_id in (('start', 55), ('end', 5)):
            result = self.post('/finale/finale_' + suffix, token='fixture')
            self.assertEqual(result, {'success': True, 'value': {}})
            self.write('''UPDATE user_char SET level=30, exp=25000,
                is_uncapped=1, is_uncapped_override=1, skill_flag=1 WHERE character_id=?''',
                       (character_id,))
            before = self.state()
            self.assertTrue(self.post('/finale/finale_' + suffix, token='fixture')['success'])
            self.assertEqual(self.state(), before)

    def test_finale_late_protocol_failure_rolls_back_grant(self):
        from core.error import InputError
        self.add_finale_catalog()
        before = self.state()
        for suffix in ('start', 'end'):
            with patch.object(other_routes, 'success_return', side_effect=InputError('fixture finale response')):
                self.assertFalse(self.post('/finale/finale_' + suffix, token='fixture')['success'])
            self.assertEqual(self.state(), before)

    def test_finale_full_unlock_uses_full_table_and_preserves_existing_row(self):
        self.add_finale_catalog()
        self.write('INSERT INTO user_char_full VALUES (100, 55, 30, 25000, 1, 1, 1)')
        before = self.state()
        full_before = self.konzetsu_full_state()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(UserCharacter, 'database_table_name', 'user_char_full'), \
                patch.object(UserCharacterList, 'database_table_name', 'user_char_full'):
            self.assertTrue(self.post('/finale/finale_start', token='fixture')['success'])
            self.assertEqual(self.konzetsu_full_state(), full_before)
            self.assertTrue(self.post('/finale/finale_end', token='fixture')['success'])
        self.assertEqual(self.state(), before)
        rows = {row[1]: row for row in self.konzetsu_full_state()}
        self.assertEqual(rows[55], full_before[0])
        self.assertEqual(rows[5], (100, 5, 30, Constant.LEVEL_STEPS[30], 1, 0, 0))

    def test_finale_full_unlock_late_failure_rolls_back(self):
        from core.error import InputError
        self.add_finale_catalog()
        before = self.state()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(other_routes, 'success_return', side_effect=InputError('fixture finale response')):
            self.assertFalse(self.post('/finale/finale_start', token='fixture')['success'])
        self.assertEqual(self.state(), before)
        self.assertEqual(self.konzetsu_full_state(), [])

    def test_finale_concurrent_grants_retry_and_authentication(self):
        self.add_finale_catalog()
        paths = ['/finale/finale_start', '/finale/finale_end']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.post, paths * 2))
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual([row[1] for row in self.state()[1]], [0, 1, 5, 55, 72])
        before = self.state()
        with self.app.test_client() as client:
            for path in paths:
                self.assertFalse(client.post(path, data={'token': 'fixture'}).get_json()['success'])
        self.assertEqual(self.state(), before)

    def add_konzetsu_catalog(self):
        for character_id in (97, 98):
            self.write('''INSERT INTO character VALUES
                (?, ?, 30, 50, 50, 50, 60, 60, 60, 70, 70, 70,
                 'skill_fixture', 1, 0, 'skill_awakened', 0, 1)''',
                       (character_id, 'fixture' + str(character_id)))

    def konzetsu_full_state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('SELECT * FROM user_char_full ORDER BY character_id').fetchall()

    def test_konzetsu_missing_catalog_rejects_without_orphan_ownership(self):
        before = self.state()
        for suffix in ('saya', 'insight'):
            self.assertFalse(self.post('/unlock/me/konzetsu_' + suffix)['success'])
            self.assertEqual(self.state(), before)

    def test_konzetsu_grants_full_models_and_replays_preserve_partner_progress(self):
        self.add_konzetsu_catalog()
        for suffix, character_id in (('saya', 97), ('insight', 98)):
            result = self.post('/unlock/me/konzetsu_' + suffix)
            self.assertTrue(result['success'])
            rows = {row['character_id']: row for row in result['value']['characters']}
            self.assertEqual(set(rows), {0, 1, 72} | set(range(97, character_id + 1)))
            self.assertEqual((rows[character_id]['level'], rows[character_id]['exp']), (1, 0))
            self.write('''UPDATE user_char SET level=30, exp=25000,
                is_uncapped=1, is_uncapped_override=1, skill_flag=1 WHERE character_id=?''',
                       (character_id,))
            before = self.state()
            replay = self.post('/unlock/me/konzetsu_' + suffix)
            self.assertTrue(replay['success'])
            self.assertEqual(self.state(), before)
            row = next(row for row in replay['value']['characters'] if row['character_id'] == character_id)
            self.assertEqual((row['level'], row['exp']), (30, 25000))
            self.assertIs(row['is_uncapped_override'], True)

    def test_konzetsu_cloud_before_grant_preserves_later_recovery_and_completion(self):
        self.add_konzetsu_catalog()
        initial = [{'ma': 24, 'mi': 8, 'c': False, 'r': False},
                   {'ma': 24, 'mi': 10, 'c': False, 'r': False, 'metadata': {'keep': 1}}]
        for full, table in ((False, 'user_char'), (True, 'user_char_full')):
            with self.subTest(full=full), patch.object(Config, 'SAVE_FULL_UNLOCK', True), \
                    patch.object(Config, 'CHARACTER_FULL_UNLOCK', full), \
                    patch.object(UserCharacter, 'database_table_name', table), \
                    patch.object(UserCharacterList, 'database_table_name', table):
                with closing(sqlite3.connect(self.db_path)) as connection:
                    cursor = connection.cursor()
                    user = UserOnline(cursor, 100)
                    stored = SaveData(cursor)
                    stored.story_data = json.loads(json.dumps(initial))
                    stored.update_all(user)
                    connection.commit()
                    raw = cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0]
                    self.assertIsNone(cursor.execute(
                        f'SELECT 1 FROM {table} WHERE user_id=100 AND character_id=98').fetchone())
                    before = SaveData(cursor)
                    before.select_all(user)
                    stories = {(row['ma'], row['mi']): row for row in before.story_data}
                    self.assertIs(stories[24, 8]['r'], True)
                    self.assertIs(stories[24, 10]['r'], False)
                    self.assertEqual(cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0], raw)

                granted = self.post('/unlock/me/konzetsu_insight')
                self.assertTrue(granted['success'], granted)
                self.assertIn(98, [row['character_id'] for row in granted['value']['characters']])
                with closing(sqlite3.connect(self.db_path)) as connection:
                    cursor = connection.cursor()
                    user = UserOnline(cursor, 100)
                    after = SaveData(cursor)
                    after.select_all(user)
                    sentinel = next(row for row in after.story_data if (row['ma'], row['mi']) == (24, 10))
                    self.assertEqual(sentinel, {'ma': 24, 'mi': 10, 'c': True, 'r': False, 'metadata': {'keep': 1}})
                    self.assertIsNotNone(cursor.execute(
                        f'SELECT 1 FROM {table} WHERE user_id=100 AND character_id=98').fetchone())
                    self.assertEqual(cursor.execute('SELECT story_data FROM user_save WHERE user_id=100').fetchone()[0], raw)
                    sentinel['r'] = True
                    after.update_all(user)
                    completed = SaveData(cursor)
                    completed.select_all(user)
                    self.assertIs(next(row for row in completed.story_data if (row['ma'], row['mi']) == (24, 10))['r'], True)
                    self.assertEqual(completed.scores_data, [])

    def test_konzetsu_late_response_failure_rolls_back_grant(self):
        from core.error import InputError
        self.add_konzetsu_catalog()
        before = self.state()
        for suffix in ('saya', 'insight'):
            with patch.object(UserCharacter, 'to_dict', side_effect=InputError('fixture failed unlock model')):
                self.assertFalse(self.post('/unlock/me/konzetsu_' + suffix)['success'])
            self.assertEqual(self.state(), before)

    def test_konzetsu_concurrent_requests_are_idempotent_and_keep_both_grants(self):
        self.add_konzetsu_catalog()
        paths = ['/unlock/me/konzetsu_saya', '/unlock/me/konzetsu_insight']
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.post, paths))
        self.assertTrue(all(result['success'] for result in results))
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.post, [paths[0], paths[0]]))
        self.assertTrue(all(result['success'] for result in results))
        self.assertEqual([row[1] for row in self.state()[1]], [0, 1, 72, 97, 98])

    def test_konzetsu_requires_authentication(self):
        self.add_konzetsu_catalog()
        before = self.state()
        with self.app.test_client() as client:
            for suffix in ('saya', 'insight'):
                self.assertFalse(client.post('/unlock/me/konzetsu_' + suffix).get_json()['success'])
        self.assertEqual(self.state(), before)

    def test_konzetsu_full_unlock_preserves_existing_full_row_without_normal_grant(self):
        self.add_konzetsu_catalog()
        self.write('INSERT INTO user_char_full VALUES (100, 97, 30, 25000, 1, 1, 1)')
        before = self.state()
        full_before = self.konzetsu_full_state()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(UserCharacter, 'database_table_name', 'user_char_full'), \
                patch.object(UserCharacterList, 'database_table_name', 'user_char_full'):
            result = self.post('/unlock/me/konzetsu_saya')
        self.assertTrue(result['success'])
        self.assertEqual(self.state(), before)
        self.assertEqual(self.konzetsu_full_state(), full_before)
        row = result['value']['characters'][0]
        self.assertEqual((row['character_id'], row['level'], row['exp']), (97, 30, 25000))
        self.assertIs(row['is_uncapped_override'], True)

    def test_konzetsu_full_unlock_new_catalog_grant_and_late_failure_are_atomic(self):
        from core.error import InputError
        self.add_konzetsu_catalog()
        before = self.state()
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(UserCharacter, 'database_table_name', 'user_char_full'), \
                patch.object(UserCharacterList, 'database_table_name', 'user_char_full'):
            with patch.object(UserCharacter, 'to_dict', side_effect=InputError('fixture failed full unlock model')):
                self.assertFalse(self.post('/unlock/me/konzetsu_insight')['success'])
            self.assertEqual(self.konzetsu_full_state(), [])
            result = self.post('/unlock/me/konzetsu_insight')
        self.assertTrue(result['success'])
        row = result['value']['characters'][0]
        self.assertEqual((row['character_id'], row['level'], row['exp']), (98, 30, 25000))
        self.assertEqual(self.state(), before)

    def add_maya(self, owned=True):
        self.write('''INSERT INTO character VALUES
            (71, 'maya', 30, 27, 31.5, 31.5, 40, 47, 47, 50, 60, 60,
             'skill_maya', 0, 0, 'skill_maya_uncap', 0, 1)''')
        self.write('INSERT INTO char_item VALUES (71, ?, ?, 1)', ('core_maya_invisible', 'core'))
        if owned:
            self.write('INSERT INTO user_char VALUES (100, 71, 20, 10000, 0, 0, 0)')

    def maya_state(self):
        with closing(sqlite3.connect(self.db_path)) as connection:
            return connection.execute('SELECT * FROM user_char WHERE user_id=100 AND character_id=71').fetchone()

    def test_maya_special_awakening_needs_no_invisible_core_and_returns_model(self):
        self.add_maya()
        self.write('UPDATE user SET character_id=71 WHERE user_id=100')
        items = self.state()[0]
        result = self.post('/unlock/me/awaken_maya')
        self.assertTrue(result['success'])
        character = result['value']['updated_characters'][0]
        self.assertEqual(character['character_id'], 71)
        self.assertIs(character['is_uncapped'], True)
        self.assertIs(character['is_uncapped_override'], False)
        self.assertEqual((character['level'], character['exp']), (20, 10000))
        self.assertEqual(self.maya_state()[4:6], (1, 0))
        self.assertEqual(self.selection_state()[2:4], (1, 0))
        self.assertEqual(self.state()[0], items)

    def test_maya_replay_preserves_override_and_other_selected_partner(self):
        self.add_maya()
        self.assertTrue(self.post('/unlock/me/awaken_maya')['success'])
        self.assertEqual(self.selection_state()[2:4], (0, 0))
        self.assertTrue(self.request('toggle_uncap', character_id=71)['success'])
        result = self.post('/unlock/me/awaken_maya')
        self.assertTrue(result['success'])
        self.assertIs(result['value']['updated_characters'][0]['is_uncapped_override'], True)
        self.assertEqual(self.maya_state()[4:6], (1, 1))
        self.assertEqual(self.selection_state()[2:4], (0, 0))

    def test_maya_missing_ownership_catalog_and_authentication_reject(self):
        self.add_maya(owned=False)
        before = self.state()
        self.assertFalse(self.post('/unlock/me/awaken_maya')['success'])
        self.assertEqual(self.state(), before)
        self.write('INSERT INTO user_char VALUES (100, 71, 20, 10000, 0, 0, 0)')
        self.write('DELETE FROM character WHERE character_id=71')
        before = self.state()
        self.assertFalse(self.post('/unlock/me/awaken_maya')['success'])
        with self.app.test_client() as client:
            self.assertFalse(client.post('/unlock/me/awaken_maya').get_json()['success'])
        self.assertEqual(self.state(), before)

    def test_maya_late_model_failure_rolls_back_awakening_and_selected_flags(self):
        from core.error import InputError
        self.add_maya()
        self.write('UPDATE user SET character_id=71 WHERE user_id=100')
        before = self.state()
        with patch.object(UserCharacter, 'to_dict', side_effect=InputError('fixture failed Maya model')):
            self.assertFalse(self.post('/unlock/me/awaken_maya')['success'])
        self.assertEqual(self.state(), before)

    def test_maya_concurrent_awakening_is_idempotent_without_core_debits(self):
        self.add_maya()
        self.write('INSERT INTO user_item VALUES (100, ?, ?, 1)', ('core_maya_invisible', 'core'))
        items = self.state()[0]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.post('/unlock/me/awaken_maya'), range(2)))
        self.assertTrue(all(result['success'] for result in results))
        self.assertTrue(all(result['value']['updated_characters'][0]['is_uncapped'] for result in results))
        self.assertEqual(self.maya_state()[4:6], (1, 0))
        self.assertEqual(self.state()[0], items)

    def test_maya_full_unlock_uses_full_character_row_and_preserves_override(self):
        self.add_maya()
        self.write('INSERT INTO user_char_full VALUES (100, 71, 30, 25000, 1, 1, 0)')
        self.write('UPDATE user SET character_id=71 WHERE user_id=100')
        with patch.object(Config, 'CHARACTER_FULL_UNLOCK', True), \
                patch.object(UserCharacter, 'database_table_name', 'user_char_full'):
            result = self.post('/unlock/me/awaken_maya')
        self.assertTrue(result['success'])
        self.assertIs(result['value']['updated_characters'][0]['is_uncapped'], True)
        self.assertIs(result['value']['updated_characters'][0]['is_uncapped_override'], True)
        self.assertEqual(self.selection_state()[2:4], (1, 1))
        self.assertEqual(self.maya_state()[4:6], (0, 0))


if __name__ == '__main__':
    unittest.main()

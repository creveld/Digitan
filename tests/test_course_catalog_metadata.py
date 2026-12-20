import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace

from core.course import Course, UserCourseList


class CourseCatalogMetadataTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.addCleanup(self.connection.close)
        self.connection.executescript(Path('database/init/tables.sql').read_text(encoding='utf-8'))
        self.cursor = self.connection.cursor()
        self.user = SimpleNamespace(user_id=100)

    def catalog(self, **overrides):
        return {'course_id': 'fixture', 'songs': [
            {'id': f'song{i}', 'difficulty': i} for i in range(4)], **overrides}

    def rows(self):
        courses = UserCourseList(self.cursor, self.user)
        courses.select_all()
        return courses.to_dict_list()

    def test_import_round_trip_preserves_flags_types_order_and_fulfillment(self):
        requirements = [{'value': 'same', 'type': 'song', 'is_fullfilled': True},
                        {'value': 'same', 'type': 'course'},
                        {'value': 'other', 'type': 'custom', 'is_fullfilled': False}]
        Course(self.cursor).from_dict(self.catalog(
            requirements=requirements, is_bypass_purchases_allowed=True,
            requirement_not_met_hidden=True)).insert_all()
        row = self.rows()[0]
        self.assertTrue(row['is_bypass_purchases_allowed'])
        self.assertTrue(row['requirement_not_met_hidden'])
        self.assertEqual(row['requirements'], [requirements[0],
            {**requirements[1], 'is_fullfilled': False}, requirements[2]])

    def test_course_completion_never_fulfills_other_requirement_types(self):
        Course(self.cursor).from_dict(self.catalog(requirements=[
            {'value': 'fixture', 'type': 'course', 'is_fullfilled': False},
            {'value': 'fixture', 'type': 'song', 'is_fullfilled': False}])).insert_all()
        self.cursor.execute('INSERT INTO user_course VALUES (100, ?, 1, 3)', ('fixture',))
        self.assertEqual([r['is_fullfilled'] for r in self.rows()[0]['requirements']], [True, False])

    def test_course_fulfillment_uses_each_users_progress(self):
        Course(self.cursor).from_dict(self.catalog(requirements=[
            {'value': 'fixture', 'type': 'course', 'is_fullfilled': True}])).insert_all()
        self.cursor.execute('INSERT INTO user_course VALUES (200, ?, 1, 3)', ('fixture',))
        self.assertFalse(self.rows()[0]['requirements'][0]['is_fullfilled'])

    def test_legacy_database_reads_without_schema_mutation(self):
        self.cursor.execute('DROP TABLE IF EXISTS course_catalog_metadata')
        self.cursor.execute('INSERT INTO course VALUES (?, ?, ?, 1, ?, 0, 1)',
                            ('fixture', '', '', 'default'))
        self.cursor.execute('INSERT INTO course_requirement VALUES (?, ?)', ('fixture', 'prior'))
        for i in range(4):
            self.cursor.execute('INSERT INTO course_chart VALUES (?, ?, ?, 0, ?)',
                                ('fixture', f'song{i}', i, i))
        before = self.connection.total_changes
        row = self.rows()[0]
        self.assertEqual(row['requirements'], [{'value': 'prior', 'type': 'course', 'is_fullfilled': False}])
        self.assertFalse(row['is_bypass_purchases_allowed'])
        self.assertFalse(row['requirement_not_met_hidden'])
        self.assertEqual(self.connection.total_changes, before)
        self.assertEqual(self.cursor.execute("SELECT count(*) FROM sqlite_master WHERE name='course_catalog_metadata'").fetchone()[0], 0)

    def test_import_into_legacy_schema_and_string_requirements(self):
        self.cursor.execute('DROP TABLE IF EXISTS course_catalog_metadata')
        course = Course(self.cursor).from_dict(self.catalog())
        course.requirements = ['prior']
        course.insert_all()
        row = self.rows()[0]
        self.assertEqual(row['requirements'], [{'value': 'prior', 'type': 'course', 'is_fullfilled': False}])
        self.assertFalse(row['is_bypass_purchases_allowed'])
        self.assertFalse(row['requirement_not_met_hidden'])

    def test_direct_load_and_missing_optional_fields_preserve_defaults(self):
        Course(self.cursor).from_dict(self.catalog(requirements=[
            {'value': 'legacy'}, {'value': 'special', 'type': 'custom'}],
            is_bypass_purchases_allowed=True)).insert_all()
        row = Course(self.cursor).select_course('fixture').to_dict()
        self.assertTrue(row['is_bypass_purchases_allowed'])
        self.assertFalse(row['requirement_not_met_hidden'])
        self.assertEqual(row['requirements'], [{'type': 'course', 'value': 'legacy'},
                                              {'type': 'custom', 'value': 'special'}])


if __name__ == '__main__':
    unittest.main()

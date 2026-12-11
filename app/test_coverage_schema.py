import unittest
from unittest.mock import MagicMock, patch

import psycopg

from coverage_workflow import ensure_coverage_schema


class CoverageSchemaTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.connection.__enter__.return_value = self.connection
        self.cursor = self.connection.cursor.return_value.__enter__.return_value

    def run_migration(self):
        with patch("coverage_workflow.psycopg.connect", return_value=self.connection):
            ensure_coverage_schema("test-database")

    def test_unchanged_schema_skips_all_migration_statements(self):
        self.cursor.fetchone.return_value = (1,)
        self.run_migration()
        calls = self.cursor.execute.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertIn("pg_advisory_xact_lock", calls[0].args[0])
        self.assertIn("CREATE TABLE IF NOT EXISTS", calls[1].args[0])
        self.assertIn("WHERE checksum=%s", calls[2].args[0])

    def test_new_schema_is_recorded_only_after_migration(self):
        self.cursor.fetchone.return_value = None
        self.run_migration()
        calls = self.cursor.execute.call_args_list
        self.assertIn("ALTER TABLE overtime.users", calls[3].args[0])
        self.assertIn("INSERT INTO overtime.coverage_schema_migrations", calls[-1].args[0])
        self.assertEqual(calls[2].args[1], calls[-1].args[1])
        self.assertEqual(len(calls[-1].args[1][0]), 64)
        self.connection.__exit__.assert_called_once_with(None, None, None)

    def test_failed_migration_propagates_and_does_not_record_success(self):
        self.cursor.fetchone.return_value = None
        error = psycopg.errors.LockNotAvailable("lock timeout")
        self.cursor.execute.side_effect = [None, None, None, error]
        with self.assertRaises(psycopg.errors.LockNotAvailable):
            self.run_migration()
        self.assertFalse(
            any(
                "INSERT INTO overtime.coverage_schema_migrations" in call.args[0]
                for call in self.cursor.execute.call_args_list
            )
        )
        self.assertIs(self.connection.__exit__.call_args.args[1], error)


if __name__ == "__main__":
    unittest.main()

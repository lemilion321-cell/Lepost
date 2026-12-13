import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

os.environ['DB_URL']='sqlite://'
os.environ['JWT_SECRET']='migration-tests-only'
from scripts import prepare_account_removal as migration


class AccountRemovalMigrationTests(unittest.TestCase):
    def fixture(self, columns=(), host='localhost'):
        connection=MagicMock()
        connection.execute.return_value.one.return_value=('fixture_db','public')
        fake_engine=MagicMock()
        fake_engine.dialect.name='postgresql'
        fake_engine.dialect.identifier_preparer.quote_identifier.side_effect=lambda value:'"'+value+'"'
        fake_engine.url=SimpleNamespace(host=host,port=5432)
        fake_engine.connect.return_value.__enter__.return_value=connection
        inspector=MagicMock()
        inspector.get_columns.return_value=[{'name':value} for value in columns]
        return fake_engine,inspector

    def test_missing_marker_is_added_only_after_fresh_backup(self):
        fake_engine,inspector=self.fixture()
        events=[]
        with patch.object(migration,'engine',fake_engine), patch.object(migration,'inspect',return_value=inspector), \
             patch.object(migration.os,'geteuid',return_value=0), \
             patch.object(migration.glob,'glob',return_value=['/usr/lib/postgresql/18/bin/pg_restore']), \
             patch.object(migration,'snapshot_current',side_effect=lambda *a:(events.append('backup') or Path('/tmp/fixture.dump'))), \
             patch.object(migration.subprocess,'run',side_effect=lambda *a,**kw:events.append(('sql',kw['input']))) as run:
            migration.main()
        self.assertEqual(events[0],'backup')
        self.assertIn('ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP',events[1][1])
        self.assertNotIn('DELETE',events[1][1]);self.assertNotIn('UPDATE',events[1][1])
        self.assertEqual(run.call_args.kwargs['input'].count('ALTER TABLE'),1)

    def test_repeated_preparation_does_not_change_schema_or_create_another_backup(self):
        fake_engine,inspector=self.fixture(columns=('id','deleted_at'))
        with patch.object(migration,'engine',fake_engine), patch.object(migration,'inspect',return_value=inspector), \
             patch.object(migration,'snapshot_current') as snapshot,patch.object(migration.subprocess,'run') as run:
            migration.main()
            snapshot.assert_not_called();run.assert_not_called()

    def test_failed_backup_prevents_schema_change(self):
        fake_engine,inspector=self.fixture()
        with patch.object(migration,'engine',fake_engine), patch.object(migration,'inspect',return_value=inspector), \
             patch.object(migration.os,'geteuid',return_value=0), \
             patch.object(migration.glob,'glob',return_value=['/usr/lib/postgresql/18/bin/pg_restore']), \
             patch.object(migration,'snapshot_current',side_effect=ValueError('Backup failed')), \
             patch.object(migration.subprocess,'run') as run:
            with self.assertRaises(ValueError):migration.main()
            run.assert_not_called()

    def test_remote_database_is_not_modified(self):
        fake_engine,inspector=self.fixture(host='remote.invalid')
        with patch.object(migration,'engine',fake_engine),patch.object(migration,'snapshot_current') as snapshot:
            with self.assertRaises(ValueError):migration.main()
            snapshot.assert_not_called()

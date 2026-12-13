import importlib.util
import json
import os
from pathlib import Path
import unittest

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'recovery-tests-only'
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.models import Account, Base, Log, Query, User, UserLicense, utcnow

spec = importlib.util.spec_from_file_location('query_incident_recovery', Path(__file__).resolve().parents[1] / 'scripts/recover_deleted_queries_dec13.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


def rows_fixture():
    targets = json.dumps([{'account_id': aid, 'content': 'Pesan 😀\n"quoted" \\ path'} for aid in sorted(recovery.EXPECTED_ACCOUNTS)], ensure_ascii=False)
    return {qid: {'id': str(qid), 'query_type':'bypass', 'bypass_data':targets,
                  'channel_id':str(100000+qid), 'channel_name':f'channel-{qid}', 'content':'Backup text',
                  'delay_min':'120', 'typing_sim':'t', 'status':'active',
                  'last_run':'2026-12-07 10:00:00', 'last_turn':'5'} for qid in recovery.EXPECTED_IDS}


def encode_copy(value):
    if value is None:
        return r'\N'
    return value.replace('\\', '\\\\').replace('\t', '\\t').replace('\n', '\\n').replace('\r', '\\r')


class QueryIncidentRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        with self.Session.begin() as db:
            db.add_all([User(id=1, username='owner', password_hash='test', is_admin=True),
                        User(id=2, username='customer', password_hash='test', is_admin=False)])
            db.flush()
            for aid in recovery.EXPECTED_ACCOUNTS:
                db.add(Account(id=aid, owner_id=1, label=f'Fixture {aid}', token_enc='never-a-real-token'))
            db.add(Account(id=15, owner_id=2, label='Other customer', token_enc='never-a-real-token'))
            db.add(UserLicense(user_id=1, expires_at=utcnow(), max_queries=125))
            db.add(Query(id=106, query_type='auto', bypass_data='[{"account_id":15}]', channel_id='123', content='Customer config', status='active'))
            db.flush()
            db.add(Log(query_id=106, level='SUCCESS', message='Existing log'))

    def tearDown(self):
        self.engine.dispose()

    def test_copy_parser_preserves_unicode_quotes_backslashes_and_newlines(self):
        rows = rows_fixture()
        columns = list(rows[24])
        sql = 'COPY public.queries (' + ', '.join(columns) + ') FROM stdin;\n'
        sql += '\n'.join('\t'.join(encode_copy(row[c]) for c in columns) for row in rows.values())
        sql += '\n\\.\n'
        self.assertEqual(recovery.parse_queries(sql), rows)
        self.assertEqual(recovery.decode_copy(r'\N'), None)
        self.assertEqual(recovery.decode_copy(r'\\N'), r'\N')

    def test_restore_is_stopped_idempotent_and_preserves_existing_data(self):
        rows = rows_fixture()
        with self.Session.begin() as db:
            db.add(Query(id=24, query_type='auto', channel_id='456', content='Existing replacement', status='active'))
        with self.Session.begin() as db:
            restored = recovery.restore_missing(db, rows)
            self.assertEqual(len(restored), 38)
        with self.Session.begin() as db:
            self.assertEqual(recovery.restore_missing(db, rows), [])
            self.assertEqual(db.get(Query, 24).content, 'Existing replacement')
            self.assertEqual(db.get(Query, 24).status, 'active')
            self.assertEqual(db.get(Query, 106).content, 'Customer config')
            self.assertEqual(db.get(Query, 106).status, 'active')
            self.assertEqual(db.query(Log).count(), 1)
            self.assertEqual(db.query(UserLicense).one().max_queries, 125)
            self.assertEqual(db.query(Account).count(), 7)
            for qid in restored:
                query = db.get(Query, qid)
                self.assertEqual(query.status, 'stopped')
                self.assertIsNone(query.last_run)
                self.assertEqual(query.last_turn, 0)
                self.assertEqual(query.delay_min, 120)
                self.assertTrue(query.typing_sim)
                self.assertEqual(query.bypass_data, rows[qid]['bypass_data'])

    def test_changed_account_owner_prevents_all_inserts(self):
        with self.Session.begin() as db:
            db.get(Account, 4).owner_id = 2
        with self.assertRaises(ValueError), self.Session.begin() as db:
            recovery.restore_missing(db, rows_fixture())
        with self.Session() as db:
            self.assertEqual(db.query(Query).count(), 1)

    def test_unreviewed_target_or_bad_data_prevents_all_inserts(self):
        for key, value in [('bypass_data', '[{"account_id":15}]'), ('delay_min','bad-number')]:
            with self.subTest(key=key):
                rows = rows_fixture()
                rows[62][key] = value
                with self.assertRaises(ValueError), self.Session.begin() as db:
                    recovery.restore_missing(db, rows)
                with self.Session() as db:
                    self.assertEqual(db.query(Query).count(), 1)

    def test_incomplete_backup_is_rejected(self):
        with self.assertRaises(ValueError):
            recovery.parse_queries('COPY public.queries (id) FROM stdin;\n24\n\\.\n')

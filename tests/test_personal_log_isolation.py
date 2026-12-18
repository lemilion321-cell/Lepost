import json
import os
import unittest

os.environ['DB_URL'] = 'sqlite://'
os.environ['JWT_SECRET'] = 'personal-log-tests-only'
os.environ['TOKEN_ENC_SECRET'] = 'personal-log-tests-only'

from app.api import admin_user_logs, get_logs
from app.models import Account, Base, Log, Query, SessionLocal, User, engine


class PersonalLogIsolationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        Base.metadata.create_all(engine)

    def setUp(self):
        self.db = SessionLocal()
        for table in reversed(Base.metadata.sorted_tables):
            self.db.execute(table.delete())
        self.db.commit()
        self.users = [User(username=name, password_hash='fixture', is_admin=admin)
                      for name, admin in [('owner', True), ('customer', False), ('other', False), ('empty-admin', True)]]
        self.db.add_all(self.users)
        self.db.flush()
        self.accounts = [Account(owner_id=u.id, label='same-label', token_enc='fictional')
                         for u in self.users[:3]]
        self.db.add_all(self.accounts)
        self.db.flush()
        for i, account in enumerate(self.accounts):
            self.add_query([account.id], f'private-{i}')
        self.add_query([self.accounts[0].id, self.accounts[1].id], 'mixed-owners')
        self.add_query([], 'unowned')
        self.add_query([99999], 'missing-account')
        malformed = Query(channel_id='123456', bypass_data='invalid-json')
        self.db.add(malformed)
        self.db.flush()
        self.db.add_all([Log(query_id=malformed.id, level='INFO', message='malformed'),
                         Log(query_id=None, level='INFO', message='global')])
        self.db.commit()

    def add_query(self, ids, message):
        q = Query(channel_id='123456', bypass_data=json.dumps([{'account_id': i} for i in ids]))
        self.db.add(q)
        self.db.flush()
        self.db.add(Log(query_id=q.id, level='INFO', message=message))

    def tearDown(self):
        self.db.close()

    def test_personal_logs_are_isolated_for_admin_and_customers(self):
        for i, user in enumerate(self.users[:3]):
            with self.subTest(user=user.username):
                self.assertEqual([r['message'] for r in get_logs(user=user, db=self.db)], [f'private-{i}'])

    def test_admin_without_accounts_cannot_see_customer_logs(self):
        self.assertEqual(get_logs(user=self.users[3], db=self.db), [])

    def test_admin_customer_inspection_remains_available(self):
        rows = admin_user_logs(self.users[2].id, user=self.users[0], db=self.db)
        self.assertEqual([r['message'] for r in rows], ['private-2'])

    def test_reading_logs_preserves_all_stored_records(self):
        before = [self.db.query(model).count() for model in (Account, Query, Log)]
        for user in self.users:
            get_logs(user=user, db=self.db)
        self.assertEqual([self.db.query(model).count() for model in (Account, Query, Log)], before)


if __name__ == '__main__':
    unittest.main()

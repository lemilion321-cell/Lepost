import unittest

from pydantic import ValidationError

from app.api import LoginIn, SignupIn


class SignupUsernameTests(unittest.TestCase):
    def test_new_usernames_with_whitespace_are_rejected(self):
        for username in ('tes 1', ' tes1', 'tes1 ', 'tes\t1', 'tes\u00a01'):
            with self.subTest(username=username), self.assertRaises(ValidationError):
                SignupIn(username=username, password='secret1', key='LP-TEST')

    def test_username_without_whitespace_is_accepted(self):
        signup = SignupIn(username='tes1', password='secret1', key='LP-TEST')
        self.assertEqual(signup.username, 'tes1')

    def test_existing_username_with_spaces_can_still_log_in(self):
        login = LoginIn(username='tes 1', password='secret1')
        self.assertEqual(login.username, 'tes 1')

"""A previous failure must not masquerade as fresh upstream evidence."""
import unittest
from app.discord_client import is_credential_rejection, is_access_blocked

class DenialProvenanceTests(unittest.TestCase):
    def test_cached_401_is_not_upstream_authentication_evidence(self):
        result={'error':401,'http_status':401,'source':'cache','auth_failure':False}
        self.assertFalse(is_credential_rejection(result))
        self.assertTrue(is_access_blocked(result))
    def test_bare_401_or_403_cannot_mark_a_credential_invalid(self):
        for result in [{'error':401},{'error':403},{'error':401,'auth_failure':True,'source':'cache'}]:
            self.assertFalse(is_credential_rejection(result))

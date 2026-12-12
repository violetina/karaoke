"""The services send their own OpenSearch login when one is rendered, and still work without (transition phase)."""
import os, unittest
from unittest import mock

from karaoke import osclient


class AuthTests(unittest.TestCase):
    def test_login_from_the_environment(self):
        with mock.patch.dict(os.environ, {"OPENSEARCH_USER": "karaoke_app", "OPENSEARCH_PASSWORD": "pw"}):
            self.assertEqual(osclient.auth(), ("karaoke_app", "pw"))

    def test_none_without_a_login_or_with_half_of_one(self):
        for env in ({}, {"OPENSEARCH_USER": "karaoke_app"}, {"OPENSEARCH_PASSWORD": "pw"}):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertIsNone(osclient.auth())

    def test_client_is_built_with_the_login(self):
        with mock.patch.dict(os.environ, {"OPENSEARCH_USER": "karaoke_app", "OPENSEARCH_PASSWORD": "pw"}), \
                mock.patch.object(osclient, "OpenSearch") as os_cls:
            osclient.client()
        self.assertEqual(os_cls.call_args.kwargs["http_auth"], ("karaoke_app", "pw"))


if __name__ == "__main__":
    unittest.main()

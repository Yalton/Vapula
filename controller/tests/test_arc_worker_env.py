import os
import unittest
from unittest.mock import patch

from fleet import isolation


class ArcWorkerEnvTests(unittest.TestCase):
    def test_unset_returns_empty_dict(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(isolation.arc_env(), {})

    def test_forwards_server_url_and_agent_token_never_admin_token(self):
        with patch.dict(
            os.environ,
            {
                "ARC_SERVER_URL": "http://192.168.50.212:8910",
                "ARC_AGENT_TOKEN": "arc_agent_secret_value_1234",
                "ARC_ADMIN_TOKEN": "arc_admin_secret_value_5678",
            },
            clear=True,
        ):
            env = isolation.arc_env()
            self.assertEqual(
                env,
                {
                    "ARC_SERVER_URL": "http://192.168.50.212:8910",
                    "ARC_AGENT_TOKEN": "arc_agent_secret_value_1234",
                },
            )
            self.assertNotIn("ARC_ADMIN_TOKEN", env)

    def test_launch_diagnostic_redacts_arc_agent_token(self):
        env = {
            "ARC_SERVER_URL": "http://192.168.50.212:8910",
            "ARC_AGENT_TOKEN": "arc_agent_secret_value_1234",
        }
        diag = isolation.launch_diagnostic("failed with arc_agent_secret_value_1234", env)
        self.assertNotIn("arc_agent_secret_value_1234", diag)
        self.assertIn("[redacted]", diag)


if __name__ == "__main__":
    unittest.main()

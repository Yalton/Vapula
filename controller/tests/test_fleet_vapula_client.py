"""fleet.vapula_client against a real Vapula App served on a socket (vap-nwzg.6)."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, patch

from fleet import broker_client, vapula_client
from vapula import config, server
from vapula.config import Config, Contact
from vapula.store import Store
from settings_fixture import SAMPLE, write_settings
from test_vapula_jobapi import OTHER_TOKEN, TOKEN, client


class MessengerClientTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        no_broker = patch.object(broker_client, "SOCKET", root / "no-broker.sock")
        no_broker.start()
        self.addCleanup(no_broker.stop)
        self.store = Store(root / "m.db")
        cfg = Config((Contact("local", "Local", "local", None, ("tickets", "direct")),
                      Contact("claude", "Claude", "frontier", "claude", ("direct",)),
                      Contact("frontier", "Frontier", "frontier", None, ("tickets",))),
                     (), config.hash_password("pw"), 2,
                     api_clients=(client("fleet", contacts=("local", "claude", "frontier")),
                                  client("other", OTHER_TOKEN)))
        self.engine = MagicMock()
        self.engine.post_message.return_value = "delivered"
        app = server.App(cfg, self.store, self.engine, wake=threading.Event(), ui_dir=None,
                         can_write=lambda repo: True)
        app.settings_path = root / "fleet.json"
        write_settings(app.settings_path)
        ready = []
        thread = threading.Thread(target=server.serve, args=(app, "127.0.0.1", 0, ready.append), daemon=True)
        thread.start()
        while not ready:
            time.sleep(0.01)
        self.addCleanup(ready[0].server_close)
        self.addCleanup(ready[0].shutdown)
        self.token = root / "vapula-token"
        self.token.write_text(TOKEN + "\n")
        for name, value in (("URL", f"http://127.0.0.1:{ready[0].server_address[1]}"),
                            ("TOKEN_FILE", self.token)):
            patcher = patch.object(vapula_client, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_caller_may_wait_less_than_the_default(self):
        # vap-ec0r.6 review: track record reporting waits at most a few seconds on Vapula.
        seen = []
        real = vapula_client.urllib.request.urlopen

        def urlopen(request, timeout):
            seen.append(timeout)
            return real(request, timeout=timeout)
        with patch.object(vapula_client.urllib.request, "urlopen", side_effect=urlopen):
            vapula_client.call("GET", "/api/v1/track-record")
            vapula_client.call("GET", "/api/v1/track-record", timeout=5)
        self.assertEqual(seen, [vapula_client.TIMEOUT, 5])

    def create(self, ref="fleet-vap-reporting-1", **overrides):
        args = {"repo": "yalt/lab", "instruction": "Work these beads.", "team": SAMPLE["team"],
                "standing_team_id": "reporting", "client_ref": ref, **overrides}
        return vapula_client.create_team_job(**args)

    def test_a_team_job_is_created_once_per_client_ref(self):
        job, created = self.create()
        self.assertTrue(created)
        row = self.store.thread(job["id"])
        self.assertEqual((row["kind"], row["repo"], row["api_client"], row["client_ref"]),
                         ("team", "yalt/lab", "fleet", "fleet-vap-reporting-1"))
        self.assertEqual((job["team"], job["state"], job["done"]), (SAMPLE["team"], "queued", False))
        again, created = self.create()
        self.assertEqual((again["id"], created), (job["id"], False))
        self.assertEqual(vapula_client.job(job["id"])["id"], job["id"])

    def test_a_message_reaches_the_job(self):
        job, _ = self.create()
        self.assertEqual(vapula_client.post_message(job["id"], "Add vap-9 to the plan."),
                         {"ok": True, "result": "delivered"})
        self.engine.post_message.assert_called_once_with(job["id"], "Add vap-9 to the plan.")

    def test_a_finished_job_refuses_messages(self):
        job, _ = self.create()
        self.store.set_state(job["id"], "merged")
        with self.assertRaises(vapula_client.Refused) as caught:
            vapula_client.post_message(job["id"], "late")
        self.assertEqual((caught.exception.status, caught.exception.message), (409, "this job has finished"))

    def test_a_bad_request_is_refused_with_messengers_reason(self):
        for overrides, status in (({"team": {**SAMPLE["team"], "lead": "ghost"}}, 400),
                                  ({"repo": "elsewhere/lab"}, 400), ({"standing_team_id": "Bad Name"}, 400)):
            with self.subTest(overrides=overrides), self.assertRaises(vapula_client.Refused) as caught:
                self.create(ref=f"r-{status}-{len(str(overrides))}", **overrides)
            self.assertEqual(caught.exception.status, status)
            self.assertTrue(caught.exception.message)
        with self.assertRaises(vapula_client.Refused) as caught:
            vapula_client.job("t-missing")
        self.assertEqual(caught.exception.status, 404)

    def test_another_clients_job_reads_as_missing(self):
        job, _ = self.create()
        self.token.write_text(OTHER_TOKEN)
        with self.assertRaises(vapula_client.Refused) as caught:
            vapula_client.job(job["id"])
        self.assertEqual(caught.exception.status, 404)

    def test_no_token_or_no_messenger_is_unavailable_not_refused(self):
        self.token.unlink()
        with self.assertRaisesRegex(vapula_client.Unavailable, "no Vapula token"):
            vapula_client.job("t-1")
        self.token.write_text("  \n")
        with self.assertRaisesRegex(vapula_client.Unavailable, "is empty"):
            vapula_client.job("t-1")
        self.token.write_text(TOKEN)
        with closing(socket.socket()) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with patch.object(vapula_client, "URL", f"http://127.0.0.1:{port}"), \
                self.assertRaisesRegex(vapula_client.Unavailable, "unreachable"):
            vapula_client.job("t-1")

    def test_a_wrong_token_is_refused(self):
        self.token.write_text("vap_wrong")
        with self.assertRaises(vapula_client.Refused) as caught:
            vapula_client.job("t-1")
        self.assertEqual(caught.exception.status, 401)


if __name__ == "__main__":
    unittest.main()

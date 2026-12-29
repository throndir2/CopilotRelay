import hashlib
import runpy
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import connector
import server


class Enrollment(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(server, "KEYS", Path(temp.name)))
        self.enterContext(patch.object(server, "ADMIN", "DESK"))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(server.SCHEMA)
        self.clock = self.enterContext(patch("server.time.time", return_value=100))
        self.args = dict(machine="TEST", digest="a"*64, code="B"*24)

    def issue(self, issuer="DESK"):
        with self.db:
            return server.operate(self.db, issuer, "invite", dict(
                machine="TEST", digest=hashlib.sha256(self.args["code"].encode()).hexdigest()))

    def redeem(self, **changes):
        with self.db:
            return server.register(self.db, {**self.args, **changes})

    def test_single_use(self):
        with self.assertRaises(ValueError):
            self.issue("OTHER")
        self.assertEqual(self.issue()["expires"], 400)
        with self.assertRaises(ValueError):
            self.redeem(machine="OTHER")
        with self.assertRaises(ValueError):
            self.redeem(code="F"*24)
        self.clock.return_value = 399
        self.assertEqual(self.redeem(), {"machine": "TEST"})
        with self.assertRaises(ValueError):
            self.redeem(digest="f"*64)
        with self.assertRaises(ValueError):
            self.issue()
        self.assertEqual(server.credential(self.db, "TEST"), self.args["digest"])

    def test_expiry(self):
        self.issue()
        self.clock.return_value = 400
        with self.assertRaises(ValueError):
            self.redeem()
        self.assertIsNone(server.credential(self.db, "TEST"))

    def test_dashboard_pairing(self):
        with self.assertRaises(ValueError), self.db:
            server.operate(self.db, "OTHER", "pair", {"machine": "TEST"})
        with self.db:
            result = server.operate(self.db, "DESK", "pair", {"machine": "TEST"})
        self.assertRegex(result["code"], r"^(?:[0-9A-F]{4}-){3}[0-9A-F]{4}$")
        self.args["code"] = result["code"].replace("-", "")
        self.redeem()
        with self.assertRaises(ValueError):
            self.redeem()


class Messages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(server, "KEYS", Path(temp.name)))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(server.SCHEMA)
        self.db.execute("INSERT INTO devices VALUES('TEST','x')")
        self.db.commit()

    def call(self, op, machine="TEST", **args):
        with self.db:
            return server.operate(self.db, machine, op, dict(args, session="s"))

    def send(self, body, nonce="n"):
        return self.call("send", "DESK", to="TEST/s", nonce=nonce, body=body)

    def test_body(self):
        limit = connector.tool("send")["inputSchema"]["properties"]["body"]["maxLength"]
        body = "one\n\ttwo".ljust(limit, "x")
        self.send(body)
        self.assertEqual(self.call("inbox")["messages"][0]["body"], body)
        with self.assertRaisesRegex(ValueError, f"{limit+1} characters; the limit is {limit}"):
            self.send(body + "x", "long")
        with self.assertRaisesRegex(ValueError, "control character"):
            self.send("a\x1bb", "control")

    def test_inbox_batches_large_mail(self):
        ids = [self.send("x"*server.BODY_LIMIT, str(i))["id"] for i in range(3)]
        self.assertEqual([m["id"] for m in self.call("inbox")["messages"]], ids[:2])
        self.assertEqual([m["id"] for m in self.call("inbox")["messages"]], ids[2:])


class Waiting(unittest.TestCase):
    def setUp(self):
        script = Path(__file__).with_name("skills") / "copilot-relay" / "scripts" / "wait_mail.py"
        self.wait = runpy.run_path(str(script))["wait"]
        self.now = 0
        self.enterContext(patch("time.time", side_effect=lambda: self.now))
        self.enterContext(patch("time.sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.now += seconds

    def test_survives_outage_until_mail(self):
        mail = {"messages": [{"id": 1}]}
        read = Mock(side_effect=[OSError("offline"), ValueError("Storage unavailable"), {"messages": []}, mail])
        self.assertEqual(self.wait(read, 5, 30), mail)
        self.assertEqual(self.now, 90)

    def test_stops_at_limit_or_rejection(self):
        self.assertTrue(self.wait(lambda: {"messages": []}, 1, 30)["expired"])
        self.assertEqual(self.now, 60)
        with self.assertRaisesRegex(ValueError, "Authentication"):
            self.wait(Mock(side_effect=ValueError("Authentication required")), 1, 30)

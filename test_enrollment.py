import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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

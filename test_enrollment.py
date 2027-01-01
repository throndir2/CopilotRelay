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

    def test_github_owner_can_join(self):
        self.enterContext(patch.object(server, "GITHUB", "Owner"))
        args = dict(machine="TEST", digest="a"*64, gist="b"*32)
        def gist(owner="owner", text=f"copilot-relay TEST {'a'*64}", created="1970-01-01T00:01:00Z"):
            return {"owner": {"login": owner}, "created_at": created, "files": {server.GIST_FILE: {"content": text}}}
        fetch = self.enterContext(patch.object(server, "fetch_gist", return_value=gist()))
        server.check_owner(args)
        for bad in (gist(owner="other"), gist(text=f"copilot-relay OTHER {'a'*64}"), dict(gist(), owner=None),
                    gist(text=f"copilot-relay TEST {'c'*64}"), gist(created="1969-12-31T23:50:00Z")):
            fetch.return_value = bad
            with self.assertRaises(ValueError):
                server.check_owner(args)
        with self.db:
            server.join(self.db, args)
        with self.assertRaisesRegex(ValueError, "already enrolled"), self.db:
            server.join(self.db, dict(args, digest="c"*64))
        self.assertEqual(server.credential(self.db, "TEST"), "a"*64)
        with patch.object(server, "GITHUB", ""), self.assertRaisesRegex(ValueError, "not configured"):
            server.check_owner(args)

    def test_remove_includes_legacy_computers(self):
        (server.KEYS / "TEST.sha256").write_text("d"*64)
        (server.KEYS / "DESK.sha256").write_text("e"*64)
        for issuer, target in (("TEST", "DESK"), ("DESK", "DESK")):
            with self.assertRaises(ValueError), self.db:
                server.operate(self.db, issuer, "remove", {"machine": target})
        with self.db:
            server.operate(self.db, "DESK", "remove", {"machine": "TEST"})
        self.assertIsNone(server.credential(self.db, "TEST"))
        self.assertEqual([c["machine"] for c in server.computers(self.db)], ["DESK"])
        with self.db:
            server.join(self.db, dict(machine="TEST", digest="a"*64))
        self.assertEqual(server.credential(self.db, "TEST"), "a"*64)


class Messages(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(server, "KEYS", Path(temp.name)))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(server.SCHEMA)
        self.db.execute("INSERT INTO devices(machine,digest) VALUES('TEST','x')")
        self.db.commit()

    def call(self, op, machine="TEST", session="s", **args):
        with self.db:
            return server.operate(self.db, machine, op, dict(args, session=session))

    def send(self, body, nonce="n"):
        return self.call("send", "DESK", to="TEST/s", nonce=nonce, body=body)

    def test_fleet_separates_samples_versions_and_watcher_from_heartbeat(self):
        with patch("server.time.time", return_value=1000) as clock:
            self.call("installed", client_version=connector.VERSION)
            self.call("presence", project="demo", mode="reserve", status="waiting", cpu=18, ram_mb=4321)
            self.call("presence", session="other", project="other", status="active")
            self.call("claim", resource="global/demo")
            self.call("inbox", watcher="first", seconds=60)
            with self.assertRaisesRegex(ValueError, "Another watcher"):
                self.call("inbox", watcher="second", seconds=60)
            result = self.call("fleet", project="demo", client_version=connector.VERSION)
            self.assertEqual(len(result["peers"]), 1)
            self.assertEqual(result["peers"][0]["mode"], "reserve")
            self.assertTrue(result["peers"][0]["listening"])
            self.assertEqual(result["machines"][0]["update"], "current")
            self.assertIsNone(result["machines"][0]["gpu"])
            self.assertEqual(result["machines"][0]["sampled"], 1000)
            clock.return_value = 1180
            self.assertEqual(self.call("fleet", project="demo")["peers"], [])
            self.assertEqual(len(self.call("fleet", project="demo")["claims"]), 1)
            self.call("heartbeat")
            peer = self.call("fleet", machine="TEST")["peers"][0]
            self.assertEqual(peer["last_read"], 1000)
            self.assertFalse(peer["listening"])
            self.call("inbox", watcher="second", seconds=60)
            self.assertFalse(self.call("unwatch", watcher="first")["stopped"])
            self.call("presence", status="blocked")
            with self.assertRaisesRegex(ValueError, "presence"):
                self.call("inbox", watcher="second", seconds=60)

    def test_group_receipts_and_partial_ack(self):
        self.db.execute("INSERT INTO devices(machine,digest) VALUES('DESK','y')")
        self.db.commit()
        targets = ["TEST/s", "DESK/lead"]
        group = self.call("multicast", "DESK", targets=targets, nonce="group", body="status")
        self.assertEqual(group, self.call("multicast", "DESK", targets=targets[::-1], nonce="group", body="status"))
        with self.assertRaises(ValueError):
            self.call("multicast", "DESK", targets=targets[:1], nonce="group", body="status")
        other, mine = [m["id"] for m in group["messages"]]
        reply = self.call("send", to="DESK/s", nonce="answer", body="ready", reply_to=mine)
        outcomes = self.call("batch_ack", ids=[other, mine, mine])["outcomes"]
        self.assertIn("error", outcomes[0])
        self.assertEqual(outcomes[1:], [{"acknowledged": mine}]*2)
        for i in range(51):
            self.send("later", nonce=str(i))
        receipts = self.call("sent", "DESK", nonce="group")["messages"]
        self.assertEqual(len(receipts), 2)
        self.assertEqual(receipts[0]["replies"], [reply["id"]])
        self.assertIsNone(receipts[1]["ack"])
        self.assertEqual(self.call("sent", "DESK", id=mine)["messages"], receipts[:1])
        self.assertEqual(self.call("sent", id=mine)["messages"], [])

    def test_reservations_dependencies_and_recovery(self):
        def job(action, machine="TEST", **args):
            return self.call("backlog", machine, action=action, project="demo", **args)
        job("add", task="last", dependencies=["first"])
        job("add", task="paused", state="held")
        job("add", task="first")
        with patch("server.time.time", return_value=1000) as clock:
            first = job("next", "DESK")
            self.assertEqual(first["task"], "first")
            self.assertFalse(job("next")["acquired"])
            self.call("presence", "DESK", status="active")
            clock.return_value = 1901
            self.assertFalse(job("next")["acquired"])
            self.call("heartbeat", "DESK")
            with self.assertRaises(ValueError):
                job("recover", task="first", generation=1, confirmed_stopped=True)
            clock.return_value += 160
            job("recover", task="first", generation=1, confirmed_stopped=True)
            self.assertEqual(job("next", "DESK")["generation"], 2)
            with self.assertRaises(ValueError):
                job("update", "DESK", task="first", generation=1, state="completed")
            job("update", "DESK", task="first", generation=2, state="completed",
                revision="abc", result="ready", artifact="private:build", checksum="a"*64)
            self.assertEqual(job("history", task="first")["events"][-1]["result"], "ready")
            self.assertEqual(job("next")["task"], "last")
            self.assertFalse(job("next", "DESK")["acquired"])

    def test_handoff_is_atomic_with_notification(self):
        args = dict(task="one", project="demo")
        self.call("backlog", "DESK", action="add", **args)
        self.call("backlog", "DESK", action="next", project="demo")
        with self.assertRaises(ValueError):
            self.call("backlog", "DESK", action="handoff", generation=1, to="TEST/s", artifact="file", **args)
        self.assertFalse(self.call("inbox")["messages"])
        self.call("backlog", "DESK", action="handoff", generation=1, to="TEST/s", **args)
        self.assertEqual(len(self.call("inbox")["messages"]), 1)
        self.assertEqual(self.call("backlog", action="next", project="demo")["generation"], 2)
        with self.assertRaises(ValueError):
            self.call("backlog", "DESK", action="renew", generation=1, **args)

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

    def test_request_has_one_taker_and_returns_after_silence(self):
        clock = self.enterContext(patch("server.time.time", return_value=1000))
        job = dict(to="TEST/*", nonce="job", body="Render it")
        rid = self.call("send", "DESK", **job)["id"]
        listed = self.call("inbox", session="late")["requests"]
        self.assertEqual([(r["id"], r["preview"]) for r in listed], [(rid, "Render it")])
        self.assertEqual(self.call("take", session="late", id=rid)["body"], "Render it")
        self.assertFalse(self.call("take", session="other", id=rid)["taken"])
        self.assertEqual(self.call("inbox", session="other")["requests"], [])
        self.assertEqual(self.call("send", "DESK", **job)["id"], rid)
        with self.assertRaises(ValueError):
            self.call("ack", "DESK", id=rid)
        clock.return_value = 1800
        self.call("heartbeat", session="late")
        clock.return_value = 2600
        self.assertFalse(self.call("take", session="other", id=rid)["taken"])
        clock.return_value = 2700
        self.assertEqual(self.call("take", session="other", id=rid)["previous_taker"], "TEST/late")
        with self.assertRaises(ValueError):
            self.call("ack", session="late", id=rid)
        self.call("ack", session="other", id=rid)
        self.assertFalse(self.call("take", session="late", id=rid)["taken"])
        self.assertIn("I took request", self.call("inbox", "DESK")["messages"][0]["body"])

    def test_request_can_be_returned_or_withdrawn(self):
        rid = self.call("send", "DESK", to="TEST/*", nonce="job", body="Render it")["id"]
        self.call("take", id=rid)
        self.assertTrue(self.call("take", id=rid, release=True)["released"])
        self.assertEqual(self.call("inbox")["requests"][0]["previous_taker"], "TEST/s")
        self.call("ack", "DESK", id=rid)
        self.assertEqual(self.call("inbox")["requests"], [])

    def test_conversation_closes_only_when_both_agree(self):
        self.db.execute("INSERT INTO devices(machine,digest) VALUES('DESK','x')")
        self.db.commit()
        talk = lambda machine, action, **args: self.call("conversation", machine, action=action, **args)
        cid = talk("DESK", "open", to="TEST/s", topic="Hair")["id"]
        self.assertEqual(talk("DESK", "open", to="TEST/s", topic="Hair")["id"], cid)
        with self.assertRaises(ValueError):
            talk("DESK", "accept", id=cid)
        self.assertEqual(talk("TEST", "accept", id=cid)["state"], "open")
        mid = self.send("Last result")["id"]
        self.assertEqual(talk("DESK", "close", id=cid)["state"], "closing")
        self.assertEqual(talk("DESK", "close", id=cid)["state"], "closing")
        with self.assertRaisesRegex(ValueError, f"message {mid}"):
            talk("TEST", "close", id=cid)
        self.assertEqual(talk("TEST", "keep", id=cid)["state"], "open")
        self.call("ack", id=mid)
        talk("TEST", "close", id=cid)
        self.assertTrue(self.call("inbox", "DESK")["conversations"][0]["your_answer_needed"])
        self.assertEqual(talk("DESK", "close", id=cid)["state"], "closed")
        self.assertEqual(self.call("inbox")["conversations"], [])

    def test_conversation_time_limit(self):
        self.db.execute("INSERT INTO devices(machine,digest) VALUES('DESK','x')")
        self.db.commit()
        clock = self.enterContext(patch("server.time.time", return_value=1000))
        cid = self.call("conversation", action="open", to="DESK/s", topic="Hair", hours=1)["id"]
        clock.return_value = 4600
        self.assertEqual(self.call("inbox", "DESK")["conversations"], [])
        with self.assertRaisesRegex(ValueError, "expired"):
            self.call("conversation", "DESK", action="accept", id=cid)

    def test_conversation_ends_when_quiet(self):
        self.db.execute("INSERT INTO devices(machine,digest) VALUES('DESK','x')")
        self.db.commit()
        clock = self.enterContext(patch("server.time.time", return_value=0))
        talk = lambda machine, action, **args: self.call("conversation", machine, action=action, **args)
        cid = talk("DESK", "open", to="TEST/s", topic="Hair", quiet_minutes=120)["id"]
        self.assertIn("120 minutes", self.call("inbox")["messages"][0]["body"])
        self.assertEqual(talk("TEST", "accept", id=cid, quiet_minutes=30)["quiet_minutes"], 30)
        self.assertIn("30 minutes", self.call("inbox", "DESK")["messages"][0]["body"])
        clock.return_value = 1700
        self.send("Progress")
        clock.return_value = 3400
        talk("DESK", "keep", id=cid)
        clock.return_value = 5100
        inbox = self.call("inbox")
        self.assertEqual([m["body"] for m in inbox["messages"] if m["sent"] == 3400], [])
        self.assertEqual(inbox["conversations"][0]["ends_without_contact"], 5200)
        clock.return_value = 5200
        self.assertEqual(self.call("inbox")["conversations"], [])
        with self.assertRaisesRegex(ValueError, "quiet"):
            talk("DESK", "keep", id=cid)
        self.assertNotEqual(talk("DESK", "open", to="TEST/s", topic="Hair")["id"], cid)

    def test_upgrade_keeps_older_conversations(self):
        self.db.executescript("""DROP TABLE conversations; CREATE TABLE conversations(
            id INTEGER PRIMARY KEY, opener TEXT, partner TEXT, topic TEXT, state TEXT, turn TEXT, expires INTEGER);
            INSERT INTO conversations VALUES(2,'TEST/s','DESK/s','Old','requested','DESK/s',9999999999);""")
        server.prepare(self.db)
        server.prepare(self.db)
        self.db.commit()
        self.assertEqual(self.call("conversation", "DESK", action="accept", id=2)["state"], "open")
        self.assertIsNone(self.call("inbox")["conversations"][0]["quiet_minutes"])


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
        self.assertEqual(self.wait(read, 5, 30)["messages"], mail["messages"])
        self.assertEqual(self.now, 90)

    def test_resume_uses_original_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            script = Path(__file__).with_name("skills") / "copilot-relay" / "scripts" / "wait_mail.py"
            main = runpy.run_path(str(script))["main"]
            main.__globals__["ROOT"] = root
            profile = root / "synthetic.json"
            profile.write_text("{}")
            self.enterContext(patch.object(connector, "PROFILE", profile))
            self.enterContext(patch("sys.path", []))
            self.enterContext(patch("sys.dont_write_bytecode", True))
            self.enterContext(patch("builtins.print"))
            request = self.enterContext(patch.object(connector, "request", return_value={"messages": []}))
            with patch("sys.argv", ["wait", "test", "--minutes", "1"]), patch("time.sleep", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    main()
            self.now = 30
            with patch("sys.argv", ["wait", "test", "--resume"]):
                main()
            self.assertEqual(self.now, 60)
            self.assertEqual(request.call_args.args[1], "unwatch")
            self.assertFalse(list(root.glob("wait-*.json")))

    def test_update_preserves_registration_and_refuses_old_server(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            root = home / "tools"
            root.mkdir()
            script = root / "connector.py"
            script.write_bytes(b"old")
            profile = root / "synthetic.json"
            profile.write_bytes(b"{}")
            config = home / "mcp-config.json"
            config.write_bytes(b"unchanged")
            self.enterContext(patch.multiple(connector, HOME=home, ROOT=root, PROFILE=profile, SKILL={"SKILL.md": "new"}))
            self.enterContext(patch("builtins.print"))
            request = self.enterContext(patch.object(connector, "request", return_value={"server": "old"}))
            with self.assertRaises(ValueError):
                connector.install(update=True)
            self.assertEqual(script.read_bytes(), b"old")
            request.return_value = {"server": connector.VERSION, "machine": "TEST"}
            connector.install(update=True)
            self.assertEqual(script.read_bytes(), Path(connector.__file__).read_bytes())
            self.assertEqual(config.read_bytes(), b"unchanged")
            self.assertEqual(profile.read_bytes(), b"{}")
            self.assertEqual(request.call_args.args[1], "installed")

    def test_stops_at_limit_or_rejection(self):
        self.assertTrue(self.wait(lambda: {"messages": []}, 1, 30)["expired"])
        self.assertEqual(self.now, 60)
        with self.assertRaisesRegex(ValueError, "Authentication"):
            self.wait(Mock(side_effect=ValueError("Authentication required")), 1, 30)

    def test_requests_and_ended_conversations(self):
        request = {"messages": [], "requests": [{"id": 5}]}
        self.assertEqual(self.wait(lambda: request, 1, 30)["requests"], [{"id": 5}])
        self.assertTrue(self.wait(lambda: request, 1, 30, ["5"])["expired"])
        read = Mock(side_effect=[{"messages": [], "conversations": [{}]}, {"messages": [], "conversations": []}])
        self.assertTrue(self.wait(read, 5, 30)["conversations_ended"])

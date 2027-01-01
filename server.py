import base64
import hashlib
import hmac
import html
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import ssl
import time
import urllib.error
import urllib.request
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DB = "/data/relay.sqlite"
KEYS = Path("/keys")
ADMIN = os.environ.get("RELAY_ADMIN", "")
NETWORK = ipaddress.ip_network(os.environ.get("RELAY_NETWORK", "127.0.0.0/8"))
GITHUB = os.environ.get("RELAY_GITHUB", "")  # Computers signed in to this account can join without a code.
GIST_FILE = "copilot-relay.txt"
INSTALLER = Path("/Install-CopilotRelay.py")
BODY_LIMIT = 16384
INBOX_LIMIT = 32768  # Body characters per read. Later mail stays queued.
REQUEST_LIMIT = 262144  # Fits a full body when JSON escapes each character as a 12-byte pair.
TAKE_SECONDS = 900  # A taker without contact for this time loses the request.
REQUEST_DAYS = 7
PREVIEW = 500
QUIET_MINUTES = 60
ID = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}"
VERSION = "2.0"
FEATURES = ["fleet", "watch", "batch_ack", "multicast", "backlog", "handoff"]
SCHEMA = """
CREATE TABLE IF NOT EXISTS clients(machine TEXT PRIMARY KEY, version TEXT, seen INTEGER);
CREATE TABLE IF NOT EXISTS installations(machine TEXT PRIMARY KEY, installed TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS samples(machine TEXT PRIMARY KEY, sampled INTEGER, cpu INTEGER,
 gpu INTEGER, ram_mb INTEGER, vram_mb INTEGER);
CREATE TABLE IF NOT EXISTS activity(address TEXT PRIMARY KEY, project TEXT, mode TEXT, version TEXT);
CREATE TABLE IF NOT EXISTS listeners(address TEXT PRIMARY KEY, last_read INTEGER, watcher TEXT, until INTEGER);
CREATE TABLE IF NOT EXISTS replies(original INTEGER, reply INTEGER PRIMARY KEY);
CREATE INDEX IF NOT EXISTS reply_thread ON replies(original);
CREATE TABLE IF NOT EXISTS batches(sender TEXT, nonce TEXT, targets TEXT, PRIMARY KEY(sender,nonce));
CREATE TABLE IF NOT EXISTS jobs(project TEXT, task TEXT, creator TEXT, dependencies TEXT,
 state TEXT, owner TEXT, expires INTEGER, generation INTEGER, PRIMARY KEY(project,task));
CREATE TABLE IF NOT EXISTS events(project TEXT, task TEXT, actor TEXT, at INTEGER,
 state TEXT, revision TEXT, result TEXT, artifact TEXT, checksum TEXT, owner TEXT, generation INTEGER);
CREATE TABLE IF NOT EXISTS invitations(machine TEXT PRIMARY KEY, digest TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS devices(
 machine TEXT PRIMARY KEY, digest TEXT, added INTEGER DEFAULT 0, via TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS peers(
 address TEXT PRIMARY KEY, status TEXT, summary TEXT, artifact TEXT, seen INTEGER);
CREATE TABLE IF NOT EXISTS claims(
 resource TEXT PRIMARY KEY, owner TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS mail(
 id INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, nonce TEXT, body TEXT,
 artifact TEXT, sent INTEGER, ack INTEGER, leased INTEGER DEFAULT 0,
 UNIQUE(sender,nonce));
CREATE TABLE IF NOT EXISTS takes(mail INTEGER PRIMARY KEY, taker TEXT, seen INTEGER);
CREATE TABLE IF NOT EXISTS conversations(
 id INTEGER PRIMARY KEY, opener TEXT, partner TEXT, topic TEXT, state TEXT, turn TEXT, expires INTEGER,
 quiet INTEGER DEFAULT 0, last INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS pending ON mail(recipient,ack,leased);
"""


def prepare(db):
    db.executescript(SCHEMA)
    # Conversations from before the quiet limit keep quiet=0, which means no limit.
    for table, name, kind in (("conversations", "quiet", "INTEGER DEFAULT 0"), ("conversations", "last", "INTEGER DEFAULT 0"),
                              ("devices", "added", "INTEGER DEFAULT 0"), ("devices", "via", "TEXT DEFAULT ''")):
        if name not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")


def field(args, key, pattern=ID, default=None):
    value = args.get(key, default)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid " + key)
    return value


def message_body(args):
    value = args.get("body")
    if not isinstance(value, str) or not value:
        raise ValueError("Body must be non-empty text")
    value = value.replace("\r\n", "\n")
    if len(value) > BODY_LIMIT:
        raise ValueError(f"Body is {len(value)} characters; the limit is {BODY_LIMIT}")
    if re.search(r"[\x00-\x08\x0b-\x1f]", value):
        raise ValueError("Body has a control character; only line breaks and tabs are allowed")
    return value


def credential(db, machine):
    # A row wins over a legacy key file. An empty digest marks a removed legacy computer.
    row = db.execute("SELECT digest FROM devices WHERE machine=?", (machine,)).fetchone()
    if row:
        return row[0] or None
    key = KEYS / (machine + ".sha256")
    return key.read_text().strip() if key.is_file() else None


def computers(db):
    found = {p.stem: {"machine": p.stem, "added": 0, "via": ""} for p in KEYS.glob("*.sha256")}
    for name, digest, added, via in db.execute("SELECT machine,digest,added,via FROM devices").fetchall():
        found.pop(name, None)
        if digest:
            found[name] = {"machine": name, "added": added, "via": via}
    return [found[name] for name in sorted(found)]


def add_device(db, machine, digest, via):
    db.execute("INSERT OR REPLACE INTO devices(machine,digest,added,via) VALUES(?,?,?,?)",
               (machine, digest, int(time.time()), via))
    return {"machine": machine}


def register(db, args):
    target = field(args, "machine", r"[A-Z0-9][A-Z0-9_.-]{0,95}")
    digest = field(args, "digest", "[0-9a-f]{64}")
    code = field(args, "code", "(?:[0-9A-F]{16}|[0-9A-F]{24})")
    db.execute("BEGIN IMMEDIATE")
    consumed = db.execute("DELETE FROM invitations WHERE machine=? AND digest=? AND expires>?",
                          (target, hashlib.sha256(code.encode()).hexdigest(), int(time.time())))
    if not consumed.rowcount or credential(db, target):
        raise ValueError("Invalid, expired or used invitation")
    return add_device(db, target, digest, "code")


def fetch_gist(gist):
    call = urllib.request.Request("https://api.github.com/gists/" + gist, headers={
        "User-Agent": "copilot-relay", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(call, timeout=5) as response:
            return json.loads(response.read(1000000))
    except urllib.error.HTTPError as exc:
        raise ValueError("GitHub proof not found" if exc.code == 404 else
                         f"GitHub refused the check (HTTP {exc.code}). Try again later") from exc
    except OSError as exc:
        raise ValueError("Relay cannot reach GitHub") from exc


def check_owner(args):
    """Accept a fresh gist of the owner that names this computer and the hash of its new credential."""
    if not GITHUB:
        raise ValueError("GitHub pairing is not configured")
    target = field(args, "machine", r"[A-Z0-9][A-Z0-9_.-]{0,95}")
    digest = field(args, "digest", "[0-9a-f]{64}")
    gist = fetch_gist(field(args, "gist", "[0-9a-f]{20,64}"))
    if ((gist.get("owner") or {}).get("login") or "").lower() != GITHUB.lower():
        raise ValueError("This GitHub account cannot join this Relay")
    text = (gist["files"].get(GIST_FILE) or {}).get("content")
    age = time.time() - datetime.fromisoformat(gist["created_at"].replace("Z", "+00:00")).timestamp()
    if text != f"copilot-relay {target} {digest}" or abs(age) > 300:
        raise ValueError("GitHub proof does not match this computer or is too old")


def join(db, args):
    """Add a computer after check_owner accepted the same arguments."""
    db.execute("BEGIN IMMEDIATE")
    if credential(db, args["machine"]):
        raise ValueError("Machine already enrolled. Remove it in the dashboard first")
    return add_device(db, args["machine"], args["digest"], "GitHub")


def number(args, key, low, high, default=None):
    value = args.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Invalid {key}: use a whole number from {low} to {high}")
    return value


def notify(db, sender, recipient, kind, body, now):
    """Queue a notice as ordinary mail, so that older clients also receive it. The colon keeps its nonce unique."""
    db.execute("INSERT INTO mail(sender,recipient,nonce,body,artifact,sent) VALUES(?,?,?,?,'',?)",
               (sender, recipient, f"{kind}:{secrets.token_hex(8)}", body, now))


def open_requests(db, me, now):
    """List requests to this computer that no live session has taken. The list does not reserve them."""
    rows = db.execute("""SELECT mail.*, taker FROM mail LEFT JOIN takes ON takes.mail=mail.id
                         WHERE recipient=? AND ack IS NULL AND sender!=? AND sent>?
                         AND (taker IS NULL OR seen<=?) ORDER BY id LIMIT 25""",
                      (me.split("/")[0] + "/*", me, now-REQUEST_DAYS*86400, now-TAKE_SECONDS))
    return [dict(id=r["id"], sender=r["sender"], sent=r["sent"], artifact=r["artifact"],
                 preview=r["body"][:PREVIEW], characters=len(r["body"]), previous_taker=r["taker"]) for r in rows]


def take(db, me, args, now):
    mid = number(args, "id", 1, 2**63-1)
    row = db.execute("""SELECT mail.*, taker, seen FROM mail LEFT JOIN takes ON takes.mail=mail.id
                        WHERE mail.id=? AND recipient=?""", (mid, me.split("/")[0] + "/*")).fetchone()
    if not row or row["sender"] == me:
        raise ValueError("Not a request to this computer from another session")
    mine = row["taker"] == me and row["seen"] > 0
    if args.get("release", False) is not False:
        if args["release"] is not True:
            raise ValueError("Invalid release")
        if not mine or row["ack"]:
            return {"id": mid, "released": False}
        db.execute("UPDATE takes SET seen=0 WHERE mail=?", (mid,))
        notify(db, me, row["sender"], "take", f"I returned request {mid}. Another session can take it.", now)
        return {"id": mid, "released": True}
    if row["ack"]:
        return {"id": mid, "taken": False, "reason": "Finished or withdrawn"}
    if not mine and row["taker"] and row["seen"] > now-TAKE_SECONDS:
        return {"id": mid, "taken": False, "reason": "Taken by " + row["taker"]}
    db.execute("INSERT OR REPLACE INTO takes VALUES(?,?,?)", (mid, me, now))
    if not mine:
        notify(db, me, row["sender"], "take", f"I took request {mid}. Send further mail about it to {me}.", now)
    return {"id": mid, "taken": True, "sender": row["sender"], "body": row["body"], "artifact": row["artifact"],
            "previous_taker": None if mine else row["taker"]}


def ends(row):
    """A conversation ends at its time limit, or earlier when neither session sends anything for the quiet limit."""
    return min(row["expires"], row["last"] + row["quiet"]*60) if row["quiet"] else row["expires"]


def conversations(db, me, now):
    rows = db.execute("SELECT * FROM conversations WHERE ? IN (opener,partner) AND state!='closed' ORDER BY id", (me,))
    return [view(r, me) for r in rows if ends(r) > now]


def view(row, me):
    return {"id": row["id"], "with": row["partner"] if row["opener"] == me else row["opener"], "topic": row["topic"],
            "state": row["state"], "your_answer_needed": row["turn"] == me, "expires": row["expires"],
            "quiet_minutes": row["quiet"] or None, "ends_without_contact": ends(row)}


def converse(db, me, args, now):
    """Move a conversation through requested, open, closing and closed. `turn` names the session that must answer."""
    action = field(args, "action", "open|accept|keep|close")
    if action == "open":
        to = field(args, "to", ID + "/" + ID)
        topic = field(args, "topic", r"[^\x00-\x1f]{1,240}")
        expires = now + number(args, "hours", 1, 24, 8)*3600
        if to == me or not credential(db, to.split("/")[0]):
            raise ValueError("Unknown destination session")
        quiet = number(args, "quiet_minutes", 5, 1440, QUIET_MINUTES)
        for row in conversations(db, me, now):
            if (row["with"], row["topic"]) == (to, topic):
                return row
        cid = db.execute("""INSERT INTO conversations(opener,partner,topic,state,turn,expires,quiet,last)
                            VALUES(?,?,?,?,?,?,?,?)""",
                         (me, to, topic, "requested", to, expires, quiet, now)).lastrowid
        notice = (f"Please keep checking your inbox for this work. Terms: it ends if neither of us sends anything for "
                  f"{quiet} minutes, and after {(expires-now)//3600} hours at the latest. Accept the terms, accept with "
                  "a lower quiet_minutes, or close to decline.")
    else:
        cid = number(args, "id", 1, 2**63-1)
        row = db.execute("SELECT * FROM conversations WHERE id=? AND ? IN (opener,partner)", (cid, me)).fetchone()
        if not row:
            raise ValueError("Not in this conversation")
        if row["state"] == "closed":
            if action == "close":
                return view(row, me)
            raise ValueError("Conversation is closed")
        if ends(row) <= now:
            raise ValueError("Conversation expired or went quiet. Open another one if the work continues")
        to, topic = view(row, me)["with"], row["topic"]
        state, turn, expires, quiet = row["state"], row["turn"], row["expires"], row["quiet"]
        if action == "accept":
            if state != "requested":
                return view(row, me)
            if turn != me:
                raise ValueError("The other session must accept")
            if "quiet_minutes" in args:
                quiet = min(quiet or 1440, number(args, "quiet_minutes", 5, 1440))
            state, turn, notice = "open", None, "Accepted. I keep checking my inbox until we agree to close"
            notice += f", or until neither of us sends anything for {quiet} minutes." if quiet else "."
        elif action == "keep":
            if state == "requested":
                raise ValueError("Accept the conversation first" if turn == me else "The other session must accept")
            # A check-in in an open conversation sends no mail, because mail would wake the other session.
            notice = "The work is not finished. Please keep checking your inbox." if state == "closing" else None
            state, turn, expires = "open", None, max(expires, now + number(args, "hours", 1, 24, 8)*3600)
        else:
            if state == "closing" and turn != me:
                return view(row, me)
            unread = db.execute("""SELECT id FROM mail WHERE sender=? AND recipient=? AND ack IS NULL
                                   AND nonce NOT LIKE '%:%' ORDER BY id""", (to, me)).fetchone()
            if unread and state != "requested":
                raise ValueError(f"Handle and acknowledge message {unread['id']} from {to} before you close")
            if state == "open":
                state, turn = "closing", to
                notice = "My part is finished. Close the conversation if you agree, or use keep if work remains."
            else:
                notice = "Closed. You can stop checking your inbox for this work."
                state, turn = "closed", None
        db.execute("UPDATE conversations SET state=?, turn=?, expires=?, quiet=?, last=? WHERE id=?",
                   (state, turn, expires, quiet, now, cid))
    if notice:
        notify(db, me, to, "conversation", f"Conversation {cid} ({topic}): {notice}", now)
    return view(db.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone(), me)


def fleet(db, machine, args, now):
    target = field(args, "machine", ID + "|", "")
    project = field(args, "project", ID + "|", "")
    stale = args.get("include_stale", False)
    if type(stale) is not bool:
        raise ValueError("Invalid include_stale")
    machines = []
    for item in computers(db):
        name = item["machine"]
        if target and target != name:
            continue
        row = db.execute("""SELECT version,seen,installed,updated,sampled,cpu,gpu,ram_mb,vram_mb FROM
            (SELECT ? AS machine) LEFT JOIN clients USING(machine) LEFT JOIN samples USING(machine)
            LEFT JOIN installations USING(machine)""",
                         (name,)).fetchone()
        version = row["version"]
        machines.append(dict(row, machine=name, stale=row["seen"] is None or now-row["seen"] >= 150,
                             update="unknown" if not row["installed"] else
                             "current" if row["installed"] == VERSION else "different",
                             compatibility="unknown" if not version else "current" if version == VERSION else "different",
                             capabilities=FEATURES if version == VERSION else None))
    peers = []
    for row in db.execute("""WITH visible AS (
            SELECT address,status,seen FROM peers
            UNION ALL SELECT address,'watching',last_read FROM listeners
            WHERE until>? AND NOT EXISTS(SELECT 1 FROM peers WHERE peers.address=listeners.address))
            SELECT address,status,seen,project,mode,version,last_read,until
            FROM visible LEFT JOIN activity USING(address) LEFT JOIN listeners USING(address)
            WHERE (?='' OR project=?) AND (?='' OR substr(address,1,instr(address,'/')-1)=?)
            AND (? OR (seen>? AND status!='done') OR until>?) ORDER BY address""",
            (now, project, project, target, target, stale, now-150, now)):
        age = now-row["seen"]
        peers.append(dict(row, age=age, stale=age >= 150, listening=(row["until"] or 0) > now))
    claims = [dict(r) for r in db.execute("""SELECT claims.* FROM claims LEFT JOIN activity ON address=owner
              WHERE expires>? AND (?='' OR project=?)""", (now, project, project))
              if not target or r["owner"].startswith(target+"/")]
    return dict(machine=machine, server=VERSION, capabilities=FEATURES, now=now,
                machines=machines, peers=peers, claims=claims)


def backlog(db, me, args, now):
    run = db.execute
    project = field(args, "project")
    action = field(args, "action")
    jobs = {r["task"]: dict(r, dependencies=json.loads(r["dependencies"]),
                            expired=bool(r["owner"] and r["expires"] <= now))
            for r in run("SELECT * FROM jobs WHERE project=? ORDER BY rowid", (project,))}
    def eligible(job):
        return job["state"] == "queued" and all(
            jobs.get(d, {}).get("state") == "completed" for d in job["dependencies"])

    if action == "list":
        return {"now": now, "jobs": [dict(j, eligible=eligible(j)) for j in jobs.values()]}
    if action == "next":
        # An uncertain retry must not reserve a second item.
        current = next((j for j in jobs.values() if j["owner"] == me), None)
        if current:
            return dict(current, acquired=not current["expired"])
        job = next((j for j in jobs.values() if eligible(j)), None)
        if not job:
            return {"acquired": False}
        task = job["task"]
    else:
        task = field(args, "task")
        job = jobs.get(task)
    key = (project, task)
    if action == "history":
        return {"events": [dict(r) for r in run(
            "SELECT * FROM events WHERE project=? AND task=? ORDER BY rowid", key)]}
    if action == "add":
        deps = args.get("dependencies", [])
        if not isinstance(deps, list) or len(deps) > 100 or any(
                not isinstance(d, str) or not re.fullmatch(ID, d) or d == task for d in deps):
            raise ValueError("Invalid dependencies")
        if job:
            raise ValueError("Task already exists")
        state = field(args, "state", "queued|held", "queued")
        run("INSERT INTO jobs VALUES(?,?,?,?,?,NULL,0,0)", (*key, me, json.dumps(deps), state))
        owner, generation = None, 0
    elif not job:
        raise ValueError("Unknown task")
    else:
        owner, generation = job["owner"], job["generation"]
        if action == "next":
            owner, state, generation = me, "received", generation+1
        elif action in ("hold", "unhold"):
            if me != job["creator"] or job["state"] not in ("queued", "held"):
                raise ValueError("Only the creator can hold or resume unassigned work")
            state = "held" if action == "hold" else "queued"
        elif action in ("renew", "return", "update", "recover", "handoff"):
            if not owner or number(args, "generation", 1, 2**63-1) != generation:
                raise ValueError("Obsolete reservation")
            if action == "recover":
                if (me != job["creator"] or not job["expired"] or args.get("confirmed_stopped") is not True
                        or run("SELECT 1 FROM peers WHERE address=? AND seen>? AND status!='done'",
                               (owner, now-150)).fetchone()
                        or run("SELECT 1 FROM claims WHERE owner=? AND expires>?", (owner, now)).fetchone()):
                    raise ValueError("Recovery requires an expired, confirmed stopped owner without live presence or claims")
                owner, state = None, "queued"
            elif owner != me:
                raise ValueError("Not the owner")
            elif action == "return":
                owner, state = None, "queued"
            elif action == "renew":
                run("UPDATE jobs SET expires=? WHERE project=? AND task=?", (now+900, *key))
                return {"expires": now+900, "generation": generation}
            elif action == "handoff":
                target = field(args, "to", ID + "/" + ID)
                if job["expired"] or target == me or not credential(db, target.split("/")[0]):
                    raise ValueError("Use a current lease and a different enrolled destination")
                if any(j["owner"] == target for j in jobs.values()):
                    raise ValueError("Destination already has a reservation in this project")
                owner, state, generation = target, "received", generation+1
                notify(db, me, target, "handoff", f"Review backlog {project}/{task}, generation {generation}. "
                       "Check history and authorization before accepting.", now)
            else:
                if job["expired"]:
                    raise ValueError("Renew before updating")
                state = field(args, "state", "accepted|in_progress|blocked|completed")
                if state == "completed":
                    owner = None
        else:
            raise ValueError("Invalid backlog action")
        run("UPDATE jobs SET owner=?,state=?,expires=?,generation=? WHERE project=? AND task=?",
            (owner, state, now+900 if owner else 0, generation, *key))
    revision = field(args, "revision", ID+"|", "")
    result = field(args, "result", r"[^\x00-\x1f]{0,512}", "")
    artifact = field(args, "artifact", r"[a-zA-Z0-9_.:/\\ -]{0,512}", "")
    checksum = field(args, "checksum", "[0-9a-fA-F]{64}|" if not artifact else "[0-9a-fA-F]{64}", "")
    run("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (*key, me, now, state, revision, result, artifact, checksum, owner, generation))
    return dict(project=project, task=task, state=state, owner=owner, generation=generation,
                expires=now+900 if owner else 0, acquired=owner == me)


def acknowledge(db, me, mid, now):
    if type(mid) is not int or not 0 < mid < 2**63:
        raise ValueError("Invalid id")
    if not db.execute("""UPDATE mail SET ack=coalesce(ack,?) WHERE id=? AND (recipient=?
                  OR id IN (SELECT mail FROM takes WHERE taker=? AND seen>0)
                  OR (sender=? AND recipient LIKE '%/*'
                      AND id NOT IN (SELECT mail FROM takes WHERE seen>?)))""",
               (now, mid, me, me, me, now-TAKE_SECONDS)).rowcount:
        raise ValueError("Not in this mailbox")
    return {"acknowledged": mid}


def queue_mail(db, me, to, nonce, body, artifact, now, reply_to=None):
    if not credential(db, to.split("/")[0]):
        raise ValueError("Unknown destination machine")
    if reply_to is not None and not db.execute("""SELECT 1 FROM mail LEFT JOIN takes ON takes.mail=mail.id
            WHERE id=? AND sender=? AND (recipient=? OR (taker=? AND seen>0))""",
            (reply_to, to, me, me)).fetchone():
        raise ValueError("Invalid reply destination")
    inserted = db.execute("""INSERT INTO mail(sender,recipient,nonce,body,artifact,sent)
           VALUES(?,?,?,?,?,?) ON CONFLICT(sender,nonce) DO NOTHING""",
           (me, to, nonce, body, artifact, now)).rowcount
    row = db.execute("""SELECT mail.*,original FROM mail LEFT JOIN replies ON reply=id
                        WHERE sender=? AND nonce=?""", (me, nonce)).fetchone()
    if inserted:
        if reply_to is not None:
            db.execute("INSERT INTO replies VALUES(?,?)", (reply_to, row["id"]))
        for talk in conversations(db, me, now):
            if talk["with"] == to:
                db.execute("UPDATE conversations SET last=? WHERE id=?", (now, talk["id"]))
    elif (row["recipient"], row["body"], row["artifact"], row["original"]) != (to, body, artifact, reply_to):
        raise ValueError("Nonce already used for different content")
    return {"id": row["id"], "ack": row["ack"]}


def operate(db, machine, op, args):
    run = db.execute
    run("BEGIN IMMEDIATE")
    now = int(time.time())
    version = field(args, "client_version", ID+"|", "")
    run("INSERT OR REPLACE INTO clients VALUES(?,?,?)", (machine, version or None, now))
    if op == "fleet":
        return fleet(db, machine, args, now)
    if op == "installed":
        run("INSERT OR REPLACE INTO installations VALUES(?,?,?)", (machine, field(args, "client_version"), now))
        return {"server": VERSION, "installed": version}
    if op in ("invite", "pair"):
        if machine != ADMIN:
            raise ValueError("Only the administrator can issue invitations")
        target = field(args, "machine", r"[A-Z0-9][A-Z0-9_.-]{0,95}")
        if credential(db, target):
            raise ValueError("Machine already enrolled")
        result = {"machine": target, "expires": now+300}
        if op == "pair":
            code = secrets.token_hex(8).upper()
            digest = hashlib.sha256(code.encode()).hexdigest()
            result["code"] = "-".join(code[i:i+4] for i in range(0, 16, 4))
        else:
            digest = field(args, "digest", "[0-9a-f]{64}")
        run("INSERT OR REPLACE INTO invitations VALUES(?,?,?)", (target, digest, now+300))
        return result
    if op == "remove":
        if machine != ADMIN:
            raise ValueError("Only the administrator can remove computers")
        target = field(args, "machine", r"[A-Z0-9][A-Z0-9_.-]{0,95}")
        if target == ADMIN or not credential(db, target):
            raise ValueError("Cannot remove this computer")
        run("DELETE FROM devices WHERE machine=?", (target,))
        if credential(db, target):
            run("INSERT INTO devices(machine,digest) VALUES(?,'')", (target,))
        run("DELETE FROM peers WHERE substr(address,1,?)=?", (len(target)+1, target + "/"))
        run("DELETE FROM claims WHERE substr(owner,1,?)=?", (len(target)+1, target + "/"))
        for table in ("clients", "samples", "installations"):
            run(f"DELETE FROM {table} WHERE machine=?", (target,))
        for table in ("activity", "listeners"):
            run(f"DELETE FROM {table} WHERE substr(address,1,?)=?", (len(target)+1, target + "/"))
        return {"removed": target}
    if op == "directory":
        peers = [dict(r, stale=now-r["seen"] >= 150)
                 for r in run("SELECT * FROM peers ORDER BY address")]
        claims = [dict(r) for r in run("SELECT * FROM claims WHERE expires>?", (now,))]
        machines = [c["machine"] for c in computers(db)]
        return {"machine": machine, "machines": machines, "peers": peers, "claims": claims, "now": now}

    me = machine + "/" + field(args, "session")
    renewed = run("""UPDATE takes SET seen=? WHERE taker=? AND seen>0
                     AND mail IN (SELECT id FROM mail WHERE ack IS NULL)""", (now, me)).rowcount
    artifact = field(args, "artifact", r"[^\x00-\x1f]{0,512}", "")
    if op == "backlog":
        return backlog(db, me, args, now)
    if op == "presence":
        status = field(args, "status", "active|waiting|blocked|done")
        summary = field(args, "summary", r"[^\x00-\x1f]{0,240}", "")
        project = field(args, "project", ID+"|", "")
        mode = field(args, "mode", "busy|queued|blocked|ready|reserve|lock_wait|unknown", "unknown")
        run("INSERT OR REPLACE INTO activity VALUES(?,?,?,?)", (me, project, mode, version or None))
        metrics = {"cpu": 100, "gpu": 100, "ram_mb": 2**31, "vram_mb": 2**31}
        if any(k in args for k in metrics):
            values = [number(args, k, 0, limit) if k in args else None for k, limit in metrics.items()]
            run("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?)", (machine, now, *values))
        if status in ("done", "blocked"):
            run("UPDATE listeners SET until=0 WHERE address=?", (me,))
        run("INSERT OR REPLACE INTO peers VALUES(?,?,?,?,?)",
            (me, status, summary, artifact, now))
        if status == "done":
            run("DELETE FROM claims WHERE owner=?", (me,))
        return {"address": me, "seen": now}
    if op == "heartbeat":
        run("UPDATE activity SET version=? WHERE address=?", (version or None, me))
        if not run("UPDATE peers SET seen=? WHERE address=? AND status!='done'",
                   (now, me)).rowcount and not renewed:
            raise ValueError("No active presence")
        return {"seen": now}
    if op in ("claim", "release"):
        resource = field(args, "resource", ID + "/" + ID).lower()
        if op == "release":
            return {"released": bool(run("DELETE FROM claims WHERE resource=? AND owner=?",
                                         (resource, me)).rowcount)}
        run("""INSERT INTO claims VALUES(?,?,?) ON CONFLICT(resource) DO UPDATE
               SET owner=excluded.owner, expires=excluded.expires
               WHERE owner=excluded.owner OR expires<=?""", (resource, me, now+900, now))
        row = run("SELECT * FROM claims WHERE resource=?", (resource,)).fetchone()
        return dict(row, acquired=row["owner"] == me)
    if op == "take":
        return take(db, me, args, now)
    if op == "conversation":
        return converse(db, me, args, now)
    if op in ("send", "multicast"):
        address = ID + r"/(?:" + ID + r"|\*)"
        nonce = field(args, "nonce")
        body = message_body(args)
        if op == "send":
            reply = number(args, "reply_to", 1, 2**63-1) if "reply_to" in args else None
            return queue_mail(db, me, field(args, "to", address), nonce, body, artifact, now, reply)
        targets = args.get("targets")
        if (not isinstance(targets, list) or not 1 <= len(targets) <= 25
                or any(not isinstance(t, str) or not re.fullmatch(address, t) for t in targets)
                or len(set(targets)) != len(targets)):
            raise ValueError("Use 1 to 25 distinct addresses")
        names = json.dumps(sorted(targets))
        run("INSERT OR IGNORE INTO batches VALUES(?,?,?)", (me, nonce, names))
        if run("SELECT targets FROM batches WHERE sender=? AND nonce=?", (me, nonce)).fetchone()[0] != names:
            raise ValueError("Nonce already used for different targets")
        return {"messages": [dict(queue_mail(db, me, to, f"group:{nonce}:{i}", body, artifact, now),
                                  recipient=to) for i, to in enumerate(sorted(targets))]}
    if op == "unwatch":
        return {"stopped": bool(run("UPDATE listeners SET until=0 WHERE address=? AND watcher=?",
                                    (me, field(args, "watcher"))).rowcount)}
    if op == "inbox":
        if "watcher" in args:
            watcher = field(args, "watcher")
            until = now + number(args, "seconds", 1, 180)
            if run("SELECT 1 FROM peers WHERE address=? AND status IN ('blocked','done')", (me,)).fetchone():
                raise ValueError("Publish active or waiting presence before listening")
            if not run("""INSERT INTO listeners VALUES(?,?,?,?) ON CONFLICT(address) DO UPDATE
                      SET last_read=excluded.last_read, watcher=excluded.watcher, until=excluded.until
                      WHERE watcher=excluded.watcher OR until<=?""", (me, now, watcher, until, now)).rowcount:
                raise ValueError("Another watcher is listening")
        else:
            run("""INSERT INTO listeners VALUES(?,?,NULL,0) ON CONFLICT(address) DO UPDATE
                   SET last_read=excluded.last_read""", (me, now))
        rows, size = [], 0
        for row in run("""SELECT mail.*,original AS reply_to FROM mail LEFT JOIN replies ON reply=id
                          WHERE recipient=? AND ack IS NULL
                          AND leased<=? ORDER BY id LIMIT 25""", (me, now)).fetchall():
            size += len(row["body"])
            if rows and size > INBOX_LIMIT:
                break
            rows.append(row)
        db.executemany("UPDATE mail SET leased=? WHERE id=?", [(now+120, r["id"]) for r in rows])
        return {"messages": [dict(r, leased=now+120) for r in rows],
                "requests": open_requests(db, me, now), "conversations": conversations(db, me, now)}
    if op == "ack":
        return acknowledge(db, me, args.get("id"), now)
    if op == "batch_ack":
        ids = args.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 25:
            raise ValueError("Use 1 to 25 explicit IDs")
        outcomes = []
        for mid in ids:
            try:
                outcomes.append(acknowledge(db, me, mid, now))
            except ValueError as exc:
                outcomes.append({"id": mid, "error": str(exc)})
        return {"outcomes": outcomes}
    if op == "sent":
        mid = number(args, "id", 1, 2**63-1) if "id" in args else None
        nonce = field(args, "nonce") if "nonce" in args else None
        rows = run(
            """SELECT id,recipient,nonce,sent,ack,taker FROM mail LEFT JOIN takes ON takes.mail=mail.id AND seen>?
               WHERE sender=? AND (? IS NULL OR id=?) AND (? IS NULL OR nonce=? OR nonce GLOB ?)
               ORDER BY id DESC LIMIT 50""", (now-TAKE_SECONDS, me, mid, mid, nonce, nonce, f"group:{nonce}:*"))
        return {"messages": [dict(r, replies=[x[0] for x in run(
            "SELECT reply FROM replies WHERE original=?", (r["id"],))]) for r in rows]}
    raise ValueError("Unknown operation")


def dashboard(state, nonce):
    page = """<!doctype html><html lang=en><meta charset=utf-8>
    <meta name=viewport content="width=device-width, initial-scale=1">
    <title>Copilot Relay</title><style>
    *{box-sizing:border-box}body{background:#09131e;color:#edf4fd;font:16px/1.55 system-ui;
    max-width:1120px;margin:4vh auto;padding:0 4vw}table,section{background:#111f30;border-radius:14px}
    table{width:100%;border-spacing:0}section{padding:22px;border:1px solid #315769}
    th,td{text-align:left;padding:12px;border-bottom:1px solid #27384c;overflow-wrap:anywhere}
    th,h2,a,b{color:#77e2c2}small,p{color:#b8cadd}h1,h2{letter-spacing:-.035em;margin-bottom:4px}
    section h2{margin:0}input,button{font:inherit;padding:10px 16px;border-radius:8px;margin:4px 0}
    input{background:#09131e;color:white;border:1px solid #64809e;max-width:100%;text-transform:uppercase}
    button{background:#77e2c2;color:#0a2430;font-weight:650;border:0;cursor:pointer}
    output{display:block;font:600 1.25em monospace;color:#ffda98;overflow-wrap:anywhere}
    div{overflow:auto}td:first-child{min-width:12em}summary{cursor:pointer}
    </style><b>● &nbsp; PRIVATE NETWORK</b><h1>Copilot Relay</h1>
    <small>Refreshes every 30 seconds &middot; Stale after 150 seconds &middot; No message contents</small>"""
    admin = state["machine"] == ADMIN
    page += "<h2>Computers</h2><div><table><tr><th>name</th><th>added</th><th>paired with</th><th></th></tr>"
    for c in state["computers"]:
        added = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(c["added"])) if c["added"] else "—"
        name = html.escape(c["machine"])
        button = f'<button data-remove="{name}">Remove</button>' if admin and c["machine"] != ADMIN else ""
        page += f"<tr><td>{name}</td><td>{added}</td><td>{html.escape(c['via']) or '—'}</td><td>{button}</td></tr>"
    page += "</table></div>"
    if admin and GITHUB:
        page += f"""<section><h2>Add a computer with GitHub</h2>
        <p>Run this on the new computer. Its GitHub CLI must be signed in as {html.escape(GITHUB)}. Use python3 on Linux and macOS.</p>
        <code>gh release download --repo {html.escape(GITHUB)}/CopilotRelay-setup --pattern Install-CopilotRelay.py --dir "$HOME" --clobber; python -I "$HOME/Install-CopilotRelay.py"</code>
        </section><br>"""
    if admin:
        page += """<section><h2>Pair a device with a code</h2>
        <p><a href="?installer" download="Install-CopilotRelay.py">Download installer</a>
        &middot; Run it on the new computer. Enter the name it shows below.</p>
        <form id="pair"><label for="machine">Computer name</label><br>
        <input id="machine" required maxlength="96" autocomplete="off" placeholder="LAPTOP">
        <button>Create pairing code</button></form>
        <output aria-live="polite"></output><small id="hint">One use, five minutes. A new code replaces the previous code for this name.</small>
        </section>"""
    page += f'<script nonce="{nonce}">' + """
    for(const button of document.querySelectorAll('[data-remove]')) button.onclick=async()=>{
      const machine=button.dataset.remove;
      if(!confirm(`Remove ${machine}? It loses access to Relay until you pair it again.`)) return;
      button.disabled=true;
      try {
        const res=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({op:'remove',machine})});
        const data=await res.json();
        if(!res.ok) throw Error(data.error || 'Could not remove the computer');
        location.reload();
      } catch(error){alert(error.message);button.disabled=false}
    };
    const form=document.querySelector('#pair'), field=document.querySelector('#machine');
    let timer, busy=false;
    setInterval(()=>{if(!busy && !field?.value && !form?.contains(document.activeElement)) location.reload()},30000);
    if(form) form.onsubmit=async event=>{
      event.preventDefault();
      if(busy) return;
      busy=true;
      const out=document.querySelector('output'), hint=document.querySelector('#hint');
      clearInterval(timer); out.textContent='Creating code…'; hint.textContent='';
      try {
        const res=await fetch(location.pathname,{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({op:'pair',machine:field.value.trim().toUpperCase()})});
        const data=await res.json();
        if(!res.ok) throw Error(data.error || 'Could not create code');
        out.textContent=data.code;
        const tick=()=>{
          const s=Math.max(0,data.expires-Math.floor(Date.now()/1000));
          hint.textContent=`Enter on ${data.machine} only. Expires in ${Math.floor(s/60)}:${String(s%60).padStart(2,'0')}.`;
          if(!s){clearInterval(timer);out.textContent='Code expired';hint.textContent='Create another code if needed.'}
        };
        timer=setInterval(tick,1000);tick();
      } catch(error){out.textContent=error.message}
      finally {busy=false}
    };
    </script>"""
    for p in state["peers"]:
        p["age"] = str(state["now"]-p["seen"]) + "s"
        if p["stale"]:
            p["status"] += " (stale)"
    for c in state["claims"]:
        c["remaining"] = str(c["expires"]-state["now"]) + "s"
    for title, rows, cols in [
        ("Sessions", state["peers"], ("address", "status", "age", "summary", "artifact")),
        ("Resource claims", state["claims"], ("resource", "owner", "remaining"))]:
        page += f"<h2>{title}</h2><div><table><tr>" + "".join(f"<th>{k}</th>" for k in cols) + "</tr>"
        for row in rows:
            page += "<tr>" + "".join(f"<td>{html.escape(row[k])}</td>" for k in cols) + "</tr>"
        page += "</table></div>"
    return page.encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, code, obj, nonce=None, download=False):
        is_page = isinstance(obj, bytes)
        payload = obj if is_page else json.dumps(obj).encode()
        self.send_response(code)
        if download:
            self.send_header("Content-Disposition", "attachment; filename=Install-CopilotRelay.py")
            self.send_header("Content-Type", "application/octet-stream")
        else:
            self.send_header("Content-Type", "text/html; charset=utf-8" if is_page else "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", f"default-src 'none'; connect-src 'self'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'none'")
        if code == 401:
            self.send_header("WWW-Authenticate", 'Basic realm="Copilot Relay"')
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def authenticate(self):
        try:
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Basic "):
                raise ValueError()
            machine, token = base64.b64decode(auth[6:], validate=True).decode().split(":", 1)
            if not re.fullmatch(ID, machine):
                raise ValueError()
            with closing(sqlite3.connect(DB)) as db:
                expected = credential(db, machine)
            if not expected or not hmac.compare_digest(expected, hashlib.sha256(token.encode()).hexdigest()):
                raise ValueError()
            return machine
        except (ValueError, FileNotFoundError):
            return None

    def do_GET(self):
        try:
            enrolling = self.command == "POST" and self.path in ("/enroll", "/join")
            if self.command == "GET" and self.path in ("/", "/?installer"):
                args, op = {}, "directory"
            elif self.command == "POST" and self.path in ("/", "/api", "/enroll", "/join") and self.headers.get_content_type() == "application/json":
                size = int(self.headers.get("Content-Length", "0"))
                limit = REQUEST_LIMIT if self.path == "/api" else 16384
                if not 0 < size <= limit:
                    raise ValueError(f"Request is {size} bytes; the limit is {limit}")
                args = json.loads(self.rfile.read(size))
                if not isinstance(args, dict):
                    raise ValueError("Expected object")
                if not enrolling:
                    op = field(args, "op")
                    if self.path == "/" and op not in ("pair", "remove"):
                        raise ValueError("Expected pairing request")
            else:
                return self.respond(404, {"error": "Unknown endpoint"})
            if not enrolling:
                machine = self.authenticate()
                if not machine:
                    return self.respond(401, {"error": "Authentication required"})
                if self.path == "/?installer":
                    if machine != ADMIN:
                        return self.respond(403, {"error": "Administrator required"})
                    return self.respond(200, INSTALLER.read_bytes(), download=True)
            if self.path == "/join":
                check_owner(args)
            with closing(sqlite3.connect(DB)) as db, db:
                db.row_factory = sqlite3.Row
                if enrolling:
                    result = (join if self.path == "/join" else register)(db, args)
                else:
                    result = operate(db, machine, op, args)
                if self.command == "GET":
                    result["computers"] = computers(db)
            if self.command == "GET":
                nonce = secrets.token_urlsafe()
                return self.respond(200, dashboard(result, nonce), nonce)
            self.respond(200, result)
        except (ValueError, RecursionError) as exc:
            self.respond(400, {"error": str(exc)})
        except sqlite3.Error:
            self.respond(503, {"error": "Storage unavailable"})

    do_POST = do_GET


class Server(ThreadingHTTPServer):
    def verify_request(self, request, address):
        return ipaddress.ip_address(address[0]) in NETWORK

    def finish_request(self, request, address):
        request.settimeout(10)
        with tls.wrap_socket(request, server_side=True) as conn:
            super().finish_request(conn, address)


if __name__ == "__main__":
    with closing(sqlite3.connect(DB)) as db:
        prepare(db)
        db.commit()
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(KEYS / "cert.pem", KEYS / "key.pem")
    Server(("0.0.0.0", 8443), Handler).serve_forever()

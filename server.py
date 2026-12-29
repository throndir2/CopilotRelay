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
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DB = "/data/relay.sqlite"
KEYS = Path("/keys")
ADMIN = os.environ.get("RELAY_ADMIN", "")
NETWORK = ipaddress.ip_network(os.environ.get("RELAY_NETWORK", "127.0.0.0/8"))
INSTALLER = Path("/Install-CopilotRelay.py")
BODY_LIMIT = 16384
INBOX_LIMIT = 32768  # Body characters per read. Later mail stays queued.
REQUEST_LIMIT = 262144  # Fits a full body when JSON escapes each character as a 12-byte pair.
ID = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}"
SCHEMA = """
CREATE TABLE IF NOT EXISTS invitations(machine TEXT PRIMARY KEY, digest TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS devices(machine TEXT PRIMARY KEY, digest TEXT);
CREATE TABLE IF NOT EXISTS peers(
 address TEXT PRIMARY KEY, status TEXT, summary TEXT, artifact TEXT, seen INTEGER);
CREATE TABLE IF NOT EXISTS claims(
 resource TEXT PRIMARY KEY, owner TEXT, expires INTEGER);
CREATE TABLE IF NOT EXISTS mail(
 id INTEGER PRIMARY KEY, sender TEXT, recipient TEXT, nonce TEXT, body TEXT,
 artifact TEXT, sent INTEGER, ack INTEGER, leased INTEGER DEFAULT 0,
 UNIQUE(sender,nonce));
CREATE INDEX IF NOT EXISTS pending ON mail(recipient,ack,leased);
"""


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
    key = KEYS / (machine + ".sha256")
    if key.is_file():
        return key.read_text().strip()
    row = db.execute("SELECT digest FROM devices WHERE machine=?", (machine,)).fetchone()
    return row[0] if row else None


def register(db, args):
    target = field(args, "machine", r"[A-Z0-9][A-Z0-9_.-]{0,95}")
    digest = field(args, "digest", "[0-9a-f]{64}")
    code = field(args, "code", "(?:[0-9A-F]{16}|[0-9A-F]{24})")
    db.execute("BEGIN IMMEDIATE")
    consumed = db.execute("DELETE FROM invitations WHERE machine=? AND digest=? AND expires>?",
                          (target, hashlib.sha256(code.encode()).hexdigest(), int(time.time())))
    if not consumed.rowcount or credential(db, target):
        raise ValueError("Invalid, expired or used invitation")
    db.execute("INSERT INTO devices VALUES(?,?)", (target, digest))
    return {"machine": target}


def operate(db, machine, op, args):
    now = int(time.time())
    run = db.execute
    run("BEGIN IMMEDIATE")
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
    if op == "directory":
        peers = [dict(r, stale=now-r["seen"] >= 150)
                 for r in run("SELECT * FROM peers ORDER BY address")]
        claims = [dict(r) for r in run("SELECT * FROM claims WHERE expires>?", (now,))]
        machines = sorted({p.stem for p in KEYS.glob("*.sha256")} |
                          {row[0] for row in run("SELECT machine FROM devices")})
        return {"machine": machine, "machines": machines, "peers": peers, "claims": claims, "now": now}

    me = machine + "/" + field(args, "session")
    artifact = field(args, "artifact", r"[^\x00-\x1f]{0,512}", "")
    if op == "presence":
        status = field(args, "status", "active|waiting|blocked|done")
        summary = field(args, "summary", r"[^\x00-\x1f]{0,240}", "")
        run("INSERT OR REPLACE INTO peers VALUES(?,?,?,?,?)",
            (me, status, summary, artifact, now))
        if status == "done":
            run("DELETE FROM claims WHERE owner=?", (me,))
        return {"address": me, "seen": now}
    if op == "heartbeat":
        if not run("UPDATE peers SET seen=? WHERE address=? AND status!='done'",
                   (now, me)).rowcount:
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
    if op == "send":
        to = field(args, "to", ID + "/" + ID)
        nonce = field(args, "nonce")
        body = message_body(args)
        if not credential(db, to.split("/")[0]):
            raise ValueError("Unknown destination machine")
        run("""INSERT INTO mail(sender,recipient,nonce,body,artifact,sent)
               VALUES(?,?,?,?,?,?) ON CONFLICT(sender,nonce) DO NOTHING""",
            (me, to, nonce, body, artifact, now))
        row = run("SELECT * FROM mail WHERE sender=? AND nonce=?", (me, nonce)).fetchone()
        if (row["recipient"], row["body"], row["artifact"]) != (to, body, artifact):
            raise ValueError("Nonce already used for different content")
        return {"id": row["id"], "ack": row["ack"]}
    if op == "inbox":
        rows, size = [], 0
        for row in run("""SELECT * FROM mail WHERE recipient=? AND ack IS NULL
                          AND leased<=? ORDER BY id LIMIT 25""", (me, now)).fetchall():
            size += len(row["body"])
            if rows and size > INBOX_LIMIT:
                break
            rows.append(row)
        db.executemany("UPDATE mail SET leased=? WHERE id=?", [(now+120, r["id"]) for r in rows])
        return {"messages": [dict(r, leased=now+120) for r in rows]}
    if op == "ack":
        mid = args.get("id")
        if type(mid) is not int or not 0 < mid < 2**63:
            raise ValueError("Invalid id")
        if not run("UPDATE mail SET ack=coalesce(ack,?) WHERE id=? AND recipient=?",
                   (now, mid, me)).rowcount:
            raise ValueError("Not in this mailbox")
        return {"acknowledged": mid}
    if op == "sent":
        return {"messages": [dict(r) for r in run(
            "SELECT id,recipient,nonce,sent,ack FROM mail WHERE sender=? ORDER BY id DESC LIMIT 50",
            (me,))]}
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
    page += "<p>Enrolled: " + html.escape(", ".join(state["machines"])) + "</p>"
    if state["machine"] == ADMIN:
        page += """<section><h2>Pair a device</h2>
        <p><a href="?installer" download="Install-CopilotRelay.py">Download installer</a>
        &middot; Run it on the new computer. Enter the name it shows below.</p>
        <form id="pair"><label for="machine">Computer name</label><br>
        <input id="machine" required maxlength="96" autocomplete="off" placeholder="LAPTOP">
        <button>Create pairing code</button></form>
        <output aria-live="polite"></output><small id="hint">One use, five minutes. A new code replaces the previous code for this name.</small>
        </section>"""
    page += f'<script nonce="{nonce}">' + """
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
            enrolling = self.command == "POST" and self.path == "/enroll"
            if self.command == "GET" and self.path in ("/", "/?installer"):
                args, op = {}, "directory"
            elif self.command == "POST" and self.path in ("/", "/api", "/enroll") and self.headers.get_content_type() == "application/json":
                size = int(self.headers.get("Content-Length", "0"))
                limit = REQUEST_LIMIT if self.path == "/api" else 16384
                if not 0 < size <= limit:
                    raise ValueError(f"Request is {size} bytes; the limit is {limit}")
                args = json.loads(self.rfile.read(size))
                if not isinstance(args, dict):
                    raise ValueError("Expected object")
                if not enrolling:
                    op = field(args, "op")
                    if self.path == "/" and op != "pair":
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
            with closing(sqlite3.connect(DB)) as db, db:
                db.row_factory = sqlite3.Row
                result = register(db, args) if enrolling else operate(db, machine, op, args)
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
        db.executescript(SCHEMA)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(KEYS / "cert.pem", KEYS / "key.pem")
    Server(("0.0.0.0", 8443), Handler).serve_forever()

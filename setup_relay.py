"""Prepare a private Relay instance. Never copy machine credentials into the installer."""
import argparse
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import secrets
import sqlite3
import ssl
import subprocess
import sys
import time

import server


def bundle(ip, cert_path, output):
    cert = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(cert_path.read_text("ascii")))
    source = Path(__file__).with_name("connector.py").read_text("utf8")
    folder = Path(__file__).with_name("skills") / "copilot-relay"
    skill = {name: (folder / name).read_text("utf8") for name in ("SKILL.md", "scripts/wait_mail.py")}
    for key, value in (("HOST", str(ip)), ("CERT", cert), ("SKILL", skill)):
        marker = key + " = None"
        if source.count(marker) != 1:
            raise ValueError("Missing installer placeholder: " + key)
        source = source.replace(marker, key + " = " + repr(value))
    data = source.encode()
    compile(data, str(output), "exec")
    output.write_bytes(data)
    print("Installer SHA-256:", hashlib.sha256(data).hexdigest())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("ip", type=ipaddress.IPv4Address)
    parser.add_argument("network", type=ipaddress.IPv4Network)
    parser.add_argument("admin", type=str.upper)
    parser.add_argument("--github", help="GitHub account whose computers can join without a code")
    parser.add_argument("--bootstrap", action="store_true", help="Print a first-device code on the server console")
    args = parser.parse_args()
    if args.ip not in args.network or not any(args.network.subnet_of(ipaddress.ip_network(block))
            for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        parser.error("Use a private IPv4 address inside the client network")
    if not re.fullmatch(server.ID, args.admin):
        parser.error("Invalid administrator computer name")
    os.umask(0o077)
    os.chdir(Path(__file__).resolve().parent)
    env = Path(".env")
    settings = f"RELAY_IP={args.ip}\nRELAY_NETWORK={args.network}\nRELAY_ADMIN={args.admin}\n"
    old, _, github = env.read_text().partition("RELAY_GITHUB=") if env.exists() else (settings, "", "")
    if old != settings:
        parser.error("Existing .env differs. Check the configured instance.")
    github = github.strip() if args.github is None else args.github
    if not re.fullmatch("[a-zA-Z0-9-]{0,39}", github):
        parser.error("Invalid GitHub account name")
    keys = Path("keys")
    keys.mkdir(exist_ok=True)
    Path("data").mkdir(exist_ok=True)
    cert, key = keys / "cert.pem", keys / "key.pem"
    if not cert.exists() and not key.exists():
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes",
                        "-days", "365", "-subj", "/CN=Copilot Relay", "-addext",
                        f"subjectAltName=IP:{args.ip}", "-keyout", str(key), "-out", str(cert)], check=True)
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    env.write_text(settings + f"RELAY_GITHUB={github}\n")
    bundle(args.ip, cert, Path("Install-CopilotRelay.py"))
    if args.bootstrap:
        if not sys.stdout.isatty():
            parser.error("Use a private terminal for the first pairing code")
        server.KEYS = keys
        with sqlite3.connect("data/relay.sqlite") as db:
            server.prepare(db)
            db.execute("BEGIN IMMEDIATE")
            if server.credential(db, args.admin):
                parser.error("Administrator already paired. Use the dashboard.")
            code = secrets.token_hex(8).upper()
            db.execute("INSERT OR REPLACE INTO invitations VALUES(?,?,?)",
                       (args.admin, hashlib.sha256(code.encode()).hexdigest(), int(time.time())+300))
        print("First pairing code for", args.admin, "(five minutes):", code)


if __name__ == "__main__":
    main()

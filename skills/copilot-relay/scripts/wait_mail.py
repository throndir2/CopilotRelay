"""Wait for Relay mail or a request to this computer, print it as JSON and exit. The exit wakes a session that runs this in the background."""
import argparse
import hashlib
import http.client
import json
import math
import secrets
import sys
import time
from pathlib import Path

ROOT = Path.home() / ".copilot" / "tools" / "copilot-relay"


def wait(read, minutes, interval, ignore=()):
    deadline = time.time() + minutes*60
    error = None
    talking = False
    while True:
        try:
            result = read()
            requests = [] if "all" in ignore else [
                r for r in result.get("requests", []) if str(r["id"]) not in ignore]
            if result["messages"] or requests:
                return dict(result, requests=requests)
            if talking and not result.get("conversations"):
                return {"messages": [], "conversations_ended": True}
            talking = talking or bool(result.get("conversations"))
            error = None
        except (OSError, http.client.HTTPException) as exc:
            error = str(exc) or type(exc).__name__
        except ValueError as exc:
            if str(exc) != "Storage unavailable":
                raise
            error = str(exc)
        if time.time() + interval > deadline:
            return {"messages": [], "expired": True, "error": error}
        time.sleep(interval)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", help="Your Relay session ID, without the computer name")
    parser.add_argument("--resume", action="store_true", help="Continue an interrupted wait until its original deadline")
    parser.add_argument("--minutes", type=float, default=480, help="Stop after this time (default: 480)")
    parser.add_argument("--interval", type=float, default=30, help="Seconds between checks (default: 30)")
    parser.add_argument("--ignore", nargs="+", default=[], metavar="ID",
                        help="Do not stop for these requests to the computer. Use 'all' for direct mail only")
    args = parser.parse_args()
    if not 5 <= args.interval <= 90 or not 0 < args.minutes <= 1440:
        parser.error("Use 5 to 90 seconds and a duration of up to 1440 minutes")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    import connector
    profile = json.loads(connector.PROFILE.read_bytes())
    checkpoint = ROOT / ("wait-" + hashlib.sha256(args.session.encode()).hexdigest() + ".json")
    if args.resume:
        if not checkpoint.exists():
            parser.error("No interrupted wait for this session")
        saved = json.loads(checkpoint.read_bytes())
        args.minutes = (saved["deadline"]-time.time())/60
        args.ignore = saved["ignore"]
        args.interval = saved["interval"]
        if args.minutes <= 0:
            print(json.dumps({"messages": [], "expired": True}))
            return
    watcher = secrets.token_hex(16)
    deadline = time.time() + args.minutes*60
    registered = False

    def read():
        nonlocal registered
        seconds = max(1, math.ceil(min(2*args.interval, deadline-time.time())))
        result = connector.request(profile, "inbox", session=args.session, watcher=watcher, seconds=seconds)
        if not registered:
            connector.replace_file(checkpoint, json.dumps(dict(
                deadline=deadline, ignore=args.ignore, interval=args.interval, watcher=watcher)).encode())
            registered = True
        return result

    try:
        result = wait(read, args.minutes, args.interval, args.ignore)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        try:
            connector.request(profile, "unwatch", session=args.session, watcher=watcher)
        except (ValueError, OSError, http.client.HTTPException) as exc:
            print("Listener will expire:", exc, file=sys.stderr)
    print(json.dumps(result), flush=True)
    if registered and json.loads(checkpoint.read_bytes())["watcher"] == watcher:
        checkpoint.unlink()


if __name__ == "__main__":
    main()

"""Wait for Relay mail, print it as JSON and exit. The exit wakes a session that runs this in the background."""
import argparse
import http.client
import json
import sys
import time
from pathlib import Path

ROOT = Path.home() / ".copilot" / "tools" / "copilot-relay"


def wait(read, minutes, interval):
    deadline = time.time() + minutes*60
    error = None
    while True:
        try:
            result = read()
            if result["messages"]:
                return result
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
    parser.add_argument("--minutes", type=float, default=480, help="Stop after this time (default: 480)")
    parser.add_argument("--interval", type=float, default=30, help="Seconds between checks (default: 30)")
    args = parser.parse_args()
    if args.interval < 5:
        parser.error("Use an interval of 5 seconds or more")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))
    import connector
    profile = json.loads(connector.PROFILE.read_bytes())
    try:
        result = wait(lambda: connector.request(profile, "inbox", session=args.session), args.minutes, args.interval)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()

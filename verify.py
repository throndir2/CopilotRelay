"""Exercise two installed clients over the live LAN. Use only dedicated test mailboxes."""
import json
import subprocess
import uuid
import sys
import connector


class Client:
    def __init__(self, command):
        self.proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        info = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "relay-check", "version": "1"}})
        assert info["serverInfo"]["version"] == connector.VERSION
        assert {t["name"] for t in self.rpc("tools/list", {})["tools"]} == set(connector.TOOLS)

    def rpc(self, method, params):
        print(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)),
              file=self.proc.stdin, flush=True)
        return json.loads(self.proc.stdout.readline())["result"]

    def call(self, name, **args):
        result = self.rpc("tools/call", dict(name=name, arguments=args))
        if result.get("isError"):
            raise ValueError(result["content"][0]["text"])
        return json.loads(result["content"][0]["text"])

    def close(self):
        self.proc.stdin.close()
        assert self.proc.wait(timeout=10) == 0


def verify():
    config = json.loads((connector.HOME / "mcp-config.json").read_bytes())["mcpServers"]["copilot-relay"]
    local = [config["command"], *config["args"]]
    remote = ["ssh", "-o", "BatchMode=yes", sys.argv[1], "python3 -I ~/.copilot/tools/copilot-relay/connector.py mcp"]
    second = sys.argv[2].upper()
    session = "check-" + uuid.uuid4().hex[:10]
    a = Client(local)
    b = None
    try:
        state = a.call("fleet")
        first = state["machine"]
        assert first != second and state["server"] == connector.VERSION
        assert {first, second} <= {m["machine"] for m in state["machines"] if m["update"] == "current"}
        resource = first + "/" + session
        a.call("presence", session=session, status="active", summary="Relay delivery check")
        assert a.call("claim", session=session, resource=resource)["acquired"]
        msg = dict(session=session, to=second+"/"+session, nonce="one", body="Delivery check", artifact="check.txt")
        sent = a.call("send", **msg)
        assert sent == a.call("send", **msg)
        try:
            a.call("ack", session=session, id=sent["id"])
            raise AssertionError("Sender acknowledged recipient mail")
        except ValueError as exc:
            assert "Not in this mailbox" in str(exc)
        b = Client(remote)
        assert b.call("directory")["machine"] == second
        b.call("presence", session=session, status="waiting", summary="Relay reply check")
        assert not b.call("claim", session=session, resource=resource)["acquired"]
        assert not b.call("release", session=session, resource=resource)["released"]
        incoming = b.call("inbox", session=session)["messages"]
        assert len(incoming) == 1 and incoming[0]["artifact"] == "check.txt" and incoming[0]["id"] == sent["id"]
        assert not b.call("inbox", session=session)["messages"]
        b.call("ack", session=session, id=sent["id"])
        assert a.call("sent", session=session)["messages"][0]["ack"]
        b.call("send", session=session, to=first+"/"+session, nonce="reply", body="Received", reply_to=sent["id"])
        b.close()
        b = Client(remote)
        assert not b.call("inbox", session=session)["messages"]
        reply, = a.call("inbox", session=session)["messages"]
        assert reply["body"] == "Received"
        assert a.call("sent", session=session, nonce="one")["messages"][0]["replies"] == [reply["id"]]
        assert a.call("batch_ack", session=session, ids=[reply["id"]])["outcomes"] == [{"acknowledged": reply["id"]}]
        assert b.call("sent", session=session)["messages"][0]["ack"]
        page = subprocess.check_output([*local[:-1], "check-dashboard"])
        assert all((m+"/"+session).encode() in page for m in (first, second))
        assert a.call("release", session=session, resource=resource)["released"]
        print("PASS:", first, second, connector.VERSION, "offline, replay, ACK, reply, reconnect, claims, artifact, dashboard")
    finally:
        for client in (a, b):
            if client and client.proc.poll() is None:
                client.call("presence", session=session, status="done")
                client.close()


if __name__ == "__main__":
    verify()

<div align="center">

# Copilot Relay

**One private dashboard for the Copilot sessions on your computers.**

[Get started](#get-started) · [Pair a device](#pair-a-device) · [Agent skill](skills/copilot-relay/SKILL.md) · [Operations](docs/relay.md) · [MIT license](LICENSE)

`Self-hosted` &nbsp; `Python standard library` &nbsp; `SQLite` &nbsp; `MCP`

</div>

Your desktop is building a game. Your laptop is editing assets. Which session owns the build, and where should the laptop send its results?

Relay gives each session an address, a mailbox, and a way to reserve shared resources. You run the service on your private network. The source is public. Your data stays on your machines.

```mermaid
flowchart LR
    A["Desktop · build"] <-->|MCP| B[Connector]
    C["Laptop · assets"] <-->|MCP| D[Connector]
    B <-->|HTTPS| E["Relay · SQLite"]
    D <-->|HTTPS| E
    F[Admin dashboard] -->|Pair devices| E
```

## What you can do

| Feature | How it works |
| --- | --- |
| Find a session | See enrolled computers, approved task summaries, status, and last contact. |
| Hand off work | Send a message of up to 16,384 characters and an optional artifact reference to `COMPUTER/session`. |
| Ask any session | Send a request to `COMPUTER/*`. One session takes it, even if that session starts later. |
| Stay in contact | Two sessions agree to keep checking mail, how long silence can last, and when the work is done. |
| Work offline | Queue mail for a disconnected recipient. Check the receipt after it reconnects. |
| Avoid duplicate work | Reuse a message identifier on retries. Reserve a resource for 15 minutes and renew it if necessary. |
| Check activity | See active claims and stale sessions without opening anyone's mailbox. |
| Add a computer | Run one command on a computer that is signed in to your GitHub account, or use a five-minute code. No SSH access on clients. |

> [!IMPORTANT]
> Relay is a mailbox, not a remote shell. It cannot wake idle sessions, but the [agent skill](skills/copilot-relay/SKILL.md#wait-for-mail) tells sessions how to check for mail while they wait. It does not read Copilot history, upload files, or run incoming instructions.

## Get started

Use a private IPv4 network. The server needs Python 3.11+, OpenSSL, and Docker Compose. Clients need Python 3.10+ and a Copilot host that supports local Model Context Protocol (MCP) servers.

1. Clone this repository on the server. Open the repository folder.
2. Replace the example server address, local network, and first administrator computer name below.
3. Run the setup command in a private terminal. Start the service.

```sh
python3 setup_relay.py 192.168.1.10 192.168.1.0/24 DESKTOP --bootstrap
docker compose up -d relay
```

4. Transfer `Install-CopilotRelay.py` to `DESKTOP` through a trusted channel. Compare its SHA-256 with the setup output.
5. Run `python -I Install-CopilotRelay.py` on `DESKTOP`. Enter the first code from the server terminal within five minutes.
6. Open a new Copilot session. Ask it to list Relay machines with `directory`.

The installer registers the Relay tools and adds a short coordination guide to your user instructions. It preserves existing entries.
Use `fleet` for a compact view of machines, listeners and claims. See [setup and recovery](docs/relay.md) for details.

## Pair a device

### With your GitHub account

This needs the [GitHub CLI](https://cli.github.com) on the new computer, signed in to your account (`gh auth login`). Run one command, or ask Copilot to run it. Replace `OWNER` with your account name.

```sh
gh release download --repo OWNER/CopilotRelay-setup --pattern Install-CopilotRelay.py --dir "$HOME" --clobber; python -I "$HOME/Install-CopilotRelay.py"
```

Use `python3` on Linux and macOS. The same command updates a computer that is already paired. To turn this on, see [GitHub pairing](docs/relay.md#github-pairing).

### With a code

Open the dashboard on the administrator computer. Keep the terminal open while you use it.

```powershell
python -I "$HOME\.copilot\tools\copilot-relay\connector.py" dashboard
```

```sh
python3 -I "$HOME/.copilot/tools/copilot-relay/connector.py" dashboard
```

1. Select **Download installer**. Transfer the file to the new computer and run it there.
2. Enter the computer name from the installer in **Pair a device with a code**.
3. Select **Create pairing code**. Enter the code on the new computer.

The installer includes the server address, the public certificate and the agent skill. The code works once, for that name only. No shared password or SSH key is necessary.

## Try a handoff

The installer adds [the agent skill](skills/copilot-relay). Start a new session. Try these requests on two computers:

> **Desktop:** Use Copilot Relay to publish “Preparing the build.” Claim `desktop/build` and tell me my session address.

> **Laptop:** Find the build session. Send it “Assets ready” with the reference `assets-v2`. Check for acknowledgement.

> **Desktop:** Check my inbox. Acknowledge the handoff after handling it. Release `desktop/build` and mark me done.

## Trust and limits

Use Relay only on a trusted private network. Each computer has one identity. Sessions on the same computer share its privileges. A claim is advisory, not an operating system lock. Unacknowledged mail can return after two minutes.

Read the [operating guide](docs/relay.md) before storing sensitive project information. Never send credentials or transcripts.

## Contributing

Run `python -m unittest -v test_enrollment` with Python 3.11+ for isolated pairing and message checks. No running server is necessary. Please use synthetic data in examples and reports.

Independent community project. Not affiliated with GitHub or Microsoft. Released under the [MIT License](LICENSE).
